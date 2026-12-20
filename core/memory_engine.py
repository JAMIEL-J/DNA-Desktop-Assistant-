# core/memory_engine.py
"""Unified 3-tier Memory Engine backed by SQLite + FTS5 (data/db/dna_memory.db).

Tiers:
1. Working Memory: recent conversation turns persisted in SQLite (survives restarts).
2. Episodic Memory: timestamped session rollups generated when a chat goes idle
   instead of wiping history after 300s.
3. Semantic / Fact Memory: verified rules, preferences, and facts with confidence
   and recency-weighted FTS5 recall.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config import DB_PATH, GOOGLE_API_KEY, SUBAGENT_MODEL

logger = logging.getLogger("dna.memory_engine")

_lock = threading.Lock()
_initialized = False
_CHARS_PER_TOKEN = 4


def _db_path() -> Path:
    path = Path(DB_PATH) if DB_PATH else Path("data/db/dna_memory.db")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()), timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_memory_engine() -> None:
    """Create unified memory tables and FTS5 index if missing."""
    global _initialized
    with _lock:
        if _initialized:
            return
        conn = _connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS working_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS episodic_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    summary TEXT NOT NULL,
                    topics TEXT DEFAULT '',
                    source_session TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS semantic_facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    value TEXT NOT NULL,
                    confidence REAL DEFAULT 0.8,
                    updated_at REAL NOT NULL,
                    UNIQUE(entity, relation)
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    kind,
                    text,
                    ref_id UNINDEXED
                );
                """
            )
            conn.commit()
            _initialized = True
        finally:
            conn.close()


def _fts_insert(conn: sqlite3.Connection, kind: str, text: str, ref_id: int) -> None:
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return
    conn.execute(
        "INSERT INTO memory_fts (kind, text, ref_id) VALUES (?, ?, ?)",
        (kind, cleaned, ref_id),
    )


def save_working_turn(role: str, content: str, session_id: str = "default") -> None:
    """Persist a single conversation turn to SQLite working memory."""
    init_memory_engine()
    text = str(content or "").strip()
    if not text:
        return
    now = time.time()
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO working_turns (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, role, text, now),
            )
            # Keep only the latest 40 raw turns per session
            conn.execute(
                """
                DELETE FROM working_turns
                WHERE session_id = ? AND id NOT IN (
                    SELECT id FROM working_turns
                    WHERE session_id = ?
                    ORDER BY id DESC LIMIT 40
                )
                """,
                (session_id, session_id),
            )
            conn.commit()
        finally:
            conn.close()


def load_working_turns(limit: int = 20, session_id: str = "default") -> list[dict[str, Any]]:
    """Load the most recent persisted working turns."""
    init_memory_engine()
    with _lock:
        conn = _connect()
        try:
            rows = conn.execute(
                """
                SELECT role, content, created_at
                FROM working_turns
                WHERE session_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (session_id, int(limit)),
            ).fetchall()
            return [
                {"role": r["role"], "content": r["content"], "created_at": r["created_at"]}
                for r in reversed(rows)
            ]
        finally:
            conn.close()


def clear_working_turns(session_id: str = "default") -> None:
    init_memory_engine()
    with _lock:
        conn = _connect()
        try:
            conn.execute("DELETE FROM working_turns WHERE session_id = ?", (session_id,))
            conn.commit()
        finally:
            conn.close()


def add_episode(summary: str, topics: str = "", source_session: str = "") -> int:
    """Save a concise episodic memory summary and index it in FTS5."""
    init_memory_engine()
    cleaned = " ".join(str(summary or "").split())
    if not cleaned:
        return -1
    now = time.time()
    with _lock:
        conn = _connect()
        try:
            cur = conn.execute(
                "INSERT INTO episodic_memories (summary, topics, source_session, created_at) VALUES (?, ?, ?, ?)",
                (cleaned, topics, source_session, now),
            )
            ref_id = int(cur.lastrowid)
            _fts_insert(conn, "episode", f"{cleaned} {topics}".strip(), ref_id)
            conn.commit()
            return ref_id
        finally:
            conn.close()


def upsert_fact(entity: str, relation: str, value: str, confidence: float = 0.8) -> int:
    """Upsert a structured semantic fact (entity, relation, value)."""
    init_memory_engine()
    ent = str(entity or "").strip()
    rel = str(relation or "").strip()
    val = str(value or "").strip()
    if not (ent and rel and val):
        return -1
    conf = max(0.0, min(1.0, float(confidence)))
    now = time.time()
    with _lock:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO semantic_facts (entity, relation, value, confidence, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(entity, relation) DO UPDATE SET
                    value = excluded.value,
                    confidence = excluded.confidence,
                    updated_at = excluded.updated_at
                """,
                (ent, rel, val, conf, now),
            )
            row = conn.execute(
                "SELECT id FROM semantic_facts WHERE entity = ? AND relation = ?",
                (ent, rel),
            ).fetchone()
            ref_id = int(row["id"])
            conn.execute("DELETE FROM memory_fts WHERE kind = 'fact' AND ref_id = ?", (ref_id,))
            _fts_insert(conn, "fact", f"{ent} {rel}: {val}", ref_id)
            conn.commit()
            return ref_id
        finally:
            conn.close()


