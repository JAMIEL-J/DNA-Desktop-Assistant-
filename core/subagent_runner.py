# core/subagent_runner.py
"""Dynamic sub-agent worker runner using SUBAGENT_MODEL (gemini-3.5-flash-lite).

Keeps heavy tool execution (web browsing, local files, Gmail/Composio, multi-step
tasks) isolated inside the 250K TPM / 500 RPD sub-agent quota, returning only a
compact 2-3 sentence summary back to the Gemma 4 main orchestrator (16K TPM).
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from config import GOOGLE_API_KEY, SUBAGENT_MODEL

logger = logging.getLogger("dna.subagent")

MAX_STEPS = 6
MAX_TOOL_OUTPUT_CHARS = 4000
MAX_SUMMARY_CHARS = 450


@dataclass
class SubagentTask:
    task_id: str
    role: str
    goal: str
    status: str = "running"  # running | completed | cancelled | error
    result: str = ""
    error: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    future: Optional[Future] = None



def _tool_to_orb_state(tool_name: str) -> tuple[str, str]:
    """Map a tool name to a ThinkingOrb visual state and short pill status."""
    name = (tool_name or "").strip().lower()
    if any(k in name for k in ("search", "navigate", "snapshot", "fetch", "browse")):
        return "searching", "Searching...."
    if any(k in name for k in ("desktop_", "click", "drag", "type", "fill", "press", "hotkey")):
        return "shaping", "Agent shaping..."
    if any(k in name for k in ("spawn", "plan")):
        return "planning", "Agent planning..."
    if any(k in name for k in ("write", "edit", "create", "build", "code", "file")):
        return "solving", "Solving...."
    return "working", "Working...."


def _push_orb_state(state: str, label: str = "") -> None:
    try:
        from core.session import update as session_update
        session_update("assistant_state", state)
    except Exception:
        pass
    try:
        from ui.orb_overlay import push_orb_status
        push_orb_status("SUBAGENT", label, "info")
    except Exception:
        pass


def _truncate(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"... [truncated {len(text) - limit} chars]"


def _compact_summary(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _parse_json_object(raw: str) -> dict[str, Any]:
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
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            try:
                data = json.loads(text[start : end + 1])
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
        return {}


class SubagentRunner:
    """Thread-pool runner for isolated, cancellable Gemini 3.5 Flash Lite sub-agents."""

    def __init__(self, max_workers: int = 4):
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="dna-subagent")
        self._tasks: dict[str, SubagentTask] = {}
        self._lock = threading.Lock()
        self._google_client = None

    def _get_client(self):
        if not GOOGLE_API_KEY:
            raise RuntimeError("GOOGLE_API_KEY is not configured.")
        if self._google_client is None:
            from google import genai
            self._google_client = genai.Client(api_key=GOOGLE_API_KEY)
        return self._google_client

    def _call_model(self, system_prompt: str, messages: list[dict[str, str]]) -> str:
        """Call SUBAGENT_MODEL (gemini-3.5-flash-lite), falling back to OpenRouter on failure."""
        try:
            client = self._get_client()
            contents = [
                {"role": ("user" if m["role"] == "user" else "model"), "parts": [{"text": m["content"]}]}
                for m in messages
            ]
            resp = client.models.generate_content(
                model=SUBAGENT_MODEL,
                contents=contents,
                config={
                    "system_instruction": system_prompt,
                    "temperature": 0.2,
                    "max_output_tokens": 1024,
                },
            )
            return (getattr(resp, "text", "") or "").strip()
        except Exception as e:
            logger.warning("Sub-agent %s failed (%s); falling back to OpenRouter.", SUBAGENT_MODEL, e)
            from pipeline.openrouter_client import call_openrouter_fallback
            joined = "\n\n".join(f"{m['role'].upper()}: {m['content']}" for m in messages[-6:])
            return call_openrouter_fallback(prompt=joined, system_instruction=system_prompt)

    def _execute_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        tool_map: dict[str, Callable[..., Any]],
    ) -> str:
        func = tool_map.get(tool_name)
        if not func:
            return f"ERROR: Unknown tool '{tool_name}'."
        try:
            # Respect safety confirmation gate if present
            from core.safety import is_tool_dangerous
            if is_tool_dangerous(tool_name):
                return f"CONFIRMATION_REQUIRED: Tool '{tool_name}' requires explicit user confirmation before running."
        except Exception:
            pass
        try:
            out = func(**args) if isinstance(args, dict) else func()
            return _truncate(out)
        except TypeError:
            try:
                out = func(args)
                return _truncate(out)
            except Exception as e:
                return f"ERROR executing '{tool_name}': {e}"
        except Exception as e:
            return f"ERROR executing '{tool_name}': {e}"

    def _run_loop(
        self,
        task: SubagentTask,
        tool_map: dict[str, Callable[..., Any]],
        on_complete: Optional[Callable[[SubagentTask], None]] = None,
    ) -> None:
        tool_names = sorted(tool_map.keys())
        system_prompt = (
            f"You are a focused DNA sub-agent acting as: {task.role}.\n"
            f"Available tools: {', '.join(tool_names) if tool_names else 'none'}.\n"
            "Respond ONLY with a JSON object in one of two shapes:\n"
            '1) {"action": "tool", "tool": "<name>", "args": {...}}\n'
            '2) {"action": "done", "summary": "<concise 1-3 sentence result for the user>"}\n'
            "Keep the final summary brief and direct—no markdown."
        )
        try:
            from core.reflection import format_learning_hints
            hints = format_learning_hints(task.goal)
            if hints:
                system_prompt += "\n\n" + hints
        except Exception:
            pass
        history: list[dict[str, str]] = [{"role": "user", "content": f"Goal: {task.goal}"}]
        executed_steps: list[dict[str, Any]] = []

        try:
            _push_orb_state("planning", "Agent planning...")
            for step in range(1, MAX_STEPS + 1):
                if task.cancel_event.is_set():
                    task.status = "cancelled"
                    task.result = "Stopped."
                    return

                raw = self._call_model(system_prompt, history)
                if task.cancel_event.is_set():
                    task.status = "cancelled"
                    task.result = "Stopped."
                    return

                parsed = _parse_json_object(raw)
                action = str(parsed.get("action", "")).lower()

                if action == "done" or (not action and raw):
                    summary = parsed.get("summary") or raw
                    task.status = "completed"
                    task.result = _compact_summary(summary)
                    _push_orb_state("composing", task.result)
                    return

                if action == "tool":
                    tool_name = str(parsed.get("tool", "")).strip()
                    args = parsed.get("args") if isinstance(parsed.get("args"), dict) else {}
                    orb_st, orb_lbl = _tool_to_orb_state(tool_name)
                    _push_orb_state(orb_st, orb_lbl)
                    logger.info("[subagent:%s] step %d -> %s(%s)", task.task_id, step, tool_name, list(args.keys()))
                    tool_output = self._execute_tool(tool_name, args, tool_map)
                    executed_steps.append({"tool": tool_name, "args": args, "output": tool_output[:300]})
                    history.append({"role": "assistant", "content": raw})
                    history.append({
                        "role": "user",
                        "content": f"Tool '{tool_name}' result:\n{tool_output}\nContinue or return done.",
                    })
                    continue

                history.append({"role": "assistant", "content": raw})
                history.append({"role": "user", "content": "Reply with valid JSON: action=tool or action=done."})

            task.status = "completed"
            task.result = "Finished max steps without a final summary."
        except Exception as e:
            logger.error("[subagent:%s] Failed: %s", task.task_id, e, exc_info=True)
            task.status = "error"
            task.error = str(e)
            task.result = _compact_summary(f"Sub-agent failed: {e}")
        finally:
            task.finished_at = time.time()
            if executed_steps and task.status in ("completed", "error"):
                try:
                    from core.reflection import reflect_on_task
                    threading.Thread(
                        target=reflect_on_task,
                        args=(task.goal, executed_steps, task.status, task.result),
                        daemon=True,
                    ).start()
                except Exception as refl_err:
                    logger.debug("reflection trigger skipped: %s", refl_err)
            if on_complete:
                try:
                    on_complete(task)
                except Exception as cb_err:
                    logger.debug("on_complete callback error: %s", cb_err)

    def spawn(
        self,
        role: str,
        goal: str,
        tool_map: dict[str, Callable[..., Any]],
        task_id: Optional[str] = None,
        on_complete: Optional[Callable[[SubagentTask], None]] = None,
    ) -> SubagentTask:
        tid = task_id or f"sub_{uuid.uuid4().hex[:8]}"
        task = SubagentTask(task_id=tid, role=role.strip() or "worker", goal=goal.strip())
        with self._lock:
            self._tasks[tid] = task
        task.future = self._executor.submit(self._run_loop, task, tool_map, on_complete)
        logger.info("[subagent:%s] Spawned role=%r model=%s", tid, task.role, SUBAGENT_MODEL)
        return task

    def cancel(self, task_id: str = "all") -> dict[str, Any]:
        stopped: list[str] = []
        with self._lock:
            targets = (
                [t for t in self._tasks.values() if t.status == "running"]
                if task_id == "all"
                else ([self._tasks[task_id]] if task_id in self._tasks else [])
            )
            for t in targets:
                if t.status == "running":
                    t.cancel_event.set()
                    t.status = "cancelled"
                    t.result = "Stopped."
                    stopped.append(t.task_id)
        return {"stopped": stopped, "count": len(stopped)}

    def list_active(self) -> list[dict[str, str]]:
        with self._lock:
            return [
                {"task_id": t.task_id, "role": t.role, "status": t.status, "goal": t.goal[:80]}
                for t in self._tasks.values()
                if t.status == "running"
            ]

    def get_task(self, task_id: str) -> Optional[SubagentTask]:
        with self._lock:
            return self._tasks.get(task_id)
