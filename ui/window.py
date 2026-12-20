# ui/window.py
"""UI window entrypoint — launches native top-center PySide6 orb overlay by default.

No Chrome window, no React server, and no WebSocket bridge required during normal runs.
`broadcast_agent_log()` remains available as a lightweight status hook for the orb pill.
"""

from __future__ import annotations

import logging

from ui.orb_overlay import push_orb_status, run_orb_overlay

logger = logging.getLogger("dna.ui.window")


def broadcast_agent_log(agent_name: str, message: str, level: str = "info") -> None:
    """Push a compact status line directly into the floating orb overlay."""
    try:
        push_orb_status(agent_name, message, level)
    except Exception as e:
        logger.debug("Orb status push failed: %s", e)


def run_assistant_window() -> bool:
    """Run the lightweight native PySide6 floating orb overlay."""
    logger.info("Starting native DNA floating orb overlay...")
    return run_orb_overlay()
