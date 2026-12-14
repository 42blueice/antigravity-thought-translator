from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from backend.cache import TranslationCache
from backend.config import (
    DEFAULT_CACHE_DIR,
    DEFAULT_HOOK_INJECT_MODE,
    LOCAL_CONFIG_FILE,
    AppConfig,
    load_config,
    normalize_hook_inject_mode,
)
from backend.translator import TranslationService, compute_chinese_ratio
from backend.watcher import ThoughtStep, read_transcript_thoughts

# All hook diagnostics MUST go to stderr so stdout remains strict protojson-compatible JSON.
logger = logging.getLogger("thought_translator.hook")
if not logger.handlers:
    _handler = logging.StreamHandler(sys.stderr)
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_handler)
logger.setLevel(logging.WARNING)
logger.propagate = False

HOOK_KEY = "antigravity-thought-translator"
DEFAULT_HOOK_TIMEOUT = 25


def _sanitize_filename(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return cleaned.strip("._") or "default"


def resolve_state_path(
    conversation_id: str,
    artifact_dir: str | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Path:
    if isinstance(artifact_dir, str) and artifact_dir.strip():
        return Path(artifact_dir.strip()).expanduser() / "scratch" / ".thought_translator_hook_state.json"
    safe_id = _sanitize_filename(conversation_id)
    return cache_dir / "hook_state" / f"{safe_id}.json"


def load_hook_state(state_path: Path) -> dict[str, str]:
    if not state_path.is_file():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    seen = raw.get("seen_steps")
    if not isinstance(seen, dict):
        return {}
    return {str(k): str(v) for k, v in seen.items() if isinstance(v, str)}


def save_hook_state(state_path: Path, seen_steps: dict[str, str]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"seen_steps": seen_steps}
        tmp_path = state_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(state_path)
    except OSError as exc:
        logger.warning("Failed to persist hook state %s: %s", state_path, exc)


def format_user_markdown(steps: list[ThoughtStep]) -> str:
    if len(steps) == 1:
        return f"**💭 思维译文**\n\n{steps[0].translated_text.strip()}"
    blocks = [
        f"**💭 思维译文**（Step #{step.step_index}）\n\n{step.translated_text.strip()}"
        for step in steps
    ]
    return "\n\n---\n\n".join(blocks)


def build_inject_response(
    markdown_text: str,
    *,
    inject_mode: str = DEFAULT_HOOK_INJECT_MODE,
) -> dict[str, Any]:
    """
    Build PostInvocation injectSteps payload.

    - 'error_message' (default workaround): renders via errorMessage.userMessage
      without entering model context, avoiding Antigravity's ScrubInternalFields
      panic (proto_utils.go:34) on systemMessage.metadata.
    - 'metadata': native systemMessage.metadata.user_markdown format; currently
      triggers an Antigravity client bug (cannot convert string to message).
    """
    mode = normalize_hook_inject_mode(inject_mode)
    if mode == "metadata":
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": "",
                        "metadata": {
                            "user_markdown": markdown_text,
                        },
                    }
                }
            ]
        }

    return {
        "injectSteps": [
            {
                "errorMessage": {
                    "userMessage": markdown_text,
                }
            }
        ]
    }


