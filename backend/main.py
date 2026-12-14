from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .cache import TranslationCache
from .config import (
    DEFAULT_CACHE_DIR,
    LOCAL_CONFIG_FILE,
    PROJECT_ROOT,
    AppConfig,
    load_config,
    normalize_hook_inject_mode,
    save_local_config,
)
from .translator import TranslationService
from .watcher import ThoughtStep, TranscriptWatcher

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("thought_translator.main")

FRONTEND_DIR = PROJECT_ROOT / "frontend"


class SelectConversationRequest(BaseModel):
    mode: str = "manual"  # "auto" | "manual"
    conversation_id: str | None = None


class RetryRequest(BaseModel):
    conversation_id: str | None = None
    step_index: int | None = None
    retry_all: bool = False
    force: bool = False


class SettingsUpdateRequest(BaseModel):
    translate_api_base: str | None = None
    translate_api_key: str | None = None
    translate_model: str | None = None
    concurrency: int | None = None
    translate_timeout: float | None = None
    target_lang: str | None = None
    chinese_skip_ratio: float | None = None
    brain_dir: str | None = None
    hook_inject_mode: str | None = None


class EventHub:
    """In-memory fan-out broadcaster for Server-Sent Events."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()

    def subscribe(self) -> asyncio.Queue[str]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        self._subscribers.discard(queue)

    async def publish(self, event_name: str, data: dict[str, Any]) -> None:
        if not self._subscribers:
            return
        payload = f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        dead: list[asyncio.Queue[str]] = []
        for queue in list(self._subscribers):
            try:
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                queue.put_nowait(payload)
            except Exception:
                dead.append(queue)
        for q in dead:
            self._subscribers.discard(q)


class AppRuntime:
    def __init__(
        self,
        config: AppConfig | None = None,
        cache_db_path: Path | None = None,
        local_config_path: Path | None = None,
        poll_interval: float = 0.5,
    ) -> None:
        self.local_config_path = local_config_path or LOCAL_CONFIG_FILE
        self.config = config or load_config(config_file=self.local_config_path)
        db_path = cache_db_path or (DEFAULT_CACHE_DIR / "translations.db")
        self.cache = TranslationCache(db_path)
        self.hub = EventHub()
        self.translator = TranslationService(
            config_provider=lambda: self.config,
            cache=self.cache,
            on_step_updated=self._on_step_translated,
        )
        self.watcher = TranscriptWatcher(
            brain_dir_provider=lambda: self.config.resolved_brain_dir(),
            on_event=self._on_watcher_event,
            poll_interval=poll_interval,
        )

    async def _on_step_translated(self, step: ThoughtStep) -> None:
        await self.hub.publish(
            "thought_updated",
            {
                "conversation_id": step.conversation_id,
                "step": step.to_dict(),
                "cache_count": self.cache.count(),
            },
        )

    async def _on_watcher_event(self, event_name: str, payload: dict[str, Any]) -> None:
        if event_name == "active_conversation_changed":
            await self.hub.publish("active_conversation_changed", payload)
            await self.ensure_active_conversation_translated()
            return

        if event_name == "conversations_updated":
            await self.hub.publish("conversations_updated", payload)
            return

        if event_name == "turn_added":
            turn = payload["turn"]
            await self.hub.publish(
                "turn_added",
                {
                    "conversation_id": payload["conversation_id"],
                    "turn": turn.to_dict(),
                },
            )
            return

        if event_name in ("thought_added", "thought_updated", "thought_meta_updated"):
            step: ThoughtStep = payload["step"]
            sse_name = "thought_added" if event_name == "thought_added" else "thought_updated"
            await self.hub.publish(
                sse_name,
                {
                    "conversation_id": step.conversation_id,
                    "step": step.to_dict(),
                    "cache_count": self.cache.count(),
                },
            )
            if event_name in ("thought_added", "thought_updated"):
                if step.conversation_id == self.watcher.active_conversation_id:
                    await self.translator.process_step(step)

    async def ensure_active_conversation_translated(self, retry_failed: bool = False) -> None:
        cid = self.watcher.active_conversation_id
        if not cid or cid not in self.watcher.conversations:
            return
        conv = self.watcher.conversations[cid]
        for idx in conv.step_order:
            step = conv.steps[idx]
            if step.translation_status == "pending" or (retry_failed and step.translation_status == "failed"):
                await self.translator.process_step(step)

    def get_full_state(self) -> dict[str, Any]:
        return {
            "follow_mode": self.watcher.follow_mode,
            "active_conversation_id": self.watcher.active_conversation_id,
            "conversations": self.watcher.get_conversations_summary(),
            "snapshot": self.watcher.get_conversation_snapshot(),
            "config": self.config.to_public_dict(),
            "cache_count": self.cache.count(),
        }

    async def start(self) -> None:
        await self.watcher.start()
        await self.ensure_active_conversation_translated()

    async def stop(self) -> None:
        await self.watcher.stop()
        await self.translator.close()
        self.cache.close()


def create_app(
    config: AppConfig | None = None,
    cache_db_path: Path | None = None,
    local_config_path: Path | None = None,
    poll_interval: float = 0.5,
) -> FastAPI:
    runtime = AppRuntime(
        config=config,
        cache_db_path=cache_db_path,
        local_config_path=local_config_path,
        poll_interval=poll_interval,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.runtime = runtime
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(title="Antigravity Thought Translator", lifespan=lifespan)
    app.state.runtime = runtime

    if FRONTEND_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

    @app.get("/")
    async def index():
        index_file = FRONTEND_DIR / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=404, detail="frontend/index.html not found")
        return FileResponse(index_file)

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "active_conversation_id": runtime.watcher.active_conversation_id,
            "conversation_count": len(runtime.watcher.conversations),
            "cache_count": runtime.cache.count(),
        }

    @app.get("/api/state")
    async def get_state():
        return runtime.get_full_state()

    @app.get("/api/conversations")
    async def list_conversations():
        return {
            "follow_mode": runtime.watcher.follow_mode,
            "active_conversation_id": runtime.watcher.active_conversation_id,
            "conversations": runtime.watcher.get_conversations_summary(),
        }

    @app.post("/api/conversations/select")
    async def select_conversation(req: SelectConversationRequest):
        if req.mode not in ("auto", "manual"):
            raise HTTPException(status_code=400, detail="mode must be 'auto' or 'manual'")
        if req.mode == "manual" and req.conversation_id and req.conversation_id not in runtime.watcher.conversations:
            raise HTTPException(status_code=404, detail="Conversation not found")

        result = await runtime.watcher.set_selection(req.mode, req.conversation_id)
        await runtime.ensure_active_conversation_translated()
        return {
            **result,
            "conversations": runtime.watcher.get_conversations_summary(),
            "snapshot": runtime.watcher.get_conversation_snapshot(),
            "config": runtime.config.to_public_dict(),
            "cache_count": runtime.cache.count(),
        }

    @app.post("/api/retry")
    async def retry_translation(req: RetryRequest):
        cid = req.conversation_id or runtime.watcher.active_conversation_id
        if not cid or cid not in runtime.watcher.conversations:
            raise HTTPException(status_code=404, detail="Conversation not found")
        conv = runtime.watcher.conversations[cid]

        if req.retry_all:
            retried = 0
            for idx in conv.step_order:
                step = conv.steps[idx]
                if step.translation_status in ("failed", "pending") or req.force:
                    await runtime.translator.process_step(step, force=req.force)
                    retried += 1
            return {"retried": retried}

        if req.step_index is None or req.step_index not in conv.steps:
            raise HTTPException(status_code=404, detail="Thought step not found")

        step = conv.steps[req.step_index]
        await runtime.translator.process_step(step, force=req.force)
        return {"step": step.to_dict()}

    @app.get("/api/settings")
    async def get_settings():
        return runtime.config.to_public_dict()

    @app.post("/api/settings")
    async def update_settings(req: SettingsUpdateRequest):
        cfg = runtime.config
        prev_brain_dir = cfg.resolved_brain_dir()
        prev_target_lang = cfg.target_lang
        prev_skip_ratio = cfg.chinese_skip_ratio

        if req.translate_api_base is not None and req.translate_api_base.strip():
            cfg.translate_api_base = req.translate_api_base.strip()
        if req.translate_api_key is not None:
            new_key = req.translate_api_key.strip()
            # Keep existing key if frontend sent masked placeholder or empty string intentionally left blank
            if new_key and "..." not in new_key and set(new_key) != {"*"}:
                cfg.translate_api_key = new_key
            elif new_key == "__CLEAR__":
                cfg.translate_api_key = ""
        if req.translate_model is not None and req.translate_model.strip():
            cfg.translate_model = req.translate_model.strip()
        if req.concurrency is not None:
            cfg.concurrency = max(1, min(20, int(req.concurrency)))
        if req.translate_timeout is not None:
            cfg.translate_timeout = max(1.0, min(120.0, float(req.translate_timeout)))
        if req.target_lang is not None and req.target_lang.strip():
            cfg.target_lang = req.target_lang.strip()
        if req.chinese_skip_ratio is not None:
            cfg.chinese_skip_ratio = max(0.0, min(1.0, float(req.chinese_skip_ratio)))
        if req.brain_dir is not None:
            cfg.brain_dir = req.brain_dir.strip()
        if req.hook_inject_mode is not None:
            cfg.hook_inject_mode = normalize_hook_inject_mode(
                req.hook_inject_mode, cfg.hook_inject_mode
            )

        save_local_config(cfg, config_file=runtime.local_config_path)

        if cfg.resolved_brain_dir() != prev_brain_dir:
            await runtime.watcher.scan_once()

        if cfg.target_lang != prev_target_lang or cfg.chinese_skip_ratio != prev_skip_ratio:
            cid = runtime.watcher.active_conversation_id
            if cid and cid in runtime.watcher.conversations:
                for idx in runtime.watcher.conversations[cid].step_order:
                    runtime.watcher.conversations[cid].steps[idx].translation_status = "pending"

        await runtime.ensure_active_conversation_translated(retry_failed=True)
        public_cfg = cfg.to_public_dict()
        await runtime.hub.publish("settings_updated", {"config": public_cfg})
        return JSONResponse(content=public_cfg)

    @app.post("/api/cache/clear")
    async def clear_cache():
        runtime.cache.clear()
        return {"cleared": True, "cache_count": runtime.cache.count()}

    @app.get("/api/events")
    async def sse_events(request: Request):
        queue = runtime.hub.subscribe()

        async def event_stream():
            try:
                init_payload = json.dumps(runtime.get_full_state(), ensure_ascii=False)
                yield f"event: init\ndata: {init_payload}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        chunk = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield chunk
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                runtime.hub.unsubscribe(queue)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app


app = create_app()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Antigravity Thought Translator Server")
    parser.add_argument("--host", default=None, help="Bind host (default from config/.env or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default from config/.env or 8765)")
    parser.add_argument("--open", action="store_true", help="Open browser after starting")
    args = parser.parse_args(argv)

    cfg = load_config()
    host = args.host or cfg.host
    port = args.port or cfg.port

    if args.open:
        url = f"http://{host}:{port}"
        import threading

        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main(sys.argv[1:])
