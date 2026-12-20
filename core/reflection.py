# core/reflection.py
"""Post-task reflective learning loop for DNA (Muse-style procedural learning).

Stores three lightweight artifacts without fine-tuning:
1. Semantic rules from user corrections -> core.memory_engine.upsert_fact()
2. Tool guardrails from failures -> data/memory/guardrails.json
3. Reusable multi-step playbooks -> data/memory/playbooks/<slug>.json
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

from config import GOOGLE_API_KEY, SUBAGENT_MODEL

logger = logging.getLogger("dna.reflection")

PLAYBOOKS_DIR = Path("data/memory/playbooks")
GUARDRAILS_FILE = Path("data/memory/guardrails.json")

_io_lock = threading.Lock()
_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "you", "your",
    "are", "was", "can", "how", "what", "into", "open", "run", "get",
}


def _slugify(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")
    return (slug[:max_len].strip("_")) or "playbook"


def _keywords(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9_]{3,}", (text or "").lower())
    return {w for w in words if w not in _STOPWORDS}


def _load_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug("Failed loading %s: %s", path, e)
    return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _extract_json_dict(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                data = json.loads(text[start : end + 1])
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
        return {}


# ------------------------------------------------------------------
# Guardrails (tool error -> fix hints)
# ------------------------------------------------------------------
def record_guardrail(tool: str, error: str, fix: str = "") -> None:
    """Persist a (tool, error, fix) guardrail so sub-agents avoid repeating mistakes."""
    tool_name = str(tool or "").strip()
    err_snip = " ".join(str(error or "").split())[:220]
    if not tool_name or not err_snip:
        return
    fix_snip = " ".join(str(fix or "").split())[:220]
    with _io_lock:
        items: list[dict[str, Any]] = _load_json(GUARDRAILS_FILE, [])
        # Deduplicate by (tool, error prefix)
        key = (tool_name.lower(), err_snip[:80].lower())
        for item in items:
            if (str(item.get("tool", "")).lower(), str(item.get("error", ""))[:80].lower()) == key:
                item["hits"] = int(item.get("hits", 1)) + 1
                item["updated_at"] = time.time()
                if fix_snip:
                    item["fix"] = fix_snip
                _save_json(GUARDRAILS_FILE, items)
                return
        items.append({
            "tool": tool_name,
            "error": err_snip,
            "fix": fix_snip,
            "hits": 1,
            "updated_at": time.time(),
        })
        # Keep the latest 60 guardrails
        items = sorted(items, key=lambda x: float(x.get("updated_at", 0)), reverse=True)[:60]
        _save_json(GUARDRAILS_FILE, items)


def get_relevant_guardrails(goal: str, limit: int = 4) -> list[dict[str, Any]]:
    """Return top matching tool guardrails for a sub-agent goal."""
    with _io_lock:
        items: list[dict[str, Any]] = _load_json(GUARDRAILS_FILE, [])
    if not items:
        return []
    q_kw = _keywords(goal)
    scored: list[tuple[int, float, dict[str, Any]]] = []
    for item in items:
        blob = f"{item.get('tool', '')} {item.get('error', '')} {item.get('fix', '')}"
        hits = len(q_kw & _keywords(blob)) if q_kw else 0
        scored.append((hits, float(item.get("updated_at", 0)), item))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    matched = [it for h, _, it in scored if h > 0]
    return (matched or [it for _, _, it in scored])[:limit]


# ------------------------------------------------------------------
# Playbooks (reusable multi-step recipes)
# ------------------------------------------------------------------
def save_playbook(name: str, goal: str, steps: list[dict[str, Any]]) -> Path:
    """Save a successful multi-step workflow as a reusable JSON playbook."""
    slug = _slugify(name or goal)
    PLAYBOOKS_DIR.mkdir(parents=True, exist_ok=True)
    path = PLAYBOOKS_DIR / f"{slug}.json"
    compact_steps = [
        {"tool": s.get("tool", ""), "args": s.get("args", {})}
        for s in steps[:8]
        if s.get("tool")
    ]
    payload = {
        "name": name or slug,
        "goal_pattern": " ".join(str(goal or "").split())[:200],
        "steps": compact_steps,
        "updated_at": time.time(),
    }
    with _io_lock:
        _save_json(path, payload)
    logger.info("Saved playbook %s (%d steps)", path.name, len(compact_steps))
    return path


def find_matching_playbook(goal: str, min_overlap: int = 2) -> Optional[dict[str, Any]]:
    """Find the best matching reusable playbook for a goal."""
    if not PLAYBOOKS_DIR.exists():
        return None
    q_kw = _keywords(goal)
    if not q_kw:
        return None
    best_score = 0
    best_pb: Optional[dict[str, Any]] = None
    with _io_lock:
        for pb_file in PLAYBOOKS_DIR.glob("*.json"):
            pb = _load_json(pb_file, None)
            if not isinstance(pb, dict) or not pb.get("steps"):
                continue
            pb_kw = _keywords(f"{pb.get('name', '')} {pb.get('goal_pattern', '')}")
            overlap = len(q_kw & pb_kw)
            if overlap >= min_overlap and overlap > best_score:
                best_score = overlap
                best_pb = pb
    return best_pb


def format_learning_hints(goal: str) -> str:
    """Format matching playbook + guardrails as a compact sub-agent prompt hint."""
    parts: list[str] = []
    pb = find_matching_playbook(goal)
    if pb:
        step_lines = [f"  {i+1}. {s.get('tool')}({s.get('args', {})})" for i, s in enumerate(pb.get("steps", []))]
        parts.append(f"MATCHING PLAYBOOK '{pb.get('name')}':\n" + "\n".join(step_lines))
    guards = get_relevant_guardrails(goal, limit=3)
    if guards:
        g_lines = [
            f"  - Avoid {g.get('tool')} error ({g.get('error', '')[:80]})"
            + (f" -> Fix: {g.get('fix')}" if g.get("fix") else "")
            for g in guards
        ]
        parts.append("KNOWN GUARDRAILS:\n" + "\n".join(g_lines))
    return "\n\n".join(parts)


# ------------------------------------------------------------------
# Post-task reflection worker (SUBAGENT_MODEL / 250K TPM)
# ------------------------------------------------------------------
def record_correction(entity: str, rule: str, value: str, confidence: float = 0.9) -> None:
    """Persist a user correction as a high-confidence semantic fact."""
    try:
        from core.memory_engine import upsert_fact
        upsert_fact(entity=entity, relation=rule, value=value, confidence=confidence)
    except Exception as e:
        logger.debug("record_correction skipped: %s", e)


def _extract_reflection_with_llm(goal: str, steps: list[dict[str, Any]], status: str, result: str) -> dict[str, Any]:
    if not GOOGLE_API_KEY:
        return {}
    try:
        from google import genai
        client = genai.Client(api_key=GOOGLE_API_KEY)
        prompt = (
            "Analyze this sub-agent run and return ONLY JSON:\n"
            '{"playbook_name": "<short_snake_case or empty>", '
            '"guardrail": {"tool": "<name or empty>", "error": "<err>", "fix": "<fix>"}, '
            '"fact": {"entity": "<name or empty>", "relation": "<key>", "value": "<val>"}}\n'
            f"Goal: {goal}\nStatus: {status}\nResult: {result}\n"
            f"Steps: {json.dumps(steps[:8])[:1500]}"
        )
        resp = client.models.generate_content(
            model=SUBAGENT_MODEL,
            contents=prompt,
            config={"temperature": 0.1, "max_output_tokens": 256},
        )
        return _extract_json_dict(getattr(resp, "text", "") or "")
    except Exception as e:
        logger.debug("Reflection LLM call skipped: %s", e)
        return {}


def reflect_on_task(
    goal: str,
    steps: list[dict[str, Any]],
    status: str,
    result: str,
    use_llm: bool = True,
) -> dict[str, Any]:
    """Extract guardrails, semantic facts, and reusable playbooks after a sub-agent run."""
    recorded: dict[str, Any] = {"playbook": None, "guardrails": 0, "fact": None}

    # Always capture deterministic tool errors immediately (zero API cost)
    for st in steps:
        out_text = str(st.get("output", ""))
        if out_text.startswith("ERROR"):
            record_guardrail(st.get("tool", ""), out_text)
            recorded["guardrails"] += 1

    # Save successful multi-step runs (>= 2 steps) as reusable playbooks
    if status == "completed" and len(steps) >= 2:
        pb_name = _slugify(goal)
        if use_llm:
            extracted = _extract_reflection_with_llm(goal, steps, status, result)
            if extracted.get("playbook_name"):
                pb_name = str(extracted["playbook_name"])
            g = extracted.get("guardrail") or {}
            if isinstance(g, dict) and g.get("tool") and g.get("error"):
                record_guardrail(g["tool"], g["error"], g.get("fix", ""))
                recorded["guardrails"] += 1
            f = extracted.get("fact") or {}
            if isinstance(f, dict) and f.get("entity") and f.get("relation") and f.get("value"):
                record_correction(f["entity"], f["relation"], f["value"], confidence=0.85)
                recorded["fact"] = f
        pb_path = save_playbook(pb_name, goal, steps)
        recorded["playbook"] = str(pb_path)

    return recorded
