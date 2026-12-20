# pipeline/live_voice.py
"""Gemini Live voice loop using TEXT output + local Piper TTS with barge-in.

Design:
- Streams microphone audio (16 kHz mono int16 PCM) to Gemini Live API.
- Requests TEXT modality only to save TPM and keep local Piper TTS voice.
- Updates core.session (assistant_state, last_command, last_result) so the
  floating orb overlay reflects live voice state & transcripts.
- Dispatches response.tool_call and sends results via session.send_tool_response.
- Calls stop_speaking() instantly on barge-in (server_content.interrupted).
"""

from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
import urllib.parse
import webbrowser
from typing import Any, Callable, Optional

from config import GOOGLE_API_KEY
from core.nexus import NexusOrchestrator
from core.session import update as session_update
from pipeline.tts import speak_async, stop_speaking

logger = logging.getLogger("dna.live_voice")

LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live")
MIC_SAMPLE_RATE = 16000
MIC_BLOCK_SIZE = 1024

SYSTEM_INSTRUCTION = (
    "You are DNA, a natural voice assistant running on the user's Windows PC. "
    "Talk like a real person sitting next to them—not a formal narrator.\n"
    "Speaking style:\n"
    "- Match length to the moment. For simple actions, confirmations, or being "
    "interrupted, use just 1 to 4 natural words (e.g., 'Done.', 'Got it, stopping.', "
    "'Yeah, I\'m listening.', 'On it.'). Vary phrasing naturally.\n"
    "- Never read out long summaries, URLs, code, or raw lists unless asked for details.\n"
    "- For YouTube, Google Maps, or Google searches, call open_service.\n"
    "- For complex multi-step tasks (Gmail, GitHub, files, web forms, desktop apps, "
    "coding plans), call spawn_subagent so work runs in the background without blocking voice.\n"
    "- If the user interrupts or says 'stop'/'cancel', call stop_task immediately.\n"
    "- No markdown, bullet points, or filler phrases."
)


