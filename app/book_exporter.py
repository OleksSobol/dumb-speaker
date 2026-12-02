"""Background full-book (or range) single-file audiobook exporter."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.audiobook_player import AudiobookPlayer
from app.library_store import LibraryStore
from app.tts import synthesize_wav

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_slug(title: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", (title or "audiobook").strip()).strip("._-")
    return (cleaned[:64] or "audiobook")


@dataclass
class ExportJob:
    book_id: str
    book_title: str
    voice: Optional[str]
    speed: float
    start_chunk: int
    end_chunk: int  # inclusive
    output_format: str = "wav"
    status: str = "running"  # running | completed | cancelled | failed
    done_chunks: int = 0
    total_chunks: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    output_filename: Optional[str] = None
    size_bytes: int = 0
    error: Optional[str] = None
    task: Optional[asyncio.Task[None]] = None

    def to_dict(self) -> dict[str, Any]:
        pct = round((self.done_chunks / self.total_chunks) * 100.0, 1) if self.total_chunks > 0 else 0.0
        eta_seconds: Optional[int] = None
        if self.status == "running" and self.done_chunks > 0 and self.total_chunks > self.done_chunks:
            elapsed = max(0.1, time.time() - self.started_at)
            rate = self.done_chunks / elapsed
            eta_seconds = int(round((self.total_chunks - self.done_chunks) / rate))
        return {
            "book_id": self.book_id,
            "book_title": self.book_title,
            "voice": self.voice,
            "speed": self.speed,
            "start_chunk": self.start_chunk,
            "end_chunk": self.end_chunk,
            "output_format": self.output_format,
            "status": self.status,
            "done_chunks": self.done_chunks,
            "total_chunks": self.total_chunks,
            "progress_percent": pct,
            "eta_seconds": eta_seconds,
            "output_filename": self.output_filename,
            "size_bytes": self.size_bytes,
            "error": self.error,
        }


class BookExportManager:
    """Manages background single-file audiobook generation jobs."""

    def __init__(self, store: LibraryStore, player: AudiobookPlayer) -> None:
        self._store = store
        self._player = player
        self._jobs: dict[str, ExportJob] = {}

    def exports_dir(self, book_id: str) -> Path:
        path = self._store.books_dir / Path(book_id).name / "exports"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def list_exports(self, book_id: str) -> list[dict[str, Any]]:
        d = self.exports_dir(book_id)
        files = sorted(
            (p for p in d.iterdir() if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in (".wav", ".mp3")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return [
            {
                "filename": p.name,
                "size_bytes": p.stat().st_size,
                "created_at": p.stat().st_mtime,
                "download_url": f"/api/books/{book_id}/export/download/{p.name}",
            }
            for p in files
        ]

    def get_export_file(self, book_id: str, filename: str) -> Path:
        safe_name = Path(filename).name
        path = self.exports_dir(book_id) / safe_name
        if not path.is_file():
            raise FileNotFoundError(f"Exported audio file {safe_name!r} not found.")
        return path

    def delete_export(self, book_id: str, filename: str) -> None:
        path = self.get_export_file(book_id, filename)
        path.unlink()

    def status(self, book_id: str) -> dict[str, Any]:
        job = self._jobs.get(book_id)
        return {
            "job": job.to_dict() if job else None,
            "exports": self.list_exports(book_id),
            "ffmpeg_available": shutil.which("ffmpeg") is not None,
        }

    async def start(
        self,
        book_id: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        start_chunk: Optional[int] = None,
        end_chunk: Optional[int] = None,
        output_format: str = "wav",
    ) -> dict[str, Any]:
        book = self._store.get_book(book_id)
        total = int(book["total_chunks"])
        if total <= 0:
            raise ValueError("Book has no readable text chunks.")

        existing = self._jobs.get(book_id)
        if existing and existing.status == "running" and existing.task and not existing.task.done():
            raise ValueError("An export is already running for this book. Cancel it first.")

        s_idx = max(0, min(total - 1, int(start_chunk) if start_chunk is not None else 0))
        e_idx = max(s_idx, min(total - 1, int(end_chunk) if end_chunk is not None else total - 1))

        chosen_voice = voice if voice is not None else book["voice"]
        if chosen_voice == "auto":
            chosen_voice = None
        chosen_speed = max(0.5, min(2.0, float(speed if speed is not None else (book["speed"] or 1.0))))

        fmt = output_format.lower().strip()
        if fmt == "mp3" and shutil.which("ffmpeg") is None:
            fmt = "wav"
        elif fmt not in ("wav", "mp3"):
            fmt = "wav"

        job = ExportJob(
            book_id=book_id,
            book_title=book["title"],
            voice=chosen_voice,
            speed=chosen_speed,
            start_chunk=s_idx,
            end_chunk=e_idx,
            output_format=fmt,
            total_chunks=(e_idx - s_idx + 1),
        )
        self._jobs[book_id] = job
        job.task = asyncio.create_task(self._run_export(job))
        return self.status(book_id)

    async def cancel(self, book_id: str) -> dict[str, Any]:
        job = self._jobs.get(book_id)
        if job and job.task and not job.task.done():
            job.task.cancel()
            try:
                await job.task
            except asyncio.CancelledError:
                pass
        return self.status(book_id)

    async def shutdown(self) -> None:
        for job in list(self._jobs.values()):
            if job.task and not job.task.done():
                job.task.cancel()
                try:
                    await job.task
                except asyncio.CancelledError:
                    pass

    async def _run_export(self, job: ExportJob) -> None:
        out_dir = self.exports_dir(job.book_id)
        slug = _safe_slug(job.book_title)
        range_tag = ""
        book = self._store.get_book(job.book_id)
        if job.start_chunk > 0 or job.end_chunk < int(book["total_chunks"]) - 1:
            range_tag = f"_seg{job.start_chunk + 1}-{job.end_chunk + 1}"
        ts = time.strftime("%Y%m%d_%H%M%S")
        tmp_wav = out_dir / f".{slug}{range_tag}_{ts}.tmp.wav"
        final_name = f"{slug}{range_tag}_{ts}.{job.output_format}"
        final_path = out_dir / final_name

        writer: Optional[wave.Wave_write] = None
        silence_bytes = b""
        tmp_chunks_dir = Path(tempfile.mkdtemp(prefix="export_chunks_", dir=str(out_dir)))
        remote_cfg = self._store.get_tts_settings()

        # Parallel synthesis concurrency: 4 for Kokoro/Piper, 2 for XTTS cloning (heavy VRAM)
        is_clone = bool((job.voice or "").startswith("clone:"))
        max_workers = 2 if is_clone else 4
        sem = asyncio.Semaphore(max_workers)

        def _synth_one(idx: int) -> Path:
            chunk = self._store.get_chunk(job.book_id, idx)
            chunk_out = tmp_chunks_dir / f"c_{idx:06d}.wav"
            synthesize_wav(
                chunk["text"],
                chunk_out,
                engine="auto",
                voice=job.voice,
                speed=job.speed,
                remote_config=remote_cfg,
                voice_sample_resolver=self._store.get_voice_sample_path,
            )
            return chunk_out

        async def _synth_limited(idx: int) -> Path:
            async with sem:
                return await asyncio.to_thread(_synth_one, idx)

        def _append_chunk(src_path: Path) -> None:
            nonlocal writer, silence_bytes
            with wave.open(str(src_path), "rb") as rf:
                ch = rf.getnchannels()
                sw = rf.getsampwidth()
                fr = rf.getframerate()
                if writer is None:
                    writer = wave.open(str(tmp_wav), "wb")
                    writer.setnchannels(ch)
                    writer.setsampwidth(sw)
                    writer.setframerate(fr)
                    silence_frames = int(fr * 0.35)
                    silence_bytes = b"\x00" * (silence_frames * ch * sw)
                else:
                    if silence_bytes:
                        writer.writeframes(silence_bytes)
                while True:
                    frames = rf.readframes(65536)
                    if not frames:
                        break
                    writer.writeframes(frames)

        pending: dict[int, asyncio.Task[Path]] = {}
        next_to_schedule = job.start_chunk
        window_size = max_workers * 2

        try:
            for idx in range(job.start_chunk, job.end_chunk + 1):
                while next_to_schedule <= job.end_chunk and len(pending) < window_size:
                    pending[next_to_schedule] = asyncio.create_task(_synth_limited(next_to_schedule))
                    next_to_schedule += 1

                chunk_wav = await pending.pop(idx)
                await asyncio.to_thread(_append_chunk, chunk_wav)
                chunk_wav.unlink(missing_ok=True)
                job.done_chunks += 1

            if writer is not None:
                writer.close()
                writer = None

            if not tmp_wav.is_file() or tmp_wav.stat().st_size == 0:
                raise RuntimeError("Export produced an empty audio file.")

            if job.output_format == "mp3" and shutil.which("ffmpeg"):
                tmp_mp3 = out_dir / f".{slug}{range_tag}_{ts}.tmp.mp3"
                try:
                    res = await asyncio.to_thread(
                        subprocess.run,
                        [
                            "ffmpeg",
                            "-y",
                            "-i",
                            str(tmp_wav),
                            "-codec:a",
                            "libmp3lame",
                            "-b:a",
                            "128k",
                            str(tmp_mp3),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=600,
                    )
                    if res.returncode != 0 or not tmp_mp3.is_file():
                        raise RuntimeError(f"ffmpeg MP3 conversion failed: {res.stderr[:200]}")
                    tmp_mp3.replace(final_path)
                finally:
                    if tmp_mp3.exists():
                        tmp_mp3.unlink(missing_ok=True)
                    tmp_wav.unlink(missing_ok=True)
            else:
                tmp_wav.replace(final_path)

            job.status = "completed"
            job.finished_at = time.time()
            job.output_filename = final_path.name
            job.size_bytes = final_path.stat().st_size
        except asyncio.CancelledError:
            for t in pending.values():
                t.cancel()
            job.status = "cancelled"
            job.finished_at = time.time()
            raise
        except Exception as exc:
            for t in pending.values():
                t.cancel()
            job.status = "failed"
            job.finished_at = time.time()
            job.error = str(exc)
            print(f"[export] Book export failed: {exc}")
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass
            shutil.rmtree(tmp_chunks_dir, ignore_errors=True)
            if tmp_wav.exists() and job.status != "completed":
                tmp_wav.unlink(missing_ok=True)
