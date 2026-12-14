from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from backend.cache import TranslationCache
from backend.config import AppConfig
from backend.hook import (
    HOOK_KEY,
    install_hook_config,
    is_hook_installed,
    process_post_invocation,
    uninstall_hook_config,
)


class MockHookOpenAIState:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_next = False


def start_mock_openai_server(state: MockHookOpenAIState):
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
                self.wfile.write(b'{"error": "upstream error"}')
                return

            user_text = body["messages"][-1]["content"]
            translated = f"【译】{user_text.strip()}"
            resp = {
                "id": "chatcmpl-hook-mock",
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


class TestAntigravityHook(unittest.TestCase):
    def test_post_invocation_translates_new_thoughts_and_deduplicates(self):
        state = MockHookOpenAIState()
        server = start_mock_openai_server(state)
        port = server.server_address[1]

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                conv_dir = tmp_path / "brain" / "conv-1"
                transcript = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                full_transcript = conv_dir / ".system_generated" / "logs" / "transcript_full.jsonl"
                artifact_dir = conv_dir

                _write_jsonl(
                    transcript,
                    [
                        {
                            "step_index": 0,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "content": "<USER_REQUEST>Explain hook integration</USER_REQUEST>",
                        },
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "thinking": "Earlier historical step before initialNumSteps.",
                        },
                        {
                            "step_index": 2,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "thinking": "Inspect `hooks.json` schema first.",
                        },
                        {
                            "step_index": 3,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "thinking": "这段内容本身已经是中文，不需要翻译。",
                        },
                    ],
                )

                cfg = AppConfig(
                    translate_api_base=f"http://127.0.0.1:{port}/v1",
                    translate_api_key="sk-hook-test",
                    translate_model="mock-flash",
                )
                cache_db = tmp_path / "translations.db"
                payload = {
                    "conversationId": "conv-1",
                    "transcriptPath": str(transcript),
                    "artifactDirectoryPath": str(artifact_dir),
                    "hookEventName": "PostInvocation",
                    "initialNumSteps": 2,
                }

                # First invocation translates step 2 (skips step 1 < initialNumSteps and step 3 Chinese)
                res1 = asyncio.run(
                    process_post_invocation(
                        payload,
                        config=cfg,
                        cache_db_path=cache_db,
                        state_cache_dir=tmp_path,
                    )
                )
                self.assertEqual(len(state.calls), 1)
                self.assertIn("injectSteps", res1)
                injected = res1["injectSteps"][0]["errorMessage"]
                self.assertIn("【译】Inspect `hooks.json` schema first.", injected["userMessage"])

                # Verify translation was persisted in shared SQLite cache
                cache = TranslationCache(cache_db)
                cached = cache.get("Inspect `hooks.json` schema first.", "zh-CN")
                self.assertIsNotNone(cached)
                cache.close()

                # Second invocation on identical transcript is deduplicated and returns {}
                res2 = asyncio.run(
                    process_post_invocation(
                        payload,
                        config=cfg,
                        cache_db_path=cache_db,
                        state_cache_dir=tmp_path,
                    )
                )
                self.assertEqual(res2, {})
                self.assertEqual(len(state.calls), 1)

                # Append a truncated step 4 whose full text is in transcript_full.jsonl
                # and verify the 'metadata' mode toggle emits systemMessage.metadata.user_markdown
                step4_truncated = {
                    "step_index": 4,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "thinking": "truncated...",
                    "truncated_fields": ["thinking"],
                }
                _write_jsonl(
                    full_transcript,
                    [{**step4_truncated, "thinking": "Full thought from `transcript_full.jsonl`."}],
                )
                with open(transcript, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(step4_truncated, ensure_ascii=False) + "\n")

                metadata_cfg = AppConfig(
                    translate_api_base=f"http://127.0.0.1:{port}/v1",
                    translate_api_key="sk-hook-test",
                    translate_model="mock-flash",
                    hook_inject_mode="metadata",
                )
                res3 = asyncio.run(
                    process_post_invocation(
                        {**payload, "initialNumSteps": 4},
                        config=metadata_cfg,
                        cache_db_path=cache_db,
                        state_cache_dir=tmp_path,
                    )
                )
                self.assertEqual(len(state.calls), 2)
                sys_msg3 = res3["injectSteps"][0]["systemMessage"]
                self.assertEqual(sys_msg3["systemMessage"], "")
                self.assertIn("Full thought from `transcript_full.jsonl`.", sys_msg3["metadata"]["user_markdown"])
        finally:
            server.shutdown()
            server.server_close()

    def test_fail_open_on_missing_credentials_or_upstream_error(self):
        state = MockHookOpenAIState()
        state.fail_next = True
        server = start_mock_openai_server(state)
        port = server.server_address[1]

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                transcript = tmp_path / "transcript.jsonl"
                _write_jsonl(
                    transcript,
                    [
                        {
                            "step_index": 0,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "thinking": "Verify fail-open behavior.",
                        }
                    ],
                )
                payload = {
                    "conversationId": "conv-err",
                    "transcriptPath": str(transcript),
                    "hookEventName": "PostInvocation",
                    "initialNumSteps": 0,
                }

                # Missing API key -> {}
                no_key_cfg = AppConfig(translate_api_base="https://api.openai.com/v1", translate_api_key="")
                res_no_key = asyncio.run(
                    process_post_invocation(
                        payload,
                        config=no_key_cfg,
                        cache_db_path=tmp_path / "db1.sqlite",
                        state_cache_dir=tmp_path,
                    )
                )
                self.assertEqual(res_no_key, {})

                # Upstream 500 error -> {}
                err_cfg = AppConfig(
                    translate_api_base=f"http://127.0.0.1:{port}/v1",
                    translate_api_key="sk-test",
                    translate_model="mock-flash",
                )
                res_err = asyncio.run(
                    process_post_invocation(
                        payload,
                        config=err_cfg,
                        cache_db_path=tmp_path / "db2.sqlite",
                        state_cache_dir=tmp_path,
                    )
                )
                self.assertEqual(res_err, {})

                # Wrong hookEventName -> {}
                res_other_event = asyncio.run(
                    process_post_invocation(
                        {**payload, "hookEventName": "PreToolUse"},
                        config=err_cfg,
                        cache_db_path=tmp_path / "db2.sqlite",
                        state_cache_dir=tmp_path,
                    )
                )
                self.assertEqual(res_other_event, {})
        finally:
            server.shutdown()
            server.server_close()

    def test_subprocess_invocation_from_external_cwd(self):
        state = MockHookOpenAIState()
        server = start_mock_openai_server(state)
        port = server.server_address[1]
        repo_root = Path(__file__).resolve().parent.parent
        hook_script = repo_root / "backend" / "hook.py"

        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                external_cwd = tmp_path / "unrelated_cwd"
                external_cwd.mkdir()
                data_dir = tmp_path / "data"
                transcript = tmp_path / "transcript.jsonl"
                _write_jsonl(
                    transcript,
                    [
                        {
                            "step_index": 0,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "thinking": "Run hook from arbitrary working directory.",
                        }
                    ],
                )
                payload = {
                    "conversationId": "conv-subproc",
                    "transcriptPath": str(transcript),
                    "artifactDirectoryPath": str(tmp_path / "artifacts"),
                    "hookEventName": "PostInvocation",
                    "initialNumSteps": 0,
                }
                env = os.environ.copy()
                env.update(
                    {
                        "TRANSLATE_API_BASE": f"http://127.0.0.1:{port}/v1",
                        "TRANSLATE_API_KEY": "sk-subproc-test",
                        "TRANSLATE_MODEL": "mock-flash",
                        "THOUGHT_TRANSLATOR_DATA_DIR": str(data_dir),
                    }
                )

                proc = subprocess.run(
                    [sys.executable, str(hook_script)],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    cwd=str(external_cwd),
                    env=env,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                out = json.loads(proc.stdout.strip())
                self.assertIn("injectSteps", out)
                md = out["injectSteps"][0]["errorMessage"]["userMessage"]
                self.assertIn("【译】Run hook from arbitrary working directory.", md)

                # Simulate localized Windows CP936/GBK pipe where emoji in stdout would raise UnicodeEncodeError
                gbk_env = env.copy()
                gbk_env["PYTHONIOENCODING"] = "gbk"
                gbk_env["PYTHONUTF8"] = "0"
                payload_gbk = {
                    **payload,
                    "conversationId": "conv-subproc-gbk",
                    "artifactDirectoryPath": str(tmp_path / "artifacts_gbk"),
                }
                proc_gbk = subprocess.run(
                    [sys.executable, str(hook_script)],
                    input=json.dumps(payload_gbk).encode("utf-8"),
                    capture_output=True,
                    cwd=str(external_cwd),
                    env=gbk_env,
                    timeout=15,
                )
                self.assertEqual(proc_gbk.returncode, 0, msg=proc_gbk.stderr.decode("utf-8", "replace"))
                out_gbk = json.loads(proc_gbk.stdout.decode("utf-8").strip())
                self.assertIn("injectSteps", out_gbk)
                md_gbk = out_gbk["injectSteps"][0]["errorMessage"]["userMessage"]
                self.assertIn("💭", md_gbk)
                self.assertIn("【译】Run hook from arbitrary working directory.", md_gbk)
        finally:
            server.shutdown()
            server.server_close()

    def test_install_and_uninstall_hooks_json_preserves_existing_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            hooks_path = Path(tmp) / ".gemini" / "config" / "hooks.json"
            hooks_path.parent.mkdir(parents=True)
            hooks_path.write_text(
                json.dumps({"other-hook": {"Stop": [{"type": "command", "command": "echo ok"}]}}, indent=2),
                encoding="utf-8",
            )

            install_hook_config(hooks_path, timeout=20)
            self.assertTrue(is_hook_installed(hooks_path))
            data = json.loads(hooks_path.read_text(encoding="utf-8"))
            self.assertIn("other-hook", data)
            self.assertIn(HOOK_KEY, data)
            self.assertEqual(data[HOOK_KEY]["PostInvocation"][0]["type"], "command")
            self.assertEqual(data[HOOK_KEY]["PostInvocation"][0]["timeout"], 20)

            removed = uninstall_hook_config(hooks_path)
            self.assertTrue(removed)
            self.assertFalse(is_hook_installed(hooks_path))
            data_after = json.loads(hooks_path.read_text(encoding="utf-8"))
            self.assertIn("other-hook", data_after)
            self.assertNotIn(HOOK_KEY, data_after)


if __name__ == "__main__":
    unittest.main()