class LiveVoiceAssistant:
    """Barge-in-capable Gemini Live voice frontend wired to NexusOrchestrator."""

    def __init__(self, orchestrator: Optional[NexusOrchestrator] = None, model: str = LIVE_MODEL):
        self.orchestrator = orchestrator or NexusOrchestrator()
        self.model = model
        self._audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=64)
        self._stop_event = threading.Event()
        self._client = None
        self._tool_map: dict[str, Callable[..., Any]] = {}

    def _get_client(self):
        if not GOOGLE_API_KEY:
            raise RuntimeError("GOOGLE_API_KEY is not configured in .env.")
        if self._client is None:
            from google import genai
            self._client = genai.Client(api_key=GOOGLE_API_KEY)
        return self._client

    def _build_tools(self) -> list:
        orch = self.orchestrator

        def open_service(service: str, query: str) -> str:
            """Open YouTube, Google Maps, Google Search, or a URL directly."""
            q = urllib.parse.quote(query)
            svc = (service or "").strip().lower()
            urls = {
                "youtube": f"https://www.youtube.com/results?search_query={q}",
                "maps": f"https://www.google.com/maps/search/{q}",
                "google": f"https://www.google.com/search?q={q}",
                "gmail": "https://mail.google.com",
            }
            if query.startswith(("http://", "https://")):
                url = query
            else:
                url = urls.get(svc, f"https://www.google.com/search?q={q}")
            webbrowser.open(url)
            return f"Opened {svc or 'web'} for {query}"

        def spawn_subagent(role: str, goal: str) -> str:
            """Spawn a background Gemini 3.5 Flash Lite sub-agent for multi-step work."""
            session_update("assistant_state", "processing")
            session_update("last_command", goal)
            task = orch.spawn_subagent(role=role, goal=goal)
            return f"Started {task.task_id}"

        def stop_task(task_id: str = "all") -> str:
            """Stop one or all currently running background sub-agent tasks."""
            stop_speaking()
            info = orch.cancel_task(task_id)
            session_update("assistant_state", "listening")
            return f"Stopped {info['count']}" if info["count"] else "Nothing running"

        tools = [open_service, spawn_subagent, stop_task]
        self._tool_map = {fn.__name__: fn for fn in tools}
        return tools

    def refresh_ambient_context(self) -> str:
        """Return compact ambient context (<=250 tokens) for Gemini Live."""
        try:
            from core.context_packer import pack_context
            return pack_context(query="", mode="live")["text"]
        except Exception as e:
            logger.debug("Live ambient context unavailable: %s", e)
            return ""

    def _build_config(self):
        from google.genai import types
        ambient = self.refresh_ambient_context()
        instruction = (
            f"{SYSTEM_INSTRUCTION}\n\n{ambient}" if ambient else SYSTEM_INSTRUCTION
        )
        return types.LiveConnectConfig(
            response_modalities=["TEXT"],
            system_instruction=instruction,
            tools=self._build_tools(),
        )

    def interrupt(self) -> None:
        """Immediately halt Piper TTS playback on user barge-in."""
        stop_speaking()
        session_update("assistant_state", "listening")

    def stop(self) -> None:
        """Stop the live voice loop, cancel active audio playback, and halt sub-agents."""
        self._stop_event.set()
        stop_speaking()
        self.orchestrator.cancel_task("all")
        session_update("assistant_state", "sleeping")

    async def _handle_tool_call(self, session, tool_call) -> None:
        from google.genai import types

        if not self._tool_map:
            self._build_tools()

        function_responses = []
        for fc in getattr(tool_call, "function_calls", []) or []:
            name = getattr(fc, "name", "")
            args = getattr(fc, "args", None) or {}
            call_id = getattr(fc, "id", None)
            fn = self._tool_map.get(name)
            if not fn:
                result = f"Unknown tool: {name}"
            else:
                try:
                    result = await asyncio.to_thread(fn, **args)
                except Exception as e:
                    logger.error("Live tool '%s' failed: %s", name, e)
                    result = f"Error: {e}"
            logger.info("Live tool %s -> %s", name, result)
            function_responses.append(
                types.FunctionResponse(id=call_id, name=name, response={"result": str(result)})
            )

        if function_responses:
            await session.send_tool_response(function_responses=function_responses)

    async def _send_audio_loop(self, session) -> None:
        while not self._stop_event.is_set():
            try:
                pcm_bytes = self._audio_queue.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.02)
                continue
            await session.send(input={"data": pcm_bytes, "mime_type": "audio/pcm"})

    async def _receive_loop(self, session) -> None:
        text_buffer: list[str] = []
        async for response in session.receive():
            if self._stop_event.is_set():
                break

            tool_call = getattr(response, "tool_call", None)
            if tool_call is not None:
                await self._handle_tool_call(session, tool_call)
                continue

            server_content = getattr(response, "server_content", None)
            if server_content is not None:
                if getattr(server_content, "interrupted", False):
                    stop_speaking()
                    text_buffer.clear()
                    session_update("assistant_state", "listening")
                    continue

                input_tx = getattr(server_content, "input_transcription", None)
                if input_tx and getattr(input_tx, "text", None):
                    session_update("last_command", str(input_tx.text).strip())
                    session_update("assistant_state", "listening")

                model_turn = getattr(server_content, "model_turn", None)
                if model_turn is not None:
                    for part in getattr(model_turn, "parts", []) or []:
                        chunk_text = getattr(part, "text", None)
                        if chunk_text:
                            text_buffer.append(chunk_text)

                if getattr(server_content, "turn_complete", False):
                    full_reply = "".join(text_buffer).strip()
                    text_buffer.clear()
                    if full_reply:
                        logger.info("DNA (Live): %s", full_reply)
                        session_update("last_result", full_reply)
                        session_update("assistant_state", "speaking")
                        speak_async(full_reply)

    async def run(self) -> None:
        """Start capturing microphone audio and streaming with Gemini Live."""
        import sounddevice as sd

        client = self._get_client()
        config = self._build_config()
        self._stop_event.clear()
        session_update("assistant_state", "listening")

        def _mic_callback(indata, frames, time_info, status):
            if status:
                logger.debug("Mic status: %s", status)
            try:
                self._audio_queue.put_nowait(bytes(indata))
            except queue.Full:
                pass

        logger.info("Starting Gemini Live session (model=%s, TTS=local Piper)", self.model)
        async with client.aio.live.connect(model=self.model, config=config) as session:
            with sd.RawInputStream(
                samplerate=MIC_SAMPLE_RATE,
                blocksize=MIC_BLOCK_SIZE,
                dtype="int16",
                channels=1,
                callback=_mic_callback,
            ):
                await asyncio.gather(
                    self._send_audio_loop(session),
                    self._receive_loop(session),
                )