async def process_post_invocation(
    payload: dict[str, Any],
    *,
    config: AppConfig | None = None,
    cache_db_path: Path | None = None,
    local_config_path: Path = LOCAL_CONFIG_FILE,
    env_file: Path | None = None,
    state_cache_dir: Path = DEFAULT_CACHE_DIR,
) -> dict[str, Any]:
    """
    Handle an Antigravity PostInvocation hook payload.
    Reads newly produced PLANNER_RESPONSE thoughts from transcriptPath, translates them,
    and returns injectSteps with metadata.user_markdown (invisible to the main model).
    Always fails open with {} on missing config, non-applicable events, or upstream errors.
    """
    hook_event = payload.get("hookEventName")
    if hook_event and hook_event != "PostInvocation":
        return {}

    transcript_raw = payload.get("transcriptPath")
    if not isinstance(transcript_raw, str) or not transcript_raw.strip():
        return {}
    transcript_path = Path(transcript_raw.strip()).expanduser()
    if not transcript_path.is_file():
        return {}

    cfg = config or load_config(config_file=local_config_path, env_file=env_file)
    if not cfg.has_valid_api_credentials():
        logger.warning("Translation API credentials not configured; skipping Thought Translator hook.")
        return {}

    conversation_id = str(
        payload.get("conversationId")
        or transcript_path.parent.parent.parent.name
        or "default"
    )
    artifact_dir = payload.get("artifactDirectoryPath")
    state_path = resolve_state_path(
        conversation_id,
        artifact_dir if isinstance(artifact_dir, str) else None,
        cache_dir=state_cache_dir,
    )
    seen_steps = load_hook_state(state_path)
    state_dirty = False

    steps = read_transcript_thoughts(transcript_path, conversation_id=conversation_id)
    if not steps:
        return {}

    initial_num_steps = payload.get("initialNumSteps")
    has_min_step = (
        isinstance(initial_num_steps, int)
        and not isinstance(initial_num_steps, bool)
        and initial_num_steps >= 0
    )

    candidates: list[ThoughtStep] = []
    for step in steps:
        if has_min_step and step.step_index < initial_num_steps:
            continue
        key = str(step.step_index)
        if seen_steps.get(key) == step.thinking_hash:
            continue
        if compute_chinese_ratio(step.thinking) > cfg.chinese_skip_ratio:
            seen_steps[key] = step.thinking_hash
            state_dirty = True
            continue
        candidates.append(step)

    if not candidates:
        if state_dirty:
            save_hook_state(state_path, seen_steps)
        return {}

    db_path = cache_db_path or (state_cache_dir / "translations.db")
    cache = TranslationCache(db_path)

    async def _noop_step(_step: ThoughtStep) -> None:
        return None

    translator = TranslationService(
        config_provider=lambda: cfg,
        cache=cache,
        on_step_updated=_noop_step,
    )

    try:
        for step in candidates:
            await translator.process_step(step)
        await translator.wait_idle()
    finally:
        await translator.close()
        cache.close()

    translated_steps = [
        step
        for step in candidates
        if step.translation_status == "done" and step.translated_text.strip()
    ]

    for step in translated_steps:
        seen_steps[str(step.step_index)] = step.thinking_hash
        state_dirty = True

    if state_dirty:
        save_hook_state(state_path, seen_steps)

    if not translated_steps:
        return {}

    markdown = format_user_markdown(translated_steps)
    return build_inject_response(markdown, inject_mode=cfg.hook_inject_mode)


def resolve_default_python() -> str:
    venv_unix = _PROJECT_ROOT / ".venv" / "bin" / "python"
    if venv_unix.is_file():
        return str(venv_unix)
    venv_win = _PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_win.is_file():
        return str(venv_win)
    return sys.executable


def format_hook_command(python_exe: str | None = None, script_path: Path | None = None) -> str:
    py = python_exe or resolve_default_python()
    script = str((script_path or Path(__file__).resolve()))
    if os.name == "nt":
        return f'call "{py}" "{script}"'
    return f"{shlex.quote(py)} {shlex.quote(script)}"


def build_hook_entry(
    python_exe: str | None = None,
    script_path: Path | None = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT,
) -> dict[str, Any]:
    return {
        "PostInvocation": [
            {
                "type": "command",
                "command": format_hook_command(python_exe=python_exe, script_path=script_path),
                "timeout": max(5, int(timeout)),
            }
        ]
    }


def install_hook_config(
    hooks_json_path: Path,
    *,
    python_exe: str | None = None,
    script_path: Path | None = None,
    timeout: int = DEFAULT_HOOK_TIMEOUT,
) -> Path:
    existing: dict[str, Any] = {}
    if hooks_json_path.is_file():
        try:
            loaded = json.loads(hooks_json_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"无法解析现有 hooks 配置文件 {hooks_json_path}: {exc}") from exc

    existing[HOOK_KEY] = build_hook_entry(
        python_exe=python_exe,
        script_path=script_path,
        timeout=timeout,
    )
    hooks_json_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = hooks_json_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(hooks_json_path)
    return hooks_json_path


