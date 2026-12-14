from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from .cache import compute_text_sha256

logger = logging.getLogger("thought_translator.watcher")

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
METADATA_RE = re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL)


def open_readonly_shared(path: Path):
    """
    Open a file strictly read-only.
    On Windows, explicitly allow FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    so Antigravity can continue appending to transcript.jsonl without sharing violations.
    """
    if os.name == "nt":
        import msvcrt

        GENERIC_READ = 0x80000000
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        FILE_SHARE_DELETE = 0x00000004
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x00000080
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        CreateFileW = ctypes.windll.kernel32.CreateFileW
        CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        CreateFileW.restype = ctypes.c_void_p

        handle = CreateFileW(
            str(path),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle != INVALID_HANDLE_VALUE and handle is not None:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
            return os.fdopen(fd, "rb")
    return open(path, "rb")


def extract_user_prompt_text(raw_content: Any) -> str:
    """Extract clean user prompt text from USER_INPUT content."""
    if not isinstance(raw_content, str):
        return ""
    match = USER_REQUEST_RE.search(raw_content)
    text = match.group(1) if match else METADATA_RE.sub("", raw_content)
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if not lines:
        return ""

    # Friendly condensation if user only sent attached file links
    if lines[0].startswith("Attached files available in the workspace:") and len(lines) > 1:
        extra = [ln for ln in lines[1:] if not ln.startswith("- file://")]
        if not extra:
            first_file = lines[1].split("/")[-1]
            try:
                from urllib.parse import unquote

                first_file = unquote(first_file)
            except Exception:
                pass
            suffix = f" 等 {len(lines) - 1} 个文件" if len(lines) > 2 else ""
            return f"附件：{first_file}{suffix}"
        lines = extra

    joined = " ".join(lines)
    return re.sub(r"\s+", " ", joined).strip()


def summarize_tool_call(tool_call: dict[str, Any]) -> dict[str, Any]:
    name = str(tool_call.get("name") or "unknown_tool")
    args = tool_call.get("args")
    if not isinstance(args, dict):
        args = {}

    arg_preview = ""
    preferred_keys = (
        "AbsolutePath",
        "TargetFile",
        "path",
        "file",
        "CommandLine",
        "query",
        "queries",
        "Query",
        "skill_name",
        "url",
        "urls",
        "Pattern",
        "SearchPath",
        "Role",
    )
    for key in preferred_keys:
        if key in args and args[key]:
            val = args[key]
            if isinstance(val, list) and val:
                val = val[0]
            if isinstance(val, str):
                if key in ("AbsolutePath", "TargetFile", "path", "file") and ("/" in val or "\\" in val):
                    val = val.replace("\\", "/").rstrip("/").split("/")[-1] or val
                arg_preview = val.strip()
                break

    if not arg_preview:
        for val in args.values():
            if isinstance(val, str) and val.strip():
                arg_preview = val.strip()
                break
            if isinstance(val, list) and val and isinstance(val[0], str):
                arg_preview = val[0].strip()
                break

    if len(arg_preview) > 42:
        arg_preview = arg_preview[:39] + "..."

    label = f"{name}({arg_preview})" if arg_preview else f"{name}()"
    return {
        "name": name,
        "args": args,
        "label": label,
    }


@dataclass
class UserTurn:
    turn_id: str
    step_index: int
    prompt_summary: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "step_index": self.step_index,
            "prompt_summary": self.prompt_summary,
            "created_at": self.created_at,
        }


@dataclass
class ThoughtStep:
    conversation_id: str
    step_index: int
    turn_id: str
    created_at: str
    model: str
    record_status: str
    thinking: str
    thinking_hash: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    translation_status: str = "pending"  # pending | translating | done | skipped | failed
    translated_text: str = ""
    translation_model: str = ""
    translation_error: str = ""
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "step_index": self.step_index,
            "turn_id": self.turn_id,
            "created_at": self.created_at,
            "model": self.model,
            "record_status": self.record_status,
            "thinking": self.thinking,
            "thinking_hash": self.thinking_hash,
            "tool_calls": self.tool_calls,
            "translation_status": self.translation_status,
            "translated_text": self.translated_text,
            "translation_model": self.translation_model,
            "translation_error": self.translation_error,
            "cached": self.cached,
        }


@dataclass
class ConversationState:
    conversation_id: str
    transcript_path: Path
    mtime: float = 0.0
    byte_offset: int = 0
    partial_buffer: bytes = b""
    title: str = ""
    turns: list[UserTurn] = field(default_factory=list)
    steps: dict[int, ThoughtStep] = field(default_factory=dict)
    step_order: list[int] = field(default_factory=list)

    def to_summary_dict(self) -> dict[str, Any]:
        display_title = self.title or self.conversation_id
        if len(display_title) > 72:
            display_title = display_title[:69] + "..."
        return {
            "conversation_id": self.conversation_id,
            "title": display_title,
            "mtime": self.mtime,
            "step_count": len(self.step_order),
            "turn_count": len(self.turns),
        }


