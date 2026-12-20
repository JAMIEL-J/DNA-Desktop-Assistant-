# skills/desktop_primitives.py
"""Universal app-agnostic desktop primitives for SubagentRunner (Skydive-style).

Works on any Windows app (Figma, VS Code, Explorer, Chrome, etc.) via generic
screen capture + mouse/keyboard injection (Pillow + pyautogui).
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger("dna.skill.desktop")

SCREENSHOT_PATH = Path("data") / "tmp" / "latest_screen.png"


def desktop_screenshot(save_path: str = "") -> str:
    """Capture the current desktop screen to a PNG file and return its path + size."""
    try:
        from PIL import ImageGrab
        target = Path(save_path) if save_path else SCREENSHOT_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        img = ImageGrab.grab()
        img.save(target)
        return f"Screenshot saved: {target} ({img.width}x{img.height})"
    except Exception as e:
        logger.error("desktop_screenshot failed: %s", e)
        return f"ERROR capturing screenshot: {e}"


def desktop_click(x: int, y: int, button: str = "left") -> str:
    """Move mouse to (x, y) and click (left, right, or middle)."""
    try:
        import pyautogui
        pyautogui.click(x=int(x), y=int(y), button=button)
        return f"Clicked {button} at ({x}, {y})."
    except Exception as e:
        return f"ERROR clicking ({x}, {y}): {e}"


def desktop_double_click(x: int, y: int) -> str:
    """Double-click at screen coordinates (x, y)."""
    try:
        import pyautogui
        pyautogui.doubleClick(x=int(x), y=int(y))
        return f"Double-clicked at ({x}, {y})."
    except Exception as e:
        return f"ERROR double-clicking ({x}, {y}): {e}"


def desktop_drag(x1: int, y1: int, x2: int, y2: int, duration: float = 0.3) -> str:
    """Drag mouse from (x1, y1) to (x2, y2)."""
    try:
        import pyautogui
        pyautogui.moveTo(int(x1), int(y1))
        pyautogui.dragTo(int(x2), int(y2), duration=float(duration), button="left")
        return f"Dragged from ({x1}, {y1}) to ({x2}, {y2})."
    except Exception as e:
        return f"ERROR dragging: {e}"


def desktop_scroll(clicks: int) -> str:
    """Scroll vertically (positive = up, negative = down)."""
    try:
        import pyautogui
        pyautogui.scroll(int(clicks))
        return f"Scrolled {clicks}."
    except Exception as e:
        return f"ERROR scrolling: {e}"


def desktop_type_text(text: str, interval: float = 0.01) -> str:
    """Type text into whichever window/field currently has focus."""
    try:
        import pyautogui
        pyautogui.write(str(text), interval=float(interval))
        return f"Typed {len(str(text))} chars."
    except Exception as e:
        return f"ERROR typing text: {e}"


def desktop_press_key(key: str) -> str:
    """Press a single keyboard key (e.g., enter, esc, tab, space, f)."""
    try:
        import pyautogui
        pyautogui.press(str(key).strip().lower())
        return f"Pressed '{key}'."
    except Exception as e:
        return f"ERROR pressing key '{key}': {e}"


def desktop_hotkey(keys: str) -> str:
    """Press a key combination (comma-separated, e.g., 'ctrl,s' or 'alt,tab')."""
    try:
        import pyautogui
        combo = [k.strip().lower() for k in str(keys).split(",") if k.strip()]
        if not combo:
            return "ERROR: No keys provided."
        pyautogui.hotkey(*combo)
        return f"Pressed hotkey: {'+'.join(combo)}."
    except Exception as e:
        return f"ERROR pressing hotkey '{keys}': {e}"


TOOLS = {
    "desktop_screenshot": desktop_screenshot,
    "desktop_click": desktop_click,
    "desktop_double_click": desktop_double_click,
    "desktop_drag": desktop_drag,
    "desktop_scroll": desktop_scroll,
    "desktop_type_text": desktop_type_text,
    "desktop_press_key": desktop_press_key,
    "desktop_hotkey": desktop_hotkey,
}
