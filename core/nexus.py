# core/nexus.py
import json
import logging
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Optional

from config import GEMMA_PRIMARY_MODEL, SUBAGENT_MODEL
from core.agent_base import AgentBase, AgentState
from core.blackboard import Blackboard, BlackboardMessage
from core.skill_registry import get_tool_map
from pipeline.llm_agent import handle_complex_command

logger = logging.getLogger('dna.nexus')


class NexusOrchestrator(AgentBase):
    """Single main orchestrator (Gemma 4 31B/26B) with dynamic sub-agent spawning.

    Replaces the previous 7 hardcoded specialist agents. Heavy multi-step work
    is dispatched to isolated sub-agent tasks configured with SUBAGENT_MODEL
    (gemini-3.5-flash-lite, 250K TPM / 500 RPD) and tracked for cancellation.
    """

    def __init__(self, blackboard: Optional[Blackboard] = None):
        if blackboard is None:
            from core.blackboard import get_global_blackboard
            blackboard = get_global_blackboard()
        super().__init__("NEXUS", blackboard)
        self.state = AgentState.READY
        self._active_tasks: dict[str, threading.Event] = {}
        self._tasks_lock = threading.Lock()

    def diagnose(self) -> dict:
        with self._tasks_lock:
            running = list(self._active_tasks.keys())
        return {
            "status": "ready",
            "detail": (
                f"NEXUS single orchestrator online "
                f"(main={GEMMA_PRIMARY_MODEL}, subagent={SUBAGENT_MODEL})."
            ),
            "active_subagents": running,
        }

    def cancel_task(self, task_id: str = "all") -> dict[str, Any]:
        """Signal one or all active sub-agent tasks to stop."""
        stopped = []
        with self._tasks_lock:
            targets = (
                list(self._active_tasks.items())
                if task_id == "all"
                else ([(task_id, self._active_tasks[task_id])] if task_id in self._active_tasks else [])
            )
            for tid, cancel_event in targets:
                cancel_event.set()
                stopped.append(tid)
        return {"stopped": stopped, "count": len(stopped)}

    def execute(self, task: str, context: dict | None = None) -> BlackboardMessage:
        self.transition(AgentState.BUSY)
        task_id = (context or {}).get("task_id") or f"task_{uuid.uuid4().hex[:8]}"
        start_time = time.perf_counter()
        cancel_event = threading.Event()

        with self._tasks_lock:
            self._active_tasks[task_id] = cancel_event

        try:
            task_lower = (task or "").strip().lower()

            if any(p in task_lower for p in ("status of all agents", "agent status", "swarm status")):
                diag = self.diagnose()
                result = diag["detail"]
            elif task_lower in ("stop", "cancel", "stop task", "cancel task", "abort"):
                info = self.cancel_task("all")
                result = "Stopped." if info["count"] else "Nothing running."
            else:
                tool_map = get_tool_map()
                result = handle_complex_command(task, tool_map, agent="nexus")

            if cancel_event.is_set():
                result = "Stopped."

            try:
                from core.session import update as session_update
                session_update("active_agent", "NEXUS")
            except Exception:
                pass

            try:
                from ui.window import broadcast_agent_log
                broadcast_agent_log("NEXUS", f"Task completed: {result}", "success")
            except Exception:
                pass

            latency_ms = int((time.perf_counter() - start_time) * 1000)
            msg = BlackboardMessage(
                agent_id=self.agent_id,
                action="nexus_execution_complete",
                payload={"result": result, "latency_ms": latency_ms},
                status="success",
                task_id=task_id,
            )
            self.blackboard.post(msg)

            telemetry = {
                "agent_id": self.agent_id,
                "task_id": task_id,
                "action": "execute_task",
                "status": "success",
                "latency_ms": latency_ms,
                "tokens_in": 0,
                "tokens_out": 0,
                "model": GEMMA_PRIMARY_MODEL,
                "subagent_model": SUBAGENT_MODEL,
                "provider": "google",
                "timestamp": datetime.utcnow().isoformat() + "Z",
            }
            logger.info("TELEMETRY: %s", json.dumps(telemetry))

            self.transition(AgentState.READY)
            return msg

        except Exception as e:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            logger.error("[%s] Execution failed: %s", self.agent_id, e, exc_info=True)
            msg = BlackboardMessage(
                agent_id=self.agent_id,
                action="nexus_execution_failed",
                payload={"error": str(e), "latency_ms": latency_ms},
                status="error",
                task_id=task_id,
            )
            self.blackboard.post(msg)

            telemetry = {
                "agent_id": self.agent_id,
                "task_id": task_id,
                "action": "execute_task",
                "status": "error",
                "latency_ms": latency_ms,
                "tokens_in": 0,
                "tokens_out": 0,
                "model": GEMMA_PRIMARY_MODEL,
                "subagent_model": SUBAGENT_MODEL,
                "provider": "google",
                "timestamp": datetime.utcnow().isoformat() + "Z",
            }
            logger.info("TELEMETRY: %s", json.dumps(telemetry))

            self.transition(AgentState.READY)
            return msg

        finally:
            with self._tasks_lock:
                self._active_tasks.pop(task_id, None)
