"""SQLite persistence for local personal accounts, uploaded books, and listening memory."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Optional

from app.ebook_parser import ParsedBook

DEFAULT_PROFILE_ID = "default"

DEFAULT_TTS_SETTINGS: dict[str, Any] = {
    "enabled": bool(os.environ.get("DUMB_SPEAKER_TTS_URL", "").strip()),
    "use_as_default": False,
    "provider": os.environ.get("DUMB_SPEAKER_TTS_PROVIDER", "openai_compat"),
    "base_url": os.environ.get("DUMB_SPEAKER_TTS_URL", "http://127.0.0.1:8880").strip(),
    "model": os.environ.get("DUMB_SPEAKER_TTS_MODEL", "kokoro").strip(),
    "voice": os.environ.get("DUMB_SPEAKER_TTS_VOICE", "af_heart").strip(),
    "api_key": os.environ.get("DUMB_SPEAKER_TTS_API_KEY", "").strip(),
}


class LibraryStore:
    """Thread-safe local SQLite store for personal audiobook accounts and progress."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.db_path = data_dir / "library.db"
        self.books_dir = data_dir / "books"
        self.voice_samples_dir = data_dir / "voice_samples"
        self.xtts_config_dir = data_dir / "xtts_config"
        self._lock = threading.RLock()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.books_dir.mkdir(parents=True, exist_ok=True)
        self.voice_samples_dir.mkdir(parents=True, exist_ok=True)
        self.xtts_config_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self.sync_xtts_voice_config()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS profiles (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    default_voice TEXT,
                    default_speed REAL NOT NULL DEFAULT 1.0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS books (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    filename TEXT NOT NULL,
                    file_format TEXT NOT NULL,
                    language TEXT NOT NULL DEFAULT 'en',
                    voice TEXT,
                    speed REAL NOT NULL DEFAULT 1.0,
                    total_chunks INTEGER NOT NULL,
                    total_chars INTEGER NOT NULL,
                    estimated_seconds INTEGER NOT NULL,
                    current_chunk INTEGER NOT NULL DEFAULT 0,
                    current_offset REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'new',
                    chapters_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    last_listened_at REAL
                );

                CREATE TABLE IF NOT EXISTS book_chunks (
                    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                    chunk_index INTEGER NOT NULL,
                    chapter_title TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL,
                    PRIMARY KEY (book_id, chunk_index)
                );

                CREATE TABLE IF NOT EXISTS bookmarks (
                    id TEXT PRIMARY KEY,
                    book_id TEXT NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                    chunk_index INTEGER NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS voice_samples (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_books_profile ON books(profile_id);
                CREATE INDEX IF NOT EXISTS idx_bookmarks_book ON bookmarks(book_id);
                """
            )
            # Lightweight migration for existing databases created before current_offset
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(books)").fetchall()}
            if "current_offset" not in cols:
                conn.execute("ALTER TABLE books ADD COLUMN current_offset REAL NOT NULL DEFAULT 0.0")
            existing = conn.execute(
                "SELECT id FROM profiles WHERE id = ?", (DEFAULT_PROFILE_ID,)
            ).fetchone()
            if not existing:
                conn.execute(
                    """
                    INSERT INTO profiles (id, name, default_voice, default_speed, created_at)
                    VALUES (?, ?, NULL, 1.0, ?)
                    """,
                    (DEFAULT_PROFILE_ID, "My Library", time.time()),
                )

    def audio_cache_dir(self, book_id: str) -> Path:
        path = self.books_dir / book_id / "audio"
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ---- Profiles (local accounts, no password) ----

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.*,
                       COUNT(b.id) AS total_books,
                       SUM(CASE WHEN b.status = 'in_progress' THEN 1 ELSE 0 END) AS in_progress_books,
                       SUM(CASE WHEN b.status = 'completed' THEN 1 ELSE 0 END) AS completed_books
                FROM profiles p
                LEFT JOIN books b ON b.profile_id = p.id
                GROUP BY p.id
                ORDER BY CASE WHEN p.id = ? THEN 0 ELSE 1 END, p.created_at ASC
                """,
                (DEFAULT_PROFILE_ID,),
            ).fetchall()
            return [self._serialize_profile(r) for r in rows]

    def get_profile(self, profile_id: str = DEFAULT_PROFILE_ID) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT p.*,
                       COUNT(b.id) AS total_books,
                       SUM(CASE WHEN b.status = 'in_progress' THEN 1 ELSE 0 END) AS in_progress_books,
                       SUM(CASE WHEN b.status = 'completed' THEN 1 ELSE 0 END) AS completed_books
                FROM profiles p
                LEFT JOIN books b ON b.profile_id = p.id
                WHERE p.id = ?
                GROUP BY p.id
                """,
                (profile_id,),
            ).fetchone()
            if not row:
                raise LookupError(f"Profile {profile_id!r} not found.")
            return self._serialize_profile(row)

    def create_profile(
        self,
        name: str,
        default_voice: Optional[str] = None,
        default_speed: float = 1.0,
    ) -> dict[str, Any]:
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("Profile name cannot be empty.")
        speed = max(0.5, min(2.0, float(default_speed)))
        profile_id = uuid.uuid4().hex[:12]
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO profiles (id, name, default_voice, default_speed, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (profile_id, cleaned[:60], default_voice or None, speed, time.time()),
            )
        return self.get_profile(profile_id)

    def update_profile(
        self,
        profile_id: str,
        name: Optional[str] = None,
        default_voice: Optional[str] = None,
        default_speed: Optional[float] = None,
        clear_voice: bool = False,
    ) -> dict[str, Any]:
        current = self.get_profile(profile_id)
        new_name = name.strip()[:60] if name is not None else current["name"]
        if not new_name:
            raise ValueError("Profile name cannot be empty.")
        if clear_voice:
            new_voice = None
        elif default_voice is not None:
            new_voice = default_voice.strip() or None
        else:
            new_voice = current["default_voice"]
        new_speed = (
            max(0.5, min(2.0, float(default_speed)))
            if default_speed is not None
            else current["default_speed"]
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE profiles
                SET name = ?, default_voice = ?, default_speed = ?
                WHERE id = ?
                """,
                (new_name, new_voice, new_speed, profile_id),
            )
        return self.get_profile(profile_id)

    @staticmethod
    def _serialize_profile(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "default_voice": row["default_voice"],
            "default_speed": row["default_speed"],
            "created_at": row["created_at"],
            "total_books": int(row["total_books"] or 0),
            "in_progress_books": int(row["in_progress_books"] or 0),
            "completed_books": int(row["completed_books"] or 0),
        }

    # ---- Books ----

    def add_book(
        self,
        profile_id: str,
        filename: str,
        parsed: ParsedBook,
        title_override: Optional[str] = None,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
    ) -> dict[str, Any]:
        profile = self.get_profile(profile_id)
        book_id = uuid.uuid4().hex[:12]
        now = time.time()
        title = (title_override or "").strip() or parsed.title
        chosen_voice = voice if voice is not None else profile["default_voice"]
        chosen_speed = (
            max(0.5, min(2.0, float(speed)))
            if speed is not None
            else profile["default_speed"]
        )

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO books (
                    id, profile_id, title, author, filename, file_format,
                    language, voice, speed, total_chunks, total_chars,
                    estimated_seconds, current_chunk, status, chapters_json,
                    created_at, last_listened_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'new', ?, ?, NULL)
                """,
                (
                    book_id,
                    profile_id,
                    title[:200],
                    parsed.author[:200],
                    filename,
                    parsed.file_format,
                    parsed.language,
                    chosen_voice,
                    chosen_speed,
                    len(parsed.chunks),
                    parsed.total_chars,
                    parsed.estimated_seconds,
                    json.dumps(parsed.chapters, ensure_ascii=False),
                    now,
                ),
            )
            conn.executemany(
                """
                INSERT INTO book_chunks (book_id, chunk_index, chapter_title, text)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (book_id, c.index, c.chapter_title, c.text)
                    for c in parsed.chunks
                ],
            )
        return self.get_book(book_id)

    def list_books(
        self,
        profile_id: str = DEFAULT_PROFILE_ID,
        status: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        self.get_profile(profile_id)
        query = "SELECT * FROM books WHERE profile_id = ?"
        params: list[Any] = [profile_id]
        if status and status in ("new", "in_progress", "completed"):
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY COALESCE(last_listened_at, created_at) DESC, created_at DESC"

        with self._lock, self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._serialize_book(conn, r, include_details=False) for r in rows]

    def get_book(self, book_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
            if not row:
                raise LookupError(f"Book {book_id!r} not found.")
            return self._serialize_book(conn, row, include_details=True)

    def get_chunk(self, book_id: str, chunk_index: int) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT chunk_index, chapter_title, text
                FROM book_chunks
                WHERE book_id = ? AND chunk_index = ?
                """,
                (book_id, chunk_index),
            ).fetchone()
            if not row:
                raise LookupError(f"Chunk {chunk_index} not found for book {book_id!r}.")
            return {
                "index": row["chunk_index"],
                "chapter_title": row["chapter_title"],
                "text": row["text"],
            }

    def get_chunks_window(
        self,
        book_id: str,
        start: int = 0,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        start = max(0, int(start))
        limit = max(1, min(100, int(limit)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT chunk_index, chapter_title, text
                FROM book_chunks
                WHERE book_id = ? AND chunk_index >= ?
                ORDER BY chunk_index ASC
                LIMIT ?
                """,
                (book_id, start, limit),
            ).fetchall()
            return [
                {
                    "index": r["chunk_index"],
                    "chapter_title": r["chapter_title"],
                    "text": r["text"],
                }
                for r in rows
            ]

    def update_progress(
        self,
        book_id: str,
        current_chunk: int,
        status: Optional[str] = None,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        touch_listened: bool = True,
        current_offset: Optional[float] = None,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
            if not row:
                raise LookupError(f"Book {book_id!r} not found.")
            total = int(row["total_chunks"])
            clamped = max(0, min(max(0, total - 1), int(current_chunk)))

            if current_offset is not None:
                new_offset = max(0.0, float(current_offset))
            elif clamped != int(row["current_chunk"]):
                new_offset = 0.0
            else:
                new_offset = max(0.0, float(row["current_offset"] or 0.0))

            if status in ("new", "in_progress", "completed"):
                new_status = status
            else:
                if total > 0 and clamped >= total - 1 and row["status"] == "completed":
                    new_status = "completed"
                elif clamped > 0 or new_offset > 0 or touch_listened:
                    new_status = "in_progress"
                else:
                    new_status = row["status"]

            new_voice = row["voice"] if voice is None else (voice.strip() or None)
            new_speed = (
                max(0.5, min(2.0, float(speed)))
                if speed is not None
                else float(row["speed"])
            )
            listened_at = time.time() if touch_listened else row["last_listened_at"]

            conn.execute(
                """
                UPDATE books
                SET current_chunk = ?, current_offset = ?, status = ?, voice = ?, speed = ?, last_listened_at = ?
                WHERE id = ?
                """,
                (clamped, new_offset, new_status, new_voice, new_speed, listened_at, book_id),
            )
        return self.get_book(book_id)

    def mark_completed(self, book_id: str) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT total_chunks FROM books WHERE id = ?", (book_id,)).fetchone()
            if not row:
                raise LookupError(f"Book {book_id!r} not found.")
            last_idx = max(0, int(row["total_chunks"]) - 1)
            conn.execute(
                """
                UPDATE books
                SET current_chunk = ?, status = 'completed', last_listened_at = ?
                WHERE id = ?
                """,
                (last_idx, time.time(), book_id),
            )
        return self.get_book(book_id)

    def delete_book(self, book_id: str) -> None:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
            if cur.rowcount == 0:
                raise LookupError(f"Book {book_id!r} not found.")
        book_dir = self.books_dir / book_id
        if book_dir.exists():
            shutil.rmtree(book_dir, ignore_errors=True)

    # ---- Bookmarks ----

    def add_bookmark(
        self,
        book_id: str,
        chunk_index: int,
        label: str = "",
    ) -> dict[str, Any]:
        chunk = self.get_chunk(book_id, chunk_index)
        bm_id = uuid.uuid4().hex[:10]
        now = time.time()
        clean_label = label.strip()[:120] or f"{chunk['chapter_title']} (Segment {chunk_index + 1})"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bookmarks (id, book_id, chunk_index, label, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (bm_id, book_id, chunk_index, clean_label, now),
            )
        return {
            "id": bm_id,
            "book_id": book_id,
            "chunk_index": chunk_index,
            "label": clean_label,
            "created_at": now,
        }

    def delete_bookmark(self, bookmark_id: str) -> None:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM bookmarks WHERE id = ?", (bookmark_id,))
            if cur.rowcount == 0:
                raise LookupError(f"Bookmark {bookmark_id!r} not found.")

    # ---- Local AI TTS Settings & Voice Clone Samples ----

    def get_tts_settings(self) -> dict[str, Any]:
        settings = dict(DEFAULT_TTS_SETTINGS)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value_json FROM app_settings WHERE key = 'local_tts'"
            ).fetchone()
            if row:
                try:
                    saved = json.loads(row["value_json"])
                    if isinstance(saved, dict):
                        settings.update(saved)
                except Exception:
                    pass
        return settings

    def save_tts_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        current = self.get_tts_settings()
        for key in ("enabled", "use_as_default", "provider", "base_url", "model", "voice", "api_key"):
            if key in updates and updates[key] is not None:
                val = updates[key]
                if isinstance(val, str):
                    val = val.strip()
                current[key] = val
        if current.get("provider") not in ("openai_compat", "chatterbox"):
            current["provider"] = "openai_compat"
        current["base_url"] = str(current.get("base_url") or "").rstrip("/")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value_json)
                VALUES ('local_tts', ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
                """,
                (json.dumps(current, ensure_ascii=False),),
            )
        return current

    def list_voice_samples(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, filename, created_at FROM voice_samples ORDER BY created_at DESC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                path = self.voice_samples_dir / r["filename"]
                if path.is_file():
                    out.append(
                        {
                            "id": r["id"],
                            "name": r["name"],
                            "filename": r["filename"],
                            "created_at": r["created_at"],
                            "size_bytes": path.stat().st_size,
                        }
                    )
            return out

    def add_voice_sample(self, name: str, orig_filename: str, content: bytes) -> dict[str, Any]:
        cleaned_name = name.strip()[:60]
        if not cleaned_name:
            raise ValueError("Voice name cannot be empty.")
        if not content:
            raise ValueError("Voice sample audio file is empty.")
        ext = Path(orig_filename or "sample.wav").suffix.lower()
        if ext not in (".wav", ".mp3", ".ogg", ".flac", ".m4a", ".webm"):
            raise ValueError("Supported voice sample formats: WAV, MP3, OGG, FLAC, M4A, WEBM.")
        sample_id = uuid.uuid4().hex[:10]
        safe_filename = f"voice_{sample_id}{ext}"
        dest = self.voice_samples_dir / safe_filename
        dest.write_bytes(content)
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO voice_samples (id, name, filename, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (sample_id, cleaned_name, safe_filename, now),
            )
        self.sync_xtts_voice_config()
        return {
            "id": sample_id,
            "name": cleaned_name,
            "filename": safe_filename,
            "created_at": now,
            "size_bytes": len(content),
        }

    def get_voice_sample_path(self, sample_id: str) -> tuple[dict[str, Any], Path]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, filename, created_at FROM voice_samples WHERE id = ?",
                (sample_id,),
            ).fetchone()
            if not row:
                raise LookupError(f"Voice sample {sample_id!r} not found.")
            path = self.voice_samples_dir / row["filename"]
            if not path.is_file():
                raise FileNotFoundError(f"Voice sample file missing for {sample_id!r}.")
            return dict(row), path

    def delete_voice_sample(self, sample_id: str) -> None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT filename FROM voice_samples WHERE id = ?", (sample_id,)
            ).fetchone()
            if not row:
                raise LookupError(f"Voice sample {sample_id!r} not found.")
            conn.execute("DELETE FROM voice_samples WHERE id = ?", (sample_id,))
        path = self.voice_samples_dir / row["filename"]
        if path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
        self.sync_xtts_voice_config()

    def sync_xtts_voice_config(self) -> Path:
        """Write data/xtts_config/voice_to_speaker.yaml so openedai-speech (XTTS-v2) loads uploaded clones."""
        lines = [
            "tts-1:",
            "  alloy:",
            "    model: voices/en_US-libritts_r-medium.onnx",
            "    speaker: 79",
            "  echo:",
            "    model: voices/en_US-ryan-high.onnx",
            "    speaker:",
            "  fable:",
            "    model: voices/en_GB-northern_english_male-medium.onnx",
            "    speaker:",
            "  onyx:",
            "    model: voices/en_US-libritts_r-medium.onnx",
            "    speaker: 159",
            "  nova:",
            "    model: voices/en_US-libritts_r-medium.onnx",
            "    speaker: 107",
            "  shimmer:",
            "    model: voices/en_US-libritts_r-medium.onnx",
            "    speaker: 163",
            "tts-1-hd:",
            "  alloy:",
            "    model: xtts",
            "    speaker: voices/alloy.wav",
            "  echo:",
            "    model: xtts",
            "    speaker: voices/echo.wav",
            "  fable:",
            "    model: xtts",
            "    speaker: voices/fable.wav",
            "  onyx:",
            "    model: xtts",
            "    speaker: voices/onyx.wav",
            "  nova:",
            "    model: xtts",
            "    speaker: voices/nova.wav",
            "  shimmer:",
            "    model: xtts",
            "    speaker: voices/shimmer.wav",
        ]
        for sample in self.list_voice_samples():
            stem = Path(sample["filename"]).stem
            safe_comment = sample["name"].replace("\n", " ").replace("\r", " ")
            lines.extend(
                [
                    f"  {stem}:",
                    "    model: xtts",
                    f"    speaker: voices/custom/{sample['filename']}",
                    "    language: auto",
                    "    enable_text_splitting: True",
                    f"    comment: {safe_comment}",
                ]
            )
        out_path = self.xtts_config_dir / "voice_to_speaker.yaml"
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out_path

    @staticmethod
    def _serialize_book(
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        include_details: bool,
    ) -> dict[str, Any]:
        total = int(row["total_chunks"])
        current = int(row["current_chunk"])
        status = row["status"]
        if status == "completed":
            percent = 100.0
        elif total <= 0:
            percent = 0.0
        else:
            percent = round((current / total) * 100.0, 1)

        cur_chunk_row = conn.execute(
            """
            SELECT chapter_title, text
            FROM book_chunks
            WHERE book_id = ? AND chunk_index = ?
            """,
            (row["id"], current),
        ).fetchone()

        data: dict[str, Any] = {
            "id": row["id"],
            "profile_id": row["profile_id"],
            "title": row["title"],
            "author": row["author"],
            "filename": row["filename"],
            "file_format": row["file_format"],
            "language": row["language"],
            "voice": row["voice"],
            "speed": float(row["speed"]),
            "total_chunks": total,
            "total_chars": int(row["total_chars"]),
            "estimated_seconds": int(row["estimated_seconds"]),
            "current_chunk": current,
            "current_offset": round(float(row["current_offset"] or 0.0), 2),
            "current_chapter": cur_chunk_row["chapter_title"] if cur_chunk_row else "",
            "current_preview": (cur_chunk_row["text"][:180] if cur_chunk_row else ""),
            "progress_percent": percent,
            "status": status,
            "created_at": row["created_at"],
            "last_listened_at": row["last_listened_at"],
        }

        if include_details:
            try:
                data["chapters"] = json.loads(row["chapters_json"] or "[]")
            except Exception:
                data["chapters"] = []
            bm_rows = conn.execute(
                """
                SELECT id, book_id, chunk_index, label, created_at
                FROM bookmarks
                WHERE book_id = ?
                ORDER BY chunk_index ASC, created_at DESC
                """,
                (row["id"],),
            ).fetchall()
            data["bookmarks"] = [
                {
                    "id": b["id"],
                    "book_id": b["book_id"],
                    "chunk_index": b["chunk_index"],
                    "label": b["label"],
                    "created_at": b["created_at"],
                }
                for b in bm_rows
            ]
        return data
