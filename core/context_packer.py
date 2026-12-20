# core/context_packer.py
"""Token-budgeted & ambient context packer for DNA's two-tier model routing.

Keeps Gemma 4's prompt overhead strictly bounded (protecting 16K TPM) and
gives Gemini Live compact ambient awareness (active window, active file,
clipboard/last error, recent subagent results) without dumping full files.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger("dna.context_packer")

CHARS_PER_TOKEN = 4

# Per-slot hard token caps by mode
BUDGETS: dict[str, dict[str, int]] = {
    "main": {
        "identity": 200,
        "ambient": 150,
        "memory": 400,
        "history": 300,
        "blackboard": 200,
    },
    "live": {
        "identity": 0,
        "ambient": 140,
        "memory": 60,
        "history": 0,
        "blackboard": 50,
    },
    "subagent": {
        "identity": 250,
        "ambient": 350,
        "memory": 1200,
        "history": 800,
        "blackboard": 600,
    },
}


def estimate_tokens(text: str) -> int:
    """Fast conservative token estimate (~4 chars per token)."""
    if not text:
        return 0
    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _truncate_to_tokens(text: str, max_tokens: int) -> str:
    if max_tokens <= 0 or not text:
        return ""
    max_chars = max_tokens * CHARS_PER_TOKEN
    text = text.strip()
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


def _tokenize_query(query: str) -> set[str]:
    stop = {"the", "and", "for", "that", "this", "with", "from", "you", "your", "are", "was", "can", "how", "what"}
    words = re.findall(r"[a-z0-9_]{3,}", (query or "").lower())
    return {w for w in words if w not in stop}


def _collect_identity() -> str:
    parts: list[str] = []
    try:
        from pipeline.memory import get_preferences
        prefs = get_preferences()
        if prefs:
            lines = [f"- {k}: {v}" for k, v in list(prefs.items())[:12]]
            parts.append("USER PREFERENCES:\n" + "\n".join(lines))
    except Exception:
        pass
    try:
        from core.projects import get_active_project, read_context_section
        active_project = get_active_project()
        if active_project:
            section = read_context_section(active_project)
            if section:
                parts.append(f"ACTIVE PROJECT [{active_project}]:\n{section}")
            else:
                parts.append(f"ACTIVE PROJECT [{active_project}]: no notes yet.")
    except Exception:
        pass
    return "\n".join(parts)


def get_ambient_context() -> str:
    """Collect lightweight live awareness: active window, active file, last error."""
    parts: list[str] = []
    try:
        from core.window_monitor import get_current_context
        win_ctx = get_current_context()
        if win_ctx:
            parts.append(f"Active Window: {win_ctx}")
    except Exception:
        pass
    try:
        from core.session import get as session_get
        active_file = session_get("active_file")
        if active_file:
            parts.append(f"Active File: {active_file}")
        last_error = session_get("last_error")
        if last_error:
            parts.append(f"Last Error: {str(last_error)[:220]}")
    except Exception:
        pass
    return "\n".join(parts)


def _collect_memory(query: str, max_tokens: int) -> str:
    """Retrieve ranked memories via SQLite FTS5 memory_engine, falling back to markdown."""
    if max_tokens <= 0:
        return ""
    try:
        from core.memory_engine import recall
        recalled = recall(query=query, token_budget=max_tokens)
        if recalled:
            return recalled
    except Exception as e:
        logger.debug("memory_engine.recall unavailable (%s); using markdown fallback.", e)
    memory_file = Path("data/memory/corpus/persistent_memory.md")
    if not memory_file.exists():
        return ""
    try:
        raw = memory_file.read_text(encoding="utf-8").strip()
    except Exception as e:
        logger.debug("Failed reading persistent_memory.md: %s", e)
        return ""
    if not raw:
        return ""

    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return ""

    q_tokens = _tokenize_query(query)
    if not q_tokens:
        # No query keywords: prefer the most recent lines within budget
        selected: list[str] = []
        used = 0
        for ln in reversed(lines):
            cost = estimate_tokens(ln) + 1
            if used + cost > max_tokens:
                break
            selected.append(ln)
            used += cost
        selected.reverse()
        return "\n".join(selected)

    scored: list[tuple[int, int, str]] = []
    for idx, ln in enumerate(lines):
        ln_low = ln.lower()
        hits = sum(1 for tok in q_tokens if tok in ln_low)
        scored.append((hits, idx, ln))

    # Keep matching lines first (higher hit count, then more recent)
    matched = [item for item in scored if item[0] > 0]
    matched.sort(key=lambda x: (x[0], x[1]), reverse=True)
    candidates = [item[2] for item in matched] if matched else list(reversed(lines[-12:]))

    chosen: list[str] = []
    used = 0
    for ln in candidates:
        cost = estimate_tokens(ln) + 1
        if used + cost > max_tokens:
            if not chosen:
                chosen.append(_truncate_to_tokens(ln, max_tokens))
            break
        chosen.append(ln)
        used += cost
    return "\n".join(chosen)


def _collect_history(limit: int = 4) -> str:
    try:
        from skills.chat_skill import get_history_context
        return get_history_context(limit=limit) or ""
    except Exception:
        return ""


def _collect_blackboard(limit: int = 3) -> str:
    try:
        from core.blackboard import get_global_blackboard
        bb = get_global_blackboard()
        recent = bb.get_recent_history(limit=limit) or []
        lines: list[str] = []
        for msg in recent:
            agent_id = getattr(msg, "agent_id", "AGENT")
            action = getattr(msg, "action", "")
            payload = getattr(msg, "payload", {})
            if isinstance(payload, dict):
                summary = payload.get("result") or payload.get("error") or str(payload)
            else:
                summary = str(payload)
            summary = " ".join(str(summary).split())[:140]
            lines.append(f"[{agent_id}:{action}] {summary}")
        return "\n".join(lines)
    except Exception:
        return ""


def pack_context(query: str = "", mode: str = "main") -> dict[str, Any]:
    """Pack bounded context slots for the requested routing tier.

    Args:
        query: Current user utterance or task text for keyword-ranked recall.
        mode: "main" (Gemma 4, <=1,250 tok), "live" (<=250 tok), or "subagent".

    Returns:
        {"text": str, "tokens": dict[str, int], "total_tokens": int, "mode": str}
    """
    tier = mode if mode in BUDGETS else "main"
    caps = BUDGETS[tier]

    sections: list[str] = []
    usage: dict[str, int] = {}

    if caps["identity"] > 0:
        ident = _truncate_to_tokens(_collect_identity(), caps["identity"])
        usage["identity"] = estimate_tokens(ident)
        if ident:
            sections.append(ident)

    if caps["ambient"] > 0:
        amb = _truncate_to_tokens(get_ambient_context(), caps["ambient"])
        usage["ambient"] = estimate_tokens(amb)
        if amb:
            sections.append("AMBIENT CONTEXT:\n" + amb)

    if caps["memory"] > 0:
        mem = _truncate_to_tokens(_collect_memory(query, caps["memory"]), caps["memory"])
        usage["memory"] = estimate_tokens(mem)
        if mem:
            sections.append("RELEVANT MEMORY:\n" + mem)

    if caps["history"] > 0:
        hist = _truncate_to_tokens(_collect_history(limit=4), caps["history"])
        usage["history"] = estimate_tokens(hist)
        if hist:
            sections.append("RECENT CONVERSATION:\n" + hist)

    if caps["blackboard"] > 0:
        bb = _truncate_to_tokens(_collect_blackboard(limit=3), caps["blackboard"])
        usage["blackboard"] = estimate_tokens(bb)
        if bb:
            sections.append("RECENT SUBAGENT RESULTS:\n" + bb)

    packed_text = "\n\n".join(sections)
    return {
        "text": packed_text,
        "tokens": usage,
        "total_tokens": sum(usage.values()),
        "mode": tier,
    }