class TranscriptWatcher:
    """
    Strictly read-only incremental watcher for Antigravity transcript.jsonl files.
    Uses watchfiles (if installed) combined with a 500ms polling fallback.
    """

    def __init__(
        self,
        brain_dir_provider: Callable[[], Path],
        on_event: Callable[[str, dict[str, Any]], Awaitable[None]],
        poll_interval: float = 0.5,
    ) -> None:
        self._brain_dir_provider = brain_dir_provider
        self._on_event = on_event
        self._poll_interval = poll_interval
        self.conversations: dict[str, ConversationState] = {}
        self.follow_mode: str = "auto"  # "auto" | "manual"
        self.active_conversation_id: str | None = None
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._last_brain_dir: Path | None = None

    def discover_transcripts(self, brain_dir: Path) -> list[tuple[str, Path, float]]:
        """Discover all .system_generated/logs/transcript.jsonl files under brain_dir."""
        if not brain_dir.exists() or not brain_dir.is_dir():
            return []

        found: list[tuple[str, Path, float]] = []
        for root, dirs, files in os.walk(brain_dir, followlinks=False):
            # Prune irrelevant hidden directories except .system_generated
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".") or d == ".system_generated"
            ]
            if "transcript.jsonl" not in files:
                continue
            root_path = Path(root)
            if root_path.name == "logs" and root_path.parent.name == ".system_generated":
                conv_dir = root_path.parent.parent
                try:
                    rel = conv_dir.relative_to(brain_dir).as_posix()
                except ValueError:
                    rel = conv_dir.name
                conv_id = rel or conv_dir.name
                transcript_file = root_path / "transcript.jsonl"
                try:
                    mtime = transcript_file.stat().st_mtime
                except OSError:
                    continue
                found.append((conv_id, transcript_file, mtime))

        found.sort(key=lambda item: (item[2], item[0]), reverse=True)
        return found

    def _lookup_full_record(self, transcript_path: Path, step_index: int) -> dict[str, Any] | None:
        """Read-only lookup in transcript_full.jsonl when transcript.jsonl has truncated_fields."""
        full_path = transcript_path.with_name("transcript_full.jsonl")
        if not full_path.is_file():
            return None
        try:
            with open_readonly_shared(full_path) as fh:
                for raw_line in fh:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict) and obj.get("step_index") == step_index:
                        return obj
        except OSError:
            return None
        return None

    def _read_incremental(self, conv: ConversationState) -> list[tuple[str, Any]]:
        """
        Read new complete lines from transcript.jsonl using byte offset + partial-line buffer.
        Returns list of (event_kind, payload) updates produced.
        """
        events: list[tuple[str, Any]] = []
        path = conv.transcript_path
        try:
            stat = path.stat()
        except OSError:
            return events

        conv.mtime = stat.st_mtime
        if stat.st_size < conv.byte_offset:
            # File was truncated or rotated: reset state cleanly
            conv.byte_offset = 0
            conv.partial_buffer = b""
            conv.turns.clear()
            conv.steps.clear()
            conv.step_order.clear()
            conv.title = ""

        if stat.st_size == conv.byte_offset:
            return events

        try:
            with open_readonly_shared(path) as fh:
                fh.seek(conv.byte_offset)
                chunk = fh.read()
        except OSError as exc:
            logger.warning("Failed reading %s: %s", path, exc)
            return events

        if not chunk:
            return events

        conv.byte_offset += len(chunk)
        data = conv.partial_buffer + chunk

        ends_with_newline = data.endswith(b"\n")
        raw_lines = data.split(b"\n")
        if ends_with_newline:
            conv.partial_buffer = b""
            complete_lines = raw_lines[:-1] if raw_lines and raw_lines[-1] == b"" else raw_lines
        else:
            conv.partial_buffer = raw_lines[-1]
            complete_lines = raw_lines[:-1]

        for raw_line in complete_lines:
            line_str = raw_line.decode("utf-8", errors="replace").strip()
            if not line_str:
                continue
            try:
                record = json.loads(line_str)
            except json.JSONDecodeError as exc:
                logger.warning("Skipping malformed JSONL line in %s: %s", path, exc)
                continue

            if not isinstance(record, dict):
                continue

            events.extend(self._process_record(conv, record))

        return events

    def _process_record(self, conv: ConversationState, record: dict[str, Any]) -> list[tuple[str, Any]]:
        events: list[tuple[str, Any]] = []
        rec_type = record.get("type")
        source = record.get("source")
        step_index = record.get("step_index")
        if not isinstance(step_index, int):
            step_index = len(conv.step_order) + len(conv.turns)

        created_at = str(record.get("created_at") or "")

        if rec_type == "USER_INPUT" and source == "USER_EXPLICIT":
            prompt_text = extract_user_prompt_text(record.get("content", ""))
            if not prompt_text and "content" in (record.get("truncated_fields") or []):
                full_rec = self._lookup_full_record(conv.transcript_path, step_index)
                if full_rec:
                    prompt_text = extract_user_prompt_text(full_rec.get("content", ""))
            if not prompt_text:
                prompt_text = "（无文本提问）"

            if not conv.title:
                conv.title = prompt_text

            turn_id = f"turn-{len(conv.turns) + 1}-{step_index}"
            turn = UserTurn(
                turn_id=turn_id,
                step_index=step_index,
                prompt_summary=prompt_text,
                created_at=created_at,
            )
            conv.turns.append(turn)
            events.append(("turn_added", turn))
            return events

        if rec_type == "PLANNER_RESPONSE" and source == "MODEL":
            thinking = record.get("thinking")
            truncated = record.get("truncated_fields") or []
            if "thinking" in truncated:
                full_rec = self._lookup_full_record(conv.transcript_path, step_index)
                if full_rec and isinstance(full_rec.get("thinking"), str):
                    thinking = full_rec["thinking"]

            if not isinstance(thinking, str) or not thinking.strip():
                return events

            thinking_hash = compute_text_sha256(thinking)
            record_status = str(record.get("status") or "DONE")
            model = str(record.get("model") or "")
            raw_tools = record.get("tool_calls")
            tool_calls = (
                [summarize_tool_call(tc) for tc in raw_tools if isinstance(tc, dict)]
                if isinstance(raw_tools, list)
                else []
            )

            if not conv.turns:
                default_turn = UserTurn(
                    turn_id="turn-0",
                    step_index=0,
                    prompt_summary=conv.title or "初始对话轮次",
                    created_at=created_at,
                )
                conv.turns.append(default_turn)
                events.append(("turn_added", default_turn))

            turn_id = conv.turns[-1].turn_id
            existing = conv.steps.get(step_index)
            if existing is None:
                step = ThoughtStep(
                    conversation_id=conv.conversation_id,
                    step_index=step_index,
                    turn_id=turn_id,
                    created_at=created_at,
                    model=model,
                    record_status=record_status,
                    thinking=thinking,
                    thinking_hash=thinking_hash,
                    tool_calls=tool_calls,
                )
                conv.steps[step_index] = step
                conv.step_order.append(step_index)
                conv.step_order.sort()
                events.append(("thought_added", step))
            else:
                text_changed = existing.thinking_hash != thinking_hash
                meta_changed = (
                    existing.record_status != record_status
                    or existing.tool_calls != tool_calls
                    or existing.model != model
                )
                if text_changed:
                    existing.thinking = thinking
                    existing.thinking_hash = thinking_hash
                    existing.record_status = record_status
                    existing.tool_calls = tool_calls
                    existing.model = model
                    if created_at:
                        existing.created_at = created_at
                    existing.translation_status = "pending"
                    existing.translated_text = ""
                    existing.translation_error = ""
                    existing.cached = False
                    events.append(("thought_updated", existing))
                elif meta_changed:
                    existing.record_status = record_status
                    existing.tool_calls = tool_calls
                    existing.model = model
                    if created_at:
                        existing.created_at = created_at
                    events.append(("thought_meta_updated", existing))

        return events

    async def scan_once(self) -> None:
        brain_dir = self._brain_dir_provider()
        async with self._lock:
            if self._last_brain_dir != brain_dir:
                self.conversations.clear()
                self.active_conversation_id = None
                self._last_brain_dir = brain_dir

            discovered = self.discover_transcripts(brain_dir)
            discovered_ids = {cid for cid, _, _ in discovered}

            # Remove deleted conversations
            for cid in list(self.conversations.keys()):
                if cid not in discovered_ids:
                    del self.conversations[cid]
                    if self.active_conversation_id == cid:
                        self.active_conversation_id = None

            list_changed = False
            pending_events: list[tuple[str, str, Any]] = []

            for conv_id, path, mtime in discovered:
                conv = self.conversations.get(conv_id)
                if conv is None:
                    conv = ConversationState(
                        conversation_id=conv_id,
                        transcript_path=path,
                        mtime=mtime,
                    )
                    self.conversations[conv_id] = conv
                    list_changed = True

                prev_mtime = conv.mtime
                events = self._read_incremental(conv)
                if events or mtime != prev_mtime:
                    list_changed = True
                for kind, payload in events:
                    pending_events.append((conv_id, kind, payload))

            latest_id = discovered[0][0] if discovered else None
            active_changed = False
            if self.follow_mode == "auto":
                if self.active_conversation_id != latest_id:
                    self.active_conversation_id = latest_id
                    active_changed = True
            elif self.active_conversation_id not in self.conversations:
                self.active_conversation_id = latest_id
                active_changed = True

        # Emit events outside lock
        if active_changed:
            await self._on_event(
                "active_conversation_changed",
                {"conversation_id": self.active_conversation_id, "follow_mode": self.follow_mode},
            )

        for conv_id, kind, payload in pending_events:
            if kind == "turn_added":
                await self._on_event("turn_added", {"conversation_id": conv_id, "turn": payload})
            elif kind in ("thought_added", "thought_updated", "thought_meta_updated"):
                await self._on_event(kind, {"conversation_id": conv_id, "step": payload})

        if list_changed:
            await self._on_event("conversations_updated", {"conversations": self.get_conversations_summary()})

    def get_conversations_summary(self) -> list[dict[str, Any]]:
        convs = sorted(
            self.conversations.values(),
            key=lambda c: (c.mtime, c.conversation_id),
            reverse=True,
        )
        return [c.to_summary_dict() for c in convs]

    def get_conversation_snapshot(self, conversation_id: str | None = None) -> dict[str, Any]:
        cid = conversation_id or self.active_conversation_id
        if not cid or cid not in self.conversations:
            return {
                "conversation_id": None,
                "title": "",
                "turns": [],
                "steps": [],
            }
        conv = self.conversations[cid]
        return {
            "conversation_id": conv.conversation_id,
            "title": conv.title or conv.conversation_id,
            "turns": [t.to_dict() for t in conv.turns],
            "steps": [conv.steps[idx].to_dict() for idx in conv.step_order],
        }

    async def set_selection(self, mode: str, conversation_id: str | None = None) -> dict[str, Any]:
        async with self._lock:
            if mode == "auto":
                self.follow_mode = "auto"
                summaries = self.get_conversations_summary()
                self.active_conversation_id = summaries[0]["conversation_id"] if summaries else None
            else:
                self.follow_mode = "manual"
                if conversation_id and conversation_id in self.conversations:
                    self.active_conversation_id = conversation_id

        await self._on_event(
            "active_conversation_changed",
            {"conversation_id": self.active_conversation_id, "follow_mode": self.follow_mode},
        )
        return {
            "follow_mode": self.follow_mode,
            "active_conversation_id": self.active_conversation_id,
        }

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        await self.scan_once()
        self._task = asyncio.create_task(self._watch_loop())

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _watch_loop(self) -> None:
        """Combine watchfiles (when available and directory exists) with 500ms polling fallback."""
        try:
            from watchfiles import awatch  # type: ignore
        except ImportError:
            awatch = None

        async def poll_worker() -> None:
            while self._running:
                await asyncio.sleep(self._poll_interval)
                try:
                    await self.scan_once()
                except Exception as exc:
                    logger.exception("Watcher poll error: %s", exc)

        poll_task = asyncio.create_task(poll_worker())
        watch_task: asyncio.Task[None] | None = None

        if awatch is not None:
            async def watchfiles_worker() -> None:
                while self._running:
                    brain_dir = self._brain_dir_provider()
                    if not brain_dir.exists():
                        await asyncio.sleep(1.0)
                        continue
                    try:
                        async for _changes in awatch(brain_dir, recursive=True, step=200):
                            if not self._running:
                                break
                            await self.scan_once()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("watchfiles loop fallback (%s)", exc)
                        await asyncio.sleep(1.0)

            watch_task = asyncio.create_task(watchfiles_worker())

        try:
            await poll_task
        finally:
            if watch_task is not None:
                watch_task.cancel()
                try:
                    await watch_task
                except asyncio.CancelledError:
                    pass


def read_transcript_thoughts(transcript_path: Path, conversation_id: str = "") -> list[ThoughtStep]:
    """Read and parse all ThoughtStep items from a single transcript.jsonl file (strictly read-only)."""

    async def _noop_event(_name: str, _payload: dict[str, Any]) -> None:
        return None

    watcher = TranscriptWatcher(lambda: transcript_path.parent, _noop_event)
    resolved_conv_id = conversation_id or transcript_path.parent.parent.parent.name or "default"
    conv = ConversationState(
        conversation_id=resolved_conv_id,
        transcript_path=transcript_path,
    )
    watcher._read_incremental(conv)
    return [conv.steps[idx] for idx in conv.step_order]

