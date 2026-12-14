from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from backend.cache import TranslationCache
from backend.config import AppConfig, load_config, save_local_config
from backend.main import AppRuntime
from backend.translator import compute_chinese_ratio
from backend.watcher import TranscriptWatcher, extract_user_prompt_text


class MockOpenAIState:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_next = False


def start_mock_openai_server(state: MockOpenAIState):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw)
            state.calls.append(body)

            if state.fail_next:
                state.fail_next = False
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error": "mock upstream error"}')
                return

            user_text = body["messages"][-1]["content"]
            translated = f"【译】{user_text.strip()}"
            resp = {
                "id": "chatcmpl-mock",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": translated}}],
            }
            payload = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


class TestThoughtTranslator(unittest.TestCase):
    def test_cache_persistence_and_trimming(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "cache.db"
            cache = TranslationCache(db_path)
            cache.set("  Hello `read_file` world  \n", "zh-CN", "你好 `read_file` 世界", "test-model")
            self.assertEqual(cache.count(), 1)
            cache.close()

            cache2 = TranslationCache(db_path)
            hit = cache2.get("Hello `read_file` world", "zh-CN")
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.translated_text, "你好 `read_file` 世界")
            self.assertEqual(hit.model, "test-model")
            self.assertIsNone(cache2.get("Hello `read_file` world", "ja"))
            cache2.close()

    def test_chinese_ratio_and_prompt_extraction(self):
        self.assertGreater(compute_chinese_ratio("我们需要先检查 `watcher.py` 里的逻辑。"), 0.40)
        self.assertLess(compute_chinese_ratio("We should inspect `watcher.py` and `search_web` first."), 0.05)

        raw = (
            "<USER_REQUEST>\nFix the incremental parser in watcher.py\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>time=now</ADDITIONAL_METADATA>"
        )
        self.assertEqual(extract_user_prompt_text(raw), "Fix the incremental parser in watcher.py")

    def test_watcher_incremental_partial_line_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            conv_dir = brain / "conv-alpha" / ".system_generated" / "logs"
            conv_dir.mkdir(parents=True)
            transcript = conv_dir / "transcript.jsonl"
            full_transcript = conv_dir / "transcript_full.jsonl"

            user_rec = {
                "step_index": 1,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-14T05:20:00Z",
                "content": "<USER_REQUEST>Analyze transcript watcher</USER_REQUEST>",
            }
            step_streaming = {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "RUNNING",
                "created_at": "2026-12-14T05:20:05Z",
                "model": "gemini-4-hydrogen-high",
                "thinking": "Checking `transcript.jsonl` layout first.",
                "tool_calls": [],
            }
            _write_jsonl(transcript, [user_rec, step_streaming])

            partial_rec = {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-14T05:20:10Z",
                "model": "gemini-4-hydrogen-high",
                "thinking": "Truncated field will load from full transcript.",
                "truncated_fields": ["thinking"],
                "tool_calls": [{"name": "read_file", "args": {"AbsolutePath": "/tmp/watcher.py"}}],
            }
            _write_jsonl(
                full_transcript,
                [{**partial_rec, "thinking": "Full thinking loaded from `transcript_full.jsonl`."}],
            )

            raw_partial = json.dumps(partial_rec, ensure_ascii=False)
            split_at = len(raw_partial) // 2
            with open(transcript, "ab") as fh:
                fh.write(b"{broken-json\n")
                fh.write(raw_partial[:split_at].encode("utf-8"))

            events: list[tuple[str, Any]] = []

            async def on_event(name: str, payload: dict[str, Any]):
                events.append((name, payload))

            watcher = TranscriptWatcher(lambda: brain, on_event)

            async def run_checks():
                await watcher.scan_once()
                snap = watcher.get_conversation_snapshot("conv-alpha")
                self.assertEqual(snap["title"], "Analyze transcript watcher")
                self.assertEqual(len(snap["steps"]), 1)
                self.assertEqual(snap["steps"][0]["step_index"], 2)

                step2_done = {
                    **step_streaming,
                    "status": "DONE",
                    "tool_calls": [{"name": "search_web", "args": {"query": "jsonl"}}],
                }
                with open(transcript, "ab") as fh:
                    fh.write((raw_partial[split_at:] + "\n").encode("utf-8"))
                    fh.write((json.dumps(step2_done) + "\n").encode("utf-8"))

                await watcher.scan_once()
                snap2 = watcher.get_conversation_snapshot("conv-alpha")
                self.assertEqual(len(snap2["steps"]), 2)
                s2 = next(s for s in snap2["steps"] if s["step_index"] == 2)
                s3 = next(s for s in snap2["steps"] if s["step_index"] == 3)
                self.assertEqual(s2["record_status"], "DONE")
                self.assertEqual(s2["tool_calls"][0]["label"], "search_web(jsonl)")
                self.assertEqual(s3["thinking"], "Full thinking loaded from `transcript_full.jsonl`.")

            asyncio.run(run_checks())

    def test_end_to_end_translation_cache_and_retry(self):
        mock_state = MockOpenAIState()
        server = start_mock_openai_server(mock_state)
        port = server.server_address[1]

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                brain = tmp_path / "brain"
                conv1 = brain / "conv-old" / ".system_generated" / "logs" / "transcript.jsonl"
                conv2 = brain / "conv-new" / ".system_generated" / "logs" / "transcript.jsonl"

                _write_jsonl(
                    conv1,
                    [
                        {
                            "step_index": 1,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "created_at": "2026-12-14T05:00:00Z",
                            "content": "<USER_REQUEST>Older session</USER_REQUEST>",
                        },
                        {
                            "step_index": 2,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-14T05:00:05Z",
                            "model": "gemini-4-hydrogen-high",
                            "thinking": "Older reasoning text.",
                        },
                    ],
                )
                time.sleep(0.02)
                _write_jsonl(
                    conv2,
                    [
                        {
                            "step_index": 10,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "created_at": "2026-12-14T05:28:00Z",
                            "content": "<USER_REQUEST>Latest session task</USER_REQUEST>",
                        },
                        {
                            "step_index": 11,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-14T05:29:00Z",
                            "model": "gemini-4-hydrogen-high",
                            "thinking": "Inspect `read_file` output and JSONL schema.",
                        },
                        {
                            "step_index": 12,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-14T05:29:05Z",
                            "model": "gemini-4-hydrogen-high",
                            "thinking": "这段思考本身已经是纯中文内容，不需要再次翻译。",
                        },
                    ],
                )

                cache_db = tmp_path / "translations.db"
                local_cfg = tmp_path / "config.json"

                async def run_flow():
                    cfg = AppConfig(
                        translate_api_base=f"http://127.0.0.1:{port}/v1",
                        translate_api_key="sk-test-secret-1234",
                        translate_model="mock-flash",
                        brain_dir=str(brain),
                    )
                    runtime = AppRuntime(
                        config=cfg,
                        cache_db_path=cache_db,
                        local_config_path=local_cfg,
                        poll_interval=0.2,
                    )
                    await runtime.start()
                    for _ in range(30):
                        snap = runtime.watcher.get_conversation_snapshot()
                        if snap["steps"] and snap["steps"][0]["translation_status"] == "done":
                            break
                        await asyncio.sleep(0.05)

                    state1 = runtime.get_full_state()
                    self.assertEqual(state1["active_conversation_id"], "conv-new")
                    self.assertEqual(state1["config"]["translate_api_key_masked"], "sk-t...1234")
                    steps = state1["snapshot"]["steps"]
                    self.assertEqual(steps[0]["translation_status"], "done")
                    self.assertEqual(
                        steps[0]["translated_text"],
                        "【译】Inspect `read_file` output and JSONL schema.",
                    )
                    self.assertEqual(steps[1]["translation_status"], "skipped")
                    self.assertEqual(len(mock_state.calls), 1)
                    await runtime.stop()

                    runtime2 = AppRuntime(
                        config=cfg,
                        cache_db_path=cache_db,
                        local_config_path=local_cfg,
                        poll_interval=0.2,
                    )
                    await runtime2.start()
                    snap2 = runtime2.watcher.get_conversation_snapshot()
                    self.assertEqual(snap2["steps"][0]["translation_status"], "done")
                    self.assertTrue(snap2["steps"][0]["cached"])
                    self.assertEqual(len(mock_state.calls), 1)

                    mock_state.fail_next = True
                    with open(conv2, "ab") as fh:
                        fh.write(
                            (
                                json.dumps(
                                    {
                                        "step_index": 13,
                                        "source": "MODEL",
                                        "type": "PLANNER_RESPONSE",
                                        "status": "DONE",
                                        "created_at": "2026-12-14T05:29:15Z",
                                        "model": "gemini-4-hydrogen-high",
                                        "thinking": "Verify retry flow after transient HTTP 500.",
                                    }
                                )
                                + "\n"
                            ).encode("utf-8")
                        )
                    await runtime2.watcher.scan_once()
                    for _ in range(30):
                        snap_err = runtime2.watcher.get_conversation_snapshot()
                        s13 = next((s for s in snap_err["steps"] if s["step_index"] == 13), None)
                        if s13 and s13["translation_status"] == "failed":
                            break
                        await asyncio.sleep(0.05)

                    snap_err = runtime2.watcher.get_conversation_snapshot()
                    s13 = next(s for s in snap_err["steps"] if s["step_index"] == 13)
                    self.assertEqual(s13["translation_status"], "failed")

                    await runtime2.translator.process_step(
                        runtime2.watcher.conversations["conv-new"].steps[13]
                    )
                    for _ in range(30):
                        if runtime2.watcher.conversations["conv-new"].steps[13].translation_status == "done":
                            break
                        await asyncio.sleep(0.05)
                    self.assertEqual(
                        runtime2.watcher.conversations["conv-new"].steps[13].translation_status,
                        "done",
                    )
                    await runtime2.stop()

                asyncio.run(run_flow())
        finally:
            server.shutdown()
            server.server_close()

    def test_hook_inject_mode_config_persistence_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            env_file = tmp_path / ".env"
            cfg_file = tmp_path / "config.json"

            # Default falls back to 'error_message'
            cfg_default = load_config(config_file=cfg_file, env_file=env_file)
            self.assertEqual(cfg_default.hook_inject_mode, "error_message")

            # .env can select 'metadata'
            env_file.write_text("HOOK_INJECT_MODE=metadata\n", encoding="utf-8")
            import os

            prev = os.environ.pop("HOOK_INJECT_MODE", None)
            try:
                cfg_env = load_config(config_file=cfg_file, env_file=env_file)
                self.assertEqual(cfg_env.hook_inject_mode, "metadata")

                # Local UI config.json overrides .env and persists selection
                cfg_env.hook_inject_mode = "error_message"
                save_local_config(cfg_env, config_file=cfg_file)
                cfg_saved = load_config(config_file=cfg_file, env_file=env_file)
                self.assertEqual(cfg_saved.hook_inject_mode, "error_message")
            finally:
                os.environ.pop("HOOK_INJECT_MODE", None)
                if prev is not None:
                    os.environ["HOOK_INJECT_MODE"] = prev


if __name__ == "__main__":
    unittest.main()