def uninstall_hook_config(hooks_json_path: Path) -> bool:
    if not hooks_json_path.is_file():
        return False
    loaded = json.loads(hooks_json_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or HOOK_KEY not in loaded:
        return False
    del loaded[HOOK_KEY]
    tmp_path = hooks_json_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(loaded, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(hooks_json_path)
    return True


def global_hooks_path() -> Path:
    return Path.home() / ".gemini" / "config" / "hooks.json"


def workspace_hooks_path(workspace_dir: Path | None = None) -> Path:
    base = (workspace_dir or Path.cwd()).resolve()
    return base / ".agents" / "hooks.json"


def is_hook_installed(hooks_json_path: Path) -> bool:
    if not hooks_json_path.is_file():
        return False
    try:
        loaded = json.loads(hooks_json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(loaded, dict) and HOOK_KEY in loaded


def _ensure_utf8_stdio() -> None:
    """Ensure stdin/stdout/stderr use UTF-8 even under Windows GBK/CP936 subprocess pipes."""
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _write_stdout_json(payload: dict[str, Any]) -> None:
    serialized = json.dumps(payload, ensure_ascii=False) + "\n"
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(serialized.encode("utf-8"))
        buf.flush()
    else:
        sys.stdout.write(serialized)
        sys.stdout.flush()


def run_stdin_hook() -> int:
    _ensure_utf8_stdio()
    try:
        raw_input = sys.stdin.read()
        if not raw_input.strip():
            _write_stdout_json({})
            return 0
        payload = json.loads(raw_input)
        if not isinstance(payload, dict):
            _write_stdout_json({})
            return 0
        data_dir_raw = os.environ.get("THOUGHT_TRANSLATOR_DATA_DIR", "").strip()
        if data_dir_raw:
            data_dir = Path(data_dir_raw).expanduser()
            result = asyncio.run(
                process_post_invocation(
                    payload,
                    cache_db_path=data_dir / "translations.db",
                    local_config_path=data_dir / "config.json",
                    state_cache_dir=data_dir,
                )
            )
        else:
            result = asyncio.run(process_post_invocation(payload))
        _write_stdout_json(result)
    except Exception as exc:
        logger.warning("Thought Translator hook error (failing open): %s", exc)
        _write_stdout_json({})
    return 0


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Antigravity PostInvocation hook for Thought Translator"
    )
    parser.add_argument(
        "--install-global",
        action="store_true",
        help="Install PostInvocation hook into ~/.gemini/config/hooks.json",
    )
    parser.add_argument(
        "--uninstall-global",
        action="store_true",
        help="Remove PostInvocation hook from ~/.gemini/config/hooks.json",
    )
    parser.add_argument(
        "--install-workspace",
        nargs="?",
        const=".",
        default=None,
        metavar="DIR",
        help="Install PostInvocation hook into <DIR>/.agents/hooks.json (default: cwd)",
    )
    parser.add_argument(
        "--uninstall-workspace",
        nargs="?",
        const=".",
        default=None,
        metavar="DIR",
        help="Remove PostInvocation hook from <DIR>/.agents/hooks.json (default: cwd)",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show API credential readiness and hook installation status",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_HOOK_TIMEOUT,
        help=f"Hook command timeout in seconds (default: {DEFAULT_HOOK_TIMEOUT})",
    )
    parser.add_argument(
        "--python",
        default=None,
        help="Override Python executable path written into hooks.json",
    )

    args = parser.parse_args(argv)

    if args.install_global:
        target = install_hook_config(
            global_hooks_path(),
            python_exe=args.python,
            timeout=args.timeout,
        )
        print(f"已安装全局 Antigravity Hook：{target}")
        return 0

    if args.uninstall_global:
        removed = uninstall_hook_config(global_hooks_path())
        print("已移除全局 Antigravity Hook。" if removed else "全局 hooks.json 中未找到 Thought Translator 配置。")
        return 0

    if args.install_workspace is not None:
        target = install_hook_config(
            workspace_hooks_path(Path(args.install_workspace)),
            python_exe=args.python,
            timeout=args.timeout,
        )
        print(f"已安装项目级 Antigravity Hook：{target}")
        return 0

    if args.uninstall_workspace is not None:
        removed = uninstall_hook_config(workspace_hooks_path(Path(args.uninstall_workspace)))
        print("已移除项目级 Antigravity Hook。" if removed else "项目 .agents/hooks.json 中未找到 Thought Translator 配置。")
        return 0

    if args.status:
        cfg = load_config()
        g_path = global_hooks_path()
        w_path = workspace_hooks_path()
        status_info = {
            "credentials_ready": cfg.has_valid_api_credentials(),
            "translate_api_base": cfg.translate_api_base,
            "translate_model": cfg.translate_model,
            "hook_inject_mode": cfg.hook_inject_mode,
            "global_hooks_path": str(g_path),
            "global_hook_installed": is_hook_installed(g_path),
            "workspace_hooks_path": str(w_path),
            "workspace_hook_installed": is_hook_installed(w_path),
        }
        print(json.dumps(status_info, ensure_ascii=False, indent=2))
        return 0

    return run_stdin_hook()


if __name__ == "__main__":
    raise SystemExit(main())
