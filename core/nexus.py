# core/nexus.py
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Any, Optional

from config import GEMMA_PRIMARY_MODEL, SUBAGENT_MODEL
from core.agent_base import AgentBase, AgentState
from core.blackboard import Blackboard, BlackboardMessage
from core.skill_registry import get_tool_map
from core.subagent_runner import SubagentRunner, SubagentTask
from pipeline.llm_agent import handle_complex_command

logger = logging.getLogger('dna.nexus')


class NexusOrchestrator(AgentBase):
    """Single main orchestrator (Gemma 4 31B/26B) with dynamic sub-agent spawning.

    - Main orchestrator handles lightweight intent routing and brief replies (16K TPM).
    - Multi-step/heavy work is dispatched to SubagentRunner using SUBAGENT_MODEL
      (gemini-3.5-flash-lite, 250K TPM / 500 RPD) and returns compact summaries.
    """

    def __init__(self, blackboard: Optional[Blackboard] = None):
        if blackboard is None:
            from core.blackboard import get_global_blackboard
            blackboard = get_global_blackboard()
        super().__init__("NEXUS", blackboard)
        self.state = AgentState.READY
        self.subagents = SubagentRunner()

    def diagnose(self) -> dict:
        running = [t["task_id"] for t in self.subagents.list_active()]
        return {
            "status": "ready",
            "detail": (
                f"NEXUS single orchestrator online "
                f"(main={GEMMA_PRIMARY_MODEL}, subagent={SUBAGENT_MODEL})."
            ),
            "active_subagents": running,
        }

    def spawn_subagent(
        self,
        role: str,
        goal: str,
        task_id: Optional[str] = None,
    ) -> SubagentTask:
        """Spawn a background Gemini 3.5 Flash Lite sub-agent with the full tool map."""
        tool_map = get_tool_map()

        def _on_done(task: SubagentTask) -> None:
            status = "success" if task.status == "completed" else (
                "cancelled" if task.status == "cancelled" else "error"
            )
            msg = BlackboardMessage(
                agent_id=f"SUBAGENT:{task.role}",
                action="subagent_complete",
                payload={"role": task.role, "result": task.result, "status": task.status},
                status=status,
                task_id=task.task_id,
            )
            self.blackboard.post(msg)
            try:
                from ui.window import broadcast_agent_log
                broadcast_agent_log(task.role.upper(), task.result, status)
            except Exception:
                pass

        return self.subagents.spawn(
            role=role,
            goal=goal,
            tool_map=tool_map,
            task_id=task_id,
            on_complete=_on_done,
        )

    def cancel_task(self, task_id: str = "all") -> dict[str, Any]:
        """Signal one or all active sub-agent tasks to stop immediately."""
        return self.subagents.cancel(task_id)

    def execute(self, task: str, context: dict | None = None) -> BlackboardMessage:
        self.transition(AgentState.BUSY)
        task_id = (context or {}).get("task_id") or f"task_{uuid.uuid4().hex[:8]}"
        start_time = time.perf_counter()

        try:
            task_lower = (task or "").strip().lower()

            if any(p in task_lower for p in ("status of all agents", "agent status", "swarm status")):
                result = self.diagnose()["detail"]
            elif task_lower in ("stop", "cancel", "stop task", "cancel task", "abort"):
                info = self.cancel_task("all")
                result = "Stopped." if info["count"] else "Nothing running."
            else:
                tool_map = dict(get_tool_map())
                # Expose dynamic sub-agent spawn & stop tools to the main Gemma 4 agent
                tool_map["spawn_subagent"] = lambda role="worker", goal=task: (
                    f"Started {self.spawn_subagent(role=role, goal=goal).task_id}."
                )
                tool_map["stop_task"] = lambda target="all": (
                    "Stopped." if self.cancel_task(target)["count"] else "Nothing running."
                )
                result = handle_complex_command(task, tool_map, agent="nexus")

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
