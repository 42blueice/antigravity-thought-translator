from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from typing import Any, Awaitable, Callable

from .cache import TranslationCache
from .config import AppConfig
from .watcher import ThoughtStep

logger = logging.getLogger("thought_translator.translator")

SYSTEM_PROMPT = """你是一位精通软件工程与 AI 系统的技术翻译专家。请将模型生成的英文「思考概述（Thought Summary）」翻译为自然、简洁、符合中文技术开发语境的简体中文。

必须严格遵守以下规则：
1. 保持反引号中的代码片段、变量名、函数名、类名、文件路径、命令行、工具名称（如 `read_file`、`search_web`、`run_command`）完全原样不译。
2. 保留常见英文技术缩写与专有名词原文（如 API、SDK、Token、JSONL、CDP、SSE、WebSocket、HTTP、DOM、UI/UX、MVP、SQLite 等）。
3. 保留原有分段和列表结构，语义准确、措辞精炼。
4. 仅输出翻译后的正文内容，不要添加任何解释、前缀、后缀或多余引号。"""


def compute_chinese_ratio(text: str) -> float:
    """Compute ratio of CJK characters among alphanumeric/CJK characters."""
    if not text:
        return 0.0
    cjk_count = 0
    total_count = 0
    for ch in text:
        code = ord(ch)
        is_cjk = (0x4E00 <= code <= 0x9FFF) or (0x3400 <= code <= 0x4DBF)
        if is_cjk:
            cjk_count += 1
            total_count += 1
        elif ch.isalnum():
            total_count += 1
    if total_count == 0:
        return 0.0
    return cjk_count / total_count


def build_chat_completions_url(api_base: str) -> str:
    base = api_base.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


class TranslationService:
    """Async OpenAI-compatible translation queue with cache, skip detection, and retry."""

    def __init__(
        self,
        config_provider: Callable[[], AppConfig],
        cache: TranslationCache,
        on_step_updated: Callable[[ThoughtStep], Awaitable[None]],
    ) -> None:
        self._config_provider = config_provider
        self._cache = cache
        self._on_step_updated = on_step_updated
        self._in_flight: dict[tuple[str, int, str], asyncio.Task[None]] = {}
        self._semaphore_limit: int = max(1, config_provider().concurrency)
        self._semaphore = asyncio.Semaphore(self._semaphore_limit)
        self._httpx_client: Any = None

    def _get_semaphore(self, limit: int) -> asyncio.Semaphore:
        limit = max(1, limit)
        if limit != self._semaphore_limit:
            self._semaphore_limit = limit
            self._semaphore = asyncio.Semaphore(limit)
        return self._semaphore

    async def wait_idle(self) -> None:
        while self._in_flight:
            pending = [t for t in self._in_flight.values() if not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)

    async def close(self) -> None:
        for task in list(self._in_flight.values()):
            task.cancel()
        self._in_flight.clear()
        if self._httpx_client is not None:
            try:
                await self._httpx_client.aclose()
            except Exception:
                pass
            self._httpx_client = None

    async def _call_openai_compatible(self, cfg: AppConfig, text: str) -> str:
        url = build_chat_completions_url(cfg.translate_api_base)
        headers = {
            "Content-Type": "application/json",
        }
        if cfg.translate_api_key.strip():
            headers["Authorization"] = f"Bearer {cfg.translate_api_key.strip()}"

        payload = {
            "model": cfg.translate_model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
        }

        try:
            import httpx  # type: ignore
        except ImportError:
            httpx = None

        if httpx is not None:
            if self._httpx_client is None:
                self._httpx_client = httpx.AsyncClient()
            resp = await self._httpx_client.post(
                url,
                headers=headers,
                json=payload,
                timeout=cfg.translate_timeout,
            )
            if resp.status_code >= 400:
                detail = resp.text[:240]
                raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
            data = resp.json()
        else:
            body_bytes = json.dumps(payload).encode("utf-8")

            def _sync_post() -> dict[str, Any]:
                req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=cfg.translate_timeout) as response:
                        raw = response.read().decode("utf-8", errors="replace")
                        return json.loads(raw)
                except urllib.error.HTTPError as err:
                    err_body = err.read().decode("utf-8", errors="replace")[:240]
                    raise RuntimeError(f"HTTP {err.code}: {err_body}") from err
                except urllib.error.URLError as err:
                    raise RuntimeError(f"请求失败: {err.reason}") from err

            data = await asyncio.to_thread(_sync_post)

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise RuntimeError("翻译响应缺少 choices 字段")
        message = choices[0].get("message") or {}
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("翻译响应返回空内容")
        return content.strip()

    async def process_step(self, step: ThoughtStep, force: bool = False) -> None:
        """Schedule or immediately resolve translation for a ThoughtStep."""
        cfg = self._config_provider()
        key = (step.conversation_id, step.step_index, step.thinking_hash)

        # 1. Language detection skip
        if not force and compute_chinese_ratio(step.thinking) > cfg.chinese_skip_ratio:
            step.translation_status = "skipped"
            step.translated_text = step.thinking.strip()
            step.translation_model = "skipped(zh)"
            step.translation_error = ""
            step.cached = False
            await self._on_step_updated(step)
            return

        # 2. Local persistent cache lookup
        if not force:
            cached = self._cache.get(step.thinking, cfg.target_lang)
            if cached is not None:
                step.translation_status = "done"
                step.translated_text = cached.translated_text
                step.translation_model = cached.model
                step.translation_error = ""
                step.cached = True
                await self._on_step_updated(step)
                return

        # 3. Check credentials before queueing API call
        if not cfg.has_valid_api_credentials():
            step.translation_status = "failed"
            step.translation_error = "未配置翻译 API Key，请在「设置」中填写后重试"
            step.cached = False
            await self._on_step_updated(step)
            return

        # Deduplicate concurrent requests for identical step+hash
        existing_task = self._in_flight.get(key)
        if existing_task is not None and not existing_task.done():
            return

        step.translation_status = "translating"
        step.translation_error = ""
        await self._on_step_updated(step)

        task = asyncio.create_task(self._run_translation(step, key))
        self._in_flight[key] = task

    async def _run_translation(self, step: ThoughtStep, key: tuple[str, int, str]) -> None:
        cfg = self._config_provider()
        sem = self._get_semaphore(cfg.concurrency)
        try:
            async with sem:
                # Re-fetch latest config inside semaphore in case settings changed while queued
                latest_cfg = self._config_provider()
                if not latest_cfg.has_valid_api_credentials():
                    raise RuntimeError("未配置翻译 API Key")
                translated = await self._call_openai_compatible(latest_cfg, step.thinking)
                # Ensure step wasn't superseded by newer text hash
                if step.thinking_hash != key[2]:
                    return
                self._cache.set(step.thinking, latest_cfg.target_lang, translated, latest_cfg.translate_model)
                step.translation_status = "done"
                step.translated_text = translated
                step.translation_model = latest_cfg.translate_model
                step.translation_error = ""
                step.cached = False
                await self._on_step_updated(step)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Translation failed for %s#%s: %s",
                step.conversation_id,
                step.step_index,
                exc,
            )
            if step.thinking_hash == key[2]:
                step.translation_status = "failed"
                step.translation_error = str(exc)
                step.cached = False
                await self._on_step_updated(step)
        finally:
            self._in_flight.pop(key, None)
