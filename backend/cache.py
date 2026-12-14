from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class CachedTranslation:
    cache_key: str
    translated_text: str
    model: str
    updated_at: float


def compute_cache_key(thinking: str, target_lang: str) -> str:
    normalized = f"{thinking.strip()}::{target_lang.strip()}"
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def compute_text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TranslationCache:
    """SQLite-backed local persistent translation cache."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS translations (
                    cache_key TEXT PRIMARY KEY,
                    target_lang TEXT NOT NULL,
                    model TEXT NOT NULL,
                    translated_text TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def get(self, thinking: str, target_lang: str) -> CachedTranslation | None:
        key = compute_cache_key(thinking, target_lang)
        with self._lock:
            row = self._conn.execute(
                "SELECT cache_key, translated_text, model, updated_at FROM translations WHERE cache_key = ?",
                (key,),
            ).fetchone()
        if not row:
            return None
        return CachedTranslation(
            cache_key=row[0],
            translated_text=row[1],
            model=row[2],
            updated_at=row[3],
        )

    def set(self, thinking: str, target_lang: str, translated_text: str, model: str) -> CachedTranslation:
        key = compute_cache_key(thinking, target_lang)
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO translations (cache_key, target_lang, model, translated_text, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    model = excluded.model,
                    translated_text = excluded.translated_text,
                    updated_at = excluded.updated_at
                """,
                (key, target_lang, model, translated_text, now, now),
            )
            self._conn.commit()
        return CachedTranslation(
            cache_key=key,
            translated_text=translated_text,
            model=model,
            updated_at=now,
        )

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) FROM translations").fetchone()
        return int(row[0]) if row else 0

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM translations")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
