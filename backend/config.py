from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CACHE_DIR = PROJECT_ROOT / ".cache"
LOCAL_CONFIG_FILE = DEFAULT_CACHE_DIR / "config.json"


def load_dotenv_file(env_path: Path) -> None:
    """Load simple KEY=VALUE pairs from .env without overriding existing env vars."""
    if not env_path.is_file():
        return
    try:
        content = env_path.read_text(encoding="utf-8")
    except OSError:
        return

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        os.environ.setdefault(key, val)


def resolve_default_brain_dir() -> Path:
    """Resolve Antigravity brain directory across Windows, macOS, and Linux."""
    primary = Path.home() / ".gemini" / "antigravity" / "brain"
    if primary.exists():
        return primary
    fallback = Path.home() / ".gemini" / "jetski" / "brain"
    if fallback.exists():
        return fallback
    return primary


def _parse_int(value: Any, default: int, minimum: int = 1, maximum: int = 1000) -> int:
    try:
        parsed = int(value)
        return max(minimum, min(maximum, parsed))
    except (TypeError, ValueError):
        return default


def _parse_float(value: Any, default: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    try:
        parsed = float(value)
        return max(minimum, min(maximum, parsed))
    except (TypeError, ValueError):
        return default


HOOK_INJECT_MODES = ("error_message", "metadata")
DEFAULT_HOOK_INJECT_MODE = "error_message"


def normalize_hook_inject_mode(value: Any, default: str = DEFAULT_HOOK_INJECT_MODE) -> str:
    """Normalize hook injection mode between 'error_message' and 'metadata'."""
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_")
        if normalized in ("error_message", "errormessage", "error"):
            return "error_message"
        if normalized in ("metadata", "user_markdown", "system_message_metadata"):
            return "metadata"
    return default


def mask_api_key(api_key: str) -> str:
    if not api_key:
        return ""
    if len(api_key) <= 8:
        return "*" * len(api_key)
    return f"{api_key[:4]}...{api_key[-4:]}"


@dataclass
class AppConfig:
    translate_api_base: str = "https://api.openai.com/v1"
    translate_api_key: str = ""
    translate_model: str = "gpt-4o-mini"
    concurrency: int = 3
    translate_timeout: float = 15.0
    target_lang: str = "zh-CN"
    chinese_skip_ratio: float = 0.40
    brain_dir: str = ""
    hook_inject_mode: str = DEFAULT_HOOK_INJECT_MODE
    host: str = "127.0.0.1"
    port: int = 8765

    def resolved_brain_dir(self) -> Path:
        if self.brain_dir.strip():
            return Path(self.brain_dir.strip()).expanduser()
        return resolve_default_brain_dir()

    def is_local_endpoint(self) -> bool:
        base = self.translate_api_base.lower()
        return any(host in base for host in ("127.0.0.1", "localhost", "0.0.0.0", "ollama"))

    def has_valid_api_credentials(self) -> bool:
        key = self.translate_api_key.strip()
        if self.is_local_endpoint():
            return bool(self.translate_api_base.strip() and self.translate_model.strip())
        if not key or key == "your-api-key-here":
            return False
        return bool(self.translate_api_base.strip() and self.translate_model.strip())

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "translate_api_base": self.translate_api_base,
            "translate_api_key_masked": mask_api_key(self.translate_api_key),
            "has_api_key": bool(self.translate_api_key and self.translate_api_key != "your-api-key-here"),
            "credentials_ready": self.has_valid_api_credentials(),
            "translate_model": self.translate_model,
            "concurrency": self.concurrency,
            "translate_timeout": self.translate_timeout,
            "target_lang": self.target_lang,
            "chinese_skip_ratio": self.chinese_skip_ratio,
            "brain_dir": self.brain_dir,
            "resolved_brain_dir": str(self.resolved_brain_dir()),
            "hook_inject_mode": self.hook_inject_mode,
            "host": self.host,
            "port": self.port,
        }


def load_config(config_file: Path = LOCAL_CONFIG_FILE, env_file: Path | None = None) -> AppConfig:
    if env_file is None:
        env_file = PROJECT_ROOT / ".env"
    load_dotenv_file(env_file)

    cfg = AppConfig(
        translate_api_base=os.environ.get("TRANSLATE_API_BASE", "https://api.openai.com/v1").strip(),
        translate_api_key=os.environ.get("TRANSLATE_API_KEY", "").strip(),
        translate_model=os.environ.get("TRANSLATE_MODEL", "gpt-4o-mini").strip(),
        concurrency=_parse_int(os.environ.get("CONCURRENCY"), 3, 1, 20),
        translate_timeout=_parse_float(os.environ.get("TRANSLATE_TIMEOUT"), 15.0, 1.0, 120.0),
        target_lang=os.environ.get("TARGET_LANG", "zh-CN").strip() or "zh-CN",
        chinese_skip_ratio=_parse_float(os.environ.get("CHINESE_SKIP_RATIO"), 0.40, 0.0, 1.0),
        brain_dir=os.environ.get("BRAIN_DIR", "").strip(),
        hook_inject_mode=normalize_hook_inject_mode(os.environ.get("HOOK_INJECT_MODE"), DEFAULT_HOOK_INJECT_MODE),
        host=os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=_parse_int(os.environ.get("PORT"), 8765, 1, 65535),
    )

    if config_file.is_file():
        try:
            saved = json.loads(config_file.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                if isinstance(saved.get("translate_api_base"), str):
                    cfg.translate_api_base = saved["translate_api_base"].strip()
                if isinstance(saved.get("translate_api_key"), str) and saved["translate_api_key"].strip():
                    cfg.translate_api_key = saved["translate_api_key"].strip()
                if isinstance(saved.get("translate_model"), str):
                    cfg.translate_model = saved["translate_model"].strip()
                if "concurrency" in saved:
                    cfg.concurrency = _parse_int(saved["concurrency"], cfg.concurrency, 1, 20)
                if "translate_timeout" in saved:
                    cfg.translate_timeout = _parse_float(saved["translate_timeout"], cfg.translate_timeout, 1.0, 120.0)
                if isinstance(saved.get("target_lang"), str) and saved["target_lang"].strip():
                    cfg.target_lang = saved["target_lang"].strip()
                if "chinese_skip_ratio" in saved:
                    cfg.chinese_skip_ratio = _parse_float(saved["chinese_skip_ratio"], cfg.chinese_skip_ratio, 0.0, 1.0)
                if isinstance(saved.get("brain_dir"), str):
                    cfg.brain_dir = saved["brain_dir"].strip()
                if "hook_inject_mode" in saved:
                    cfg.hook_inject_mode = normalize_hook_inject_mode(
                        saved["hook_inject_mode"], cfg.hook_inject_mode
                    )
        except (OSError, json.JSONDecodeError):
            pass

    return cfg


def save_local_config(cfg: AppConfig, config_file: Path = LOCAL_CONFIG_FILE) -> None:
    config_file.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(cfg)
    # Only persist settings configurable from UI
    persist = {
        "translate_api_base": payload["translate_api_base"],
        "translate_api_key": payload["translate_api_key"],
        "translate_model": payload["translate_model"],
        "concurrency": payload["concurrency"],
        "translate_timeout": payload["translate_timeout"],
        "target_lang": payload["target_lang"],
        "chinese_skip_ratio": payload["chinese_skip_ratio"],
        "brain_dir": payload["brain_dir"],
        "hook_inject_mode": payload["hook_inject_mode"],
    }
    tmp_path = config_file.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(persist, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(config_file)
