# ui/orb_overlay.py
"""Native floating desktop orb overlay powered by PySide6 + QWebEngineView.

Renders the standalone dotted-3D ThinkingOrb (ui/orb_web/orb.html,
libraries.dev/orbs style) as a frameless, transparent, always-on-top
top-center pill over Windows apps—with no Chrome window, no Matrix OS UI,
and no React server.

Controls:
- Click orb -> interrupt speech & cancel active sub-agent tasks.
- Drag -> reposition along the top of the screen.
- Double-Esc (when focused) -> stop speaking & cancel tasks.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from core.session import snapshot as session_snapshot

logger = logging.getLogger("dna.ui.orb")

ORB_HTML_PATH = Path(__file__).resolve().parent / "orb_web" / "orb.html"

_status_lock = threading.Lock()
_status_override: dict[str, object] = {"text": "", "agent": "NEXUS", "ts": 0.0}


def push_orb_status(agent_name: str, message: str, level: str = "info") -> None:
    """Thread-safe helper to push a short 1-line status into the floating orb."""
    cleaned = " ".join(str(message or "").split())
    if len(cleaned) > 90:
        cleaned = cleaned[:87].rstrip() + "..."
    with _status_lock:
        _status_override["agent"] = (agent_name or "NEXUS").upper()
        _status_override["text"] = cleaned
        _status_override["level"] = level
        _status_override["ts"] = time.time()


def _get_status_override(max_age: float = 4.0) -> str:
    with _status_lock:
        ts = float(_status_override.get("ts") or 0.0)
        if ts and (time.time() - ts) <= max_age:
            return str(_status_override.get("text") or "")
    return ""


def _default_interrupt() -> None:
    """Interrupt Piper TTS playback and cancel any running sub-agent tasks."""
    try:
        from pipeline.tts import stop_speaking
        stop_speaking()
    except Exception:
        pass
    try:
        from core.nexus import NexusOrchestrator
        NexusOrchestrator().cancel_task("all")
    except Exception:
        pass


def _map_orb_state(raw_state: str, is_speaking: bool) -> str:
    s = (raw_state or "").strip().lower()
    if s in ("working", "searching", "solving", "thinking", "planning", "listening", "connecting", "weaving", "composing", "breathing", "shaping"):
        return s
    if s == "processing":
        return "working"
    if is_speaking or s == "speaking":
        return "composing"
    if s == "listening":
        return "listening"
    return "breathing"


def run_orb_overlay(on_interrupt: Optional[Callable[[], None]] = None) -> bool:
    """Launch the frameless transparent floating ThinkingOrb overlay."""
    from PySide6.QtCore import QPoint, Qt, QTimer, QUrl
    from PySide6.QtGui import QColor
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QWidget

    interrupt_cb = on_interrupt or _default_interrupt

    class FloatingOrbWindow(QWidget):
        COMPACT_W = 68
        EXPANDED_W = 390
        HEIGHT = 64

        def __init__(self):
            super().__init__()
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
                | Qt.WindowType.NoDropShadowWindowHint
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            if __import__("sys").platform == "win32":
                try:
                    import ctypes
                    hwnd = int(self.winId())
                    dwmapi = ctypes.windll.dwmapi
                    # 33 = DWMWA_WINDOW_CORNER_PREFERENCE (1 = DWMWCP_DONOTROUND)
                    dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(1)), 4)
                    # 34 = DWMWA_BORDER_COLOR (0xFFFFFFFE = DWMWA_COLOR_NONE)
                    dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(ctypes.c_uint(0xFFFFFFFE)), 4)
                except Exception:
                    pass

            self._drag_origin: Optional[QPoint] = None
            self._press_pos: Optional[QPoint] = None
            self._dragged = False
            self._last_esc_ts = 0.0
            self._last_payload = ""

            self.view = QWebEngineView(self)
            self.view.page().setBackgroundColor(QColor(0, 0, 0, 0))
            self.view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.view.setStyleSheet("background: transparent;")
            self.view.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.view.load(QUrl.fromLocalFile(str(ORB_HTML_PATH)))

            self.resize(self.COMPACT_W, self.HEIGHT)
            self.view.setGeometry(0, 0, self.COMPACT_W, self.HEIGHT)
            self._center_top()

            self._timer = QTimer(self)
            self._timer.timeout.connect(self._tick)
            self._timer.start(80)

        def showEvent(self, event) -> None:
            super().showEvent(event)
            if __import__("sys").platform == "win32":
                try:
                    import ctypes
                    hwnd = int(self.winId())
                    dwmapi = ctypes.windll.dwmapi
                    # 2 = DWMWA_NCRENDERING_POLICY (1 = DWMNCRP_DISABLED)
                    dwmapi.DwmSetWindowAttribute(hwnd, 2, ctypes.byref(ctypes.c_int(1)), 4)
                    # 33 = DWMWA_WINDOW_CORNER_PREFERENCE (1 = DWMWCP_DONOTROUND)
                    dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(ctypes.c_int(1)), 4)
                    # 34 = DWMWA_BORDER_COLOR (0xFFFFFFFE = DWMWA_COLOR_NONE)
                    dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(ctypes.c_uint(0xFFFFFFFE)), 4)
                except Exception:
                    pass

        def _center_top(self) -> None:
            screen = QApplication.primaryScreen()
            if not screen:
                return
            geo = screen.availableGeometry()
            x = geo.x() + (geo.width() - self.width()) // 2
            y = geo.y() + 8
            self.move(x, y)

        def _tick(self) -> None:
            snap = session_snapshot() or {}
            raw_state = str(snap.get("assistant_state") or "sleeping")
            is_speaking = bool(snap.get("is_speaking"))
            orb_state = _map_orb_state(raw_state, is_speaking)
            mic_level = max(0.0, min(1.0, float(snap.get("mic_level") or 0.0)))

            override = _get_status_override()
            if override:
                text = override
            elif orb_state == "listening":
                text = str(snap.get("last_command") or "").strip()
            elif orb_state in ("composing", "working", "searching", "solving", "thinking", "planning", "shaping"):
                text = str(snap.get("last_result") or snap.get("last_command") or "").strip()
            else:
                text = ""

            if len(text) > 72:
                text = text[:69].rstrip() + "..."

            target_w = self.EXPANDED_W if orb_state != "breathing" else self.COMPACT_W
            if target_w != self.width():
                cx = self.x() + self.width() // 2
                self.resize(target_w, self.HEIGHT)
                self.view.setGeometry(0, 0, target_w, self.HEIGHT)
                self.move(cx - target_w // 2, self.y())

            payload = json.dumps([orb_state, text, round(mic_level, 2)])
            if payload != self._last_payload:
                self._last_payload = payload
                js = f"window.updateOrb && window.updateOrb({json.dumps(orb_state)}, {json.dumps(text)}, {mic_level:.2f});"
                self.view.page().runJavaScript(js)

        def mousePressEvent(self, event) -> None:
            if event.button() == Qt.MouseButton.LeftButton:
                self._press_pos = event.globalPosition().toPoint()
                self._drag_origin = self._press_pos - self.frameGeometry().topLeft()
                self._dragged = False

        def mouseMoveEvent(self, event) -> None:
            if self._drag_origin is not None:
                cur = event.globalPosition().toPoint()
                if self._press_pos and (cur - self._press_pos).manhattanLength() > 5:
                    self._dragged = True
                if self._dragged:
                    self.move(cur - self._drag_origin)

        def mouseReleaseEvent(self, event) -> None:
            if event.button() == Qt.MouseButton.LeftButton:
                was_click = not self._dragged
                self._drag_origin = None
                self._press_pos = None
                if was_click:
                    logger.info("Orb clicked — interrupting speech and active tasks.")
                    interrupt_cb()
                    push_orb_status("NEXUS", "Stopped.", "info")

        def keyPressEvent(self, event) -> None:
            if event.key() == Qt.Key.Key_Escape:
                now = time.time()
                if (now - self._last_esc_ts) <= 0.6:
                    logger.info("Double-Esc detected — stopping speech and active tasks.")
                    interrupt_cb()
                    push_orb_status("NEXUS", "Stopped.", "info")
                    self._last_esc_ts = 0.0
                else:
                    self._last_esc_ts = now

    app = QApplication.instance() or QApplication([])
    win = FloatingOrbWindow()
    win.show()
    logger.info("Native ThinkingOrb overlay started (libraries.dev/orbs style).")
    app.exec()
    return True