def _summarize_turns_with_subagent(turns: list[dict[str, Any]]) -> str:
    """Roll up idle turns into a 2-3 line summary via SUBAGENT_MODEL (250K TPM)."""
    transcript = "\n".join(
        f"{'User' if t.get('role') == 'user' else 'DNA'}: {str(t.get('content', ''))[:260]}"
        for t in turns[-16:]
    )
    if not GOOGLE_API_KEY:
        # Offline fallback: compact excerpt
        last_user = next((t["content"] for t in reversed(turns) if t.get("role") == "user"), "")
        return f"Session note: discussed {str(last_user)[:160]}."
    try:
        from google import genai
        client = genai.Client(api_key=GOOGLE_API_KEY)
        prompt = (
            "Summarize this short assistant session into 1-2 crisp factual sentences "
            "preserving branch names, file paths, errors, and decisions. No markdown.\n\n"
            + transcript
        )
        resp = client.models.generate_content(
            model=SUBAGENT_MODEL,
            contents=prompt,
            config={"temperature": 0.1, "max_output_tokens": 160},
        )
        summary = " ".join((getattr(resp, "text", "") or "").split())
        if summary:
            return summary
    except Exception as e:
        logger.debug("Subagent rollup failed (%s); using local excerpt.", e)

    last_user = next((t["content"] for t in reversed(turns) if t.get("role") == "user"), "")
    return f"Session note: discussed {str(last_user)[:160]}."


def rollup_idle_session(turns: list[dict[str, Any]], session_id: str = "default") -> Optional[int]:
    """Summarize an idle session into Episodic Memory instead of wiping it."""
    if not turns:
        return None
    summary = _summarize_turns_with_subagent(turns)
    ts_label = datetime.now().strftime("%Y-%m-%d %H:%M")
    episode_text = f"[{ts_label}] {summary}"
    ep_id = add_episode(episode_text, source_session=session_id)
    logger.info("Rolled up %d idle turns into episode #%d", len(turns), ep_id)
    return ep_id


def _sanitize_fts_query(query: str) -> str:
    tokens = re.findall(r"[a-zA-Z0-9_]{3,}", (query or "").lower())
    # Deduplicate while preserving order, cap at 8 keywords
    seen: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.append(tok)
        if len(seen) >= 8:
            break
    return " OR ".join(f'"{t}"' for t in seen)


def _recency_score(ts: float, now: float) -> float:
    age_days = max(0.0, (now - ts) / 86400.0)
    return math.exp(-age_days / 14.0)  # ~14-day half-life decay


def recall(query: str = "", token_budget: int = 400, limit: int = 8) -> str:
    """Retrieve ranked episodic & semantic memories within a strict token budget."""
    init_memory_engine()
    if token_budget <= 0:
        return ""

    now = time.time()
    fts_q = _sanitize_fts_query(query)
    scored_items: list[tuple[float, str]] = []

    with _lock:
        conn = _connect()
        try:
            if fts_q:
                try:
                    rows = conn.execute(
                        """
                        SELECT kind, text, ref_id, bm25(memory_fts) AS rank
                        FROM memory_fts
                        WHERE memory_fts MATCH ?
                        ORDER BY rank LIMIT ?
                        """,
                        (fts_q, limit * 2),
                    ).fetchall()
                    for r in rows:
                        kind = r["kind"]
                        ref_id = int(r["ref_id"])
                        bm25_bonus = 1.0 / (1.0 + abs(float(r["rank"] or 0.0)))
                        if kind == "fact":
                            frow = conn.execute(
                                "SELECT confidence, updated_at FROM semantic_facts WHERE id = ?",
                                (ref_id,),
                            ).fetchone()
                            conf = float(frow["confidence"]) if frow else 0.7
                            rec = _recency_score(float(frow["updated_at"]), now) if frow else 0.5
                            score = bm25_bonus * 0.5 + conf * 0.3 + rec * 0.2
                            scored_items.append((score, f"[fact] {r['text']}"))
                        else:
                            erow = conn.execute(
                                "SELECT created_at FROM episodic_memories WHERE id = ?",
                                (ref_id,),
                            ).fetchone()
                            rec = _recency_score(float(erow["created_at"]), now) if erow else 0.5
                            score = bm25_bonus * 0.6 + rec * 0.4
                            scored_items.append((score, f"[episode] {r['text']}"))
                except sqlite3.OperationalError as e:
                    logger.debug("FTS query fallback (%s)", e)

            if not scored_items:
                # Recent facts & episodes when no query keyword matches
                facts = conn.execute(
                    "SELECT entity, relation, value, confidence, updated_at FROM semantic_facts ORDER BY updated_at DESC LIMIT ?",
                    (max(1, limit // 2),),
                ).fetchall()
                for f in facts:
                    sc = float(f["confidence"]) * 0.5 + _recency_score(float(f["updated_at"]), now) * 0.5
                    scored_items.append((sc, f"[fact] {f['entity']} {f['relation']}: {f['value']}"))

                eps = conn.execute(
                    "SELECT summary, created_at FROM episodic_memories ORDER BY created_at DESC LIMIT ?",
                    (max(1, limit // 2),),
                ).fetchall()
                for e in eps:
                    sc = _recency_score(float(e["created_at"]), now)
                    scored_items.append((sc, f"[episode] {e['summary']}"))
        finally:
            conn.close()

    scored_items.sort(key=lambda x: x[0], reverse=True)
    max_chars = token_budget * _CHARS_PER_TOKEN
    lines: list[str] = []
    used = 0
    for _, line in scored_items[:limit]:
        ln = " ".join(line.split())
        if used + len(ln) + 1 > max_chars:
            break
        lines.append(ln)
        used += len(ln) + 1

    return "\n".join(lines)
