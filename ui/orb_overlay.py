# ui/orb_overlay.py
"""Native, zero-browser floating circular orb overlay for DNA (PySide6).

Floats at the top-center of the primary screen:
- Idle / Sleeping: 44x44 px translucent dark glass ring with breathing dot.
- Listening: expands into a pill with mic pulse + live voice transcript.
- Processing: pulsing accent ring + 1-line status update.
- Speaking: audio-reactive pulsing ring + short reply text.
Controls:
- Click orb -> interrupt speech & cancel active sub-agent tasks.
- Drag -> reposition along the top of the screen.
- Double-Esc (when focused or via global hook) -> stop speaking & cancel tasks.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from typing import Callable, Optional

from core.session import snapshot as session_snapshot

logger = logging.getLogger("dna.ui.orb")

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


def run_orb_overlay(on_interrupt: Optional[Callable[[], None]] = None) -> bool:
    """Launch the floating top-center PySide6 orb overlay event loop."""
    from PySide6.QtCore import QPoint, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QPainter, QPen
    from PySide6.QtWidgets import QApplication, QWidget

    interrupt_cb = on_interrupt or _default_interrupt

    class OrbOverlayWidget(QWidget):
        IDLE_SIZE = 44
        PILL_HEIGHT = 44
        MAX_PILL_WIDTH = 360

        def __init__(self):
            super().__init__()
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setCursor(Qt.CursorShape.PointingHandCursor)

            self._phase = 0.0
            self._state = "sleeping"
            self._mic_level = 0.0
            self._transcript = ""
            self._drag_origin: Optional[QPoint] = None
            self._press_pos: Optional[QPoint] = None
            self._dragged = False
            self._last_esc_ts = 0.0

            self.resize(self.IDLE_SIZE, self.IDLE_SIZE)
            self._center_top()

            self._timer = QTimer(self)
            self._timer.timeout.connect(self._tick)
            self._timer.start(60)  # ~16 fps lightweight polling

        def _center_top(self) -> None:
            screen = QApplication.primaryScreen()
            if not screen:
                return
            geo = screen.availableGeometry()
            x = geo.x() + (geo.width() - self.width()) // 2
            y = geo.y() + 12
            self.move(x, y)

        def _tick(self) -> None:
            snap = session_snapshot() or {}
            raw_state = str(snap.get("assistant_state") or "sleeping").lower()
            is_speaking = bool(snap.get("is_speaking"))

            if raw_state == "processing":
                self._state = "processing"
            elif is_speaking or raw_state == "speaking":
                self._state = "speaking"
            elif raw_state == "listening":
                self._state = "listening"
            else:
                self._state = "sleeping"

            self._mic_level = max(0.0, min(1.0, float(snap.get("mic_level") or 0.0)))

            override = _get_status_override()
            if override:
                text = override
            elif self._state == "listening":
                text = str(snap.get("last_command") or "").strip()
            elif self._state in ("speaking", "processing"):
                text = str(snap.get("last_result") or snap.get("last_command") or "").strip()
            else:
                text = ""

            if len(text) > 72:
                text = text[:69].rstrip() + "..."
            self._transcript = text

            # Smoothly expand between circular orb and rounded pill
            old_center_x = self.x() + self.width() // 2
            if self._transcript and self._state != "sleeping":
                fm = self.fontMetrics()
                text_w = fm.horizontalAdvance(self._transcript)
                target_w = max(self.IDLE_SIZE + 60, min(self.MAX_PILL_WIDTH, self.IDLE_SIZE + text_w + 26))
                if target_w != self.width():
                    self.resize(target_w, self.PILL_HEIGHT)
                    self.move(old_center_x - target_w // 2, self.y())
            elif self.width() != self.IDLE_SIZE:
                self.resize(self.IDLE_SIZE, self.IDLE_SIZE)
                self.move(old_center_x - self.IDLE_SIZE // 2, self.y())

            self._phase += 0.22 if self._state != "sleeping" else 0.09
            self.update()

        def paintEvent(self, event) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            w, h = self.width(), self.height()
            radius = h / 2.0

            # Translucent dark glass capsule / circle
            painter.setBrush(QColor(12, 12, 18, 220))
            if self._state == "listening":
                ring_color = QColor(255, 159, 69, 230)   # warm amber
            elif self._state == "processing":
                ring_color = QColor(125, 180, 255, 230)  # cool blue
            elif self._state == "speaking":
                ring_color = QColor(185, 131, 255, 235)  # violet
            else:
                ring_color = QColor(180, 180, 195, 110)  # subtle idle glass

            pen = QPen(ring_color, 2.0)
            painter.setPen(pen)
            painter.drawRoundedRect(1, 1, w - 2, h - 2, radius, radius)

            # Animated inner orb dot
            cx, cy = h / 2.0, h / 2.0
            pulse = 0.5 + 0.5 * math.sin(self._phase)
            if self._state == "speaking":
                dot_r = 6.5 + 5.0 * max(pulse, self._mic_level)
            elif self._state == "listening":
                dot_r = 6.0 + 4.5 * max(self._mic_level, pulse * 0.6)
            elif self._state == "processing":
                dot_r = 5.5 + 3.0 * pulse
            else:
                dot_r = 4.5 + 1.8 * pulse

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(ring_color)
            painter.drawEllipse(int(cx - dot_r), int(cy - dot_r), int(dot_r * 2), int(dot_r * 2))

            # Transcript / status text inside pill
            if self._transcript and w > self.IDLE_SIZE + 20:
                font = QFont("Segoe UI", 9)
                painter.setFont(font)
                painter.setPen(QColor(240, 240, 245, 245))
                painter.drawText(
                    int(h + 4), 0, int(w - h - 16), h,
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    self._transcript,
                )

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
    widget = OrbOverlayWidget()
    widget.show()
    logger.info("Native PySide6 Orb Overlay started at top-center.")
    app.exec()
    return True
