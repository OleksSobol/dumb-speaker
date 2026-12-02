"""Audiobook TTS playback service with chunk prefetching and persistent resume memory."""

from __future__ import annotations

import asyncio
import hashlib
import time
import wave
from pathlib import Path
from typing import Any, Callable, Optional

from app.library_store import LibraryStore
from app.speaker_manager import SpeakerManager
from app.tts import _fix_streaming_wav_header, synthesize_wav

BookAudioUrlFn = Callable[[str, str, str], str]


def _wav_duration_seconds(wav_path: Path) -> float:
    try:
        file_size = wav_path.stat().st_size
        with wave.open(str(wav_path), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            channels = wf.getnchannels() or 1
            sampwidth = wf.getsampwidth() or 2
            if rate > 0:
                frame_bytes = channels * sampwidth
                max_frames = max(0, file_size - 44) // frame_bytes
                # Streaming WAVs (e.g. XTTS/ffmpeg) often write 0x7FFFFFFF as nframes
                if frames <= 0 or (max_frames > 0 and frames > max_frames + rate):
                    frames = max_frames
                if frames > 0:
                    return frames / float(rate)
    except Exception:
        pass
    return 10.0


class AudiobookPlayer:
    """Streams synthesized ebook chunks to a Google Cast speaker with stop/pause memory."""

    def __init__(
        self,
        store: LibraryStore,
        manager: SpeakerManager,
        build_book_audio_url: BookAudioUrlFn,
    ) -> None:
        self._store = store
        self._manager = manager
        self._build_book_audio_url = build_book_audio_url

        self._state: str = "idle"  # idle | synthesizing | playing | paused
        self._book_id: Optional[str] = None
        self._book_title: str = ""
        self._chunk_index: int = 0
        self._total_chunks: int = 0
        self._chapter_title: str = ""
        self._chunk_text: str = ""
        self._device: Optional[str] = None
        self._device_name: str = ""
        self._voice: Optional[str] = None
        self._speed: float = 1.0
        self._chunk_duration: float = 0.0
        self._chunk_offset: float = 0.0
        self._pending_offset_ratio: Optional[float] = None
        self._chunk_started_at: Optional[float] = None
        self._error: Optional[str] = None
        self._task: Optional[asyncio.Task[None]] = None

    def _current_elapsed_seconds(self) -> float:
        elapsed = self._chunk_offset
        if self._state == "playing" and self._chunk_started_at is not None:
            elapsed = self._chunk_offset + max(0.0, time.monotonic() - self._chunk_started_at)
        if self._chunk_duration > 0:
            elapsed = min(elapsed, self._chunk_duration)
        return max(0.0, elapsed)

    def status(self) -> dict[str, Any]:
        progress_percent = (
            round((self._chunk_index / self._total_chunks) * 100.0, 1)
            if self._total_chunks > 0
            else 0.0
        )
        chunk_elapsed = self._current_elapsed_seconds()
        return {
            "state": self._state,
            "book_id": self._book_id,
            "book_title": self._book_title,
            "chunk_index": self._chunk_index,
            "total_chunks": self._total_chunks,
            "progress_percent": progress_percent,
            "chapter_title": self._chapter_title,
            "chunk_text": self._chunk_text,
            "chunk_duration": round(self._chunk_duration, 2),
            "chunk_elapsed": round(chunk_elapsed, 2),
            "device": self._device,
            "device_name": self._device_name,
            "voice": self._voice,
            "speed": self._speed,
            "error": self._error,
        }

    def _chunk_cache_name(
        self,
        chunk_index: int,
        voice: Optional[str],
        speed: float,
        remote_cfg: Optional[dict[str, Any]] = None,
    ) -> str:
        cfg = remote_cfg or {}
        remote_sig = ""
        if (voice or "").startswith(("remote:", "clone:")) or (
            (not voice or voice == "auto") and cfg.get("enabled") and cfg.get("use_as_default")
        ):
            remote_sig = f"|{cfg.get('provider')}|{cfg.get('base_url')}|{cfg.get('model')}|{cfg.get('voice')}"
        key = f"{voice or 'auto'}|{speed:.2f}{remote_sig}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
        return f"chunk_{chunk_index:05d}_{digest}.wav"

    def _prune_book_cache(self, cache_dir: Path, keep_recent: int = 16) -> None:
        try:
            files = sorted(
                (p for p in cache_dir.glob("chunk_*.wav") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[keep_recent:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def synthesize_chunk_sync(
        self,
        book_id: str,
        chunk_index: int,
        voice: Optional[str] = None,
        speed: float = 1.0,
    ) -> tuple[Path, float]:
        """Synthesize (or reuse cached) WAV for a single book chunk."""
        chunk = self._store.get_chunk(book_id, chunk_index)
        cache_dir = self._store.audio_cache_dir(book_id)
        remote_cfg = self._store.get_tts_settings()
        filename = self._chunk_cache_name(chunk_index, voice, speed, remote_cfg=remote_cfg)
        wav_path = cache_dir / filename

        if not wav_path.is_file() or wav_path.stat().st_size == 0:
            tmp_path = cache_dir / f".{filename}.{int(time.time() * 1000)}.tmp"
            try:
                synthesize_wav(
                    chunk["text"],
                    tmp_path,
                    engine="auto",
                    voice=voice,
                    speed=speed,
                    remote_config=remote_cfg,
                    voice_sample_resolver=self._store.get_voice_sample_path,
                )
                tmp_path.replace(wav_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
            self._prune_book_cache(cache_dir)
        else:
            # Ensure previously cached streaming WAVs have valid headers for Cast seeking
            try:
                raw = wav_path.read_bytes()
                patched = _fix_streaming_wav_header(raw)
                if patched != raw:
                    wav_path.write_bytes(patched)
            except OSError:
                pass

        return wav_path, _wav_duration_seconds(wav_path)

    async def _cancel_task(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def start(
        self,
        book_id: str,
        chunk_index: Optional[int] = None,
        device: Optional[str] = None,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        offset_seconds: Optional[float] = None,
        offset_ratio: Optional[float] = None,
    ) -> dict[str, Any]:
        """Start or resume playing a book on a Google Cast speaker."""
        await self._cancel_task()

        book = self._store.get_book(book_id)
        if book["total_chunks"] <= 0:
            raise ValueError("Book has no readable text chunks.")

        # Verify speaker is reachable before starting the background loop
        cast = await asyncio.to_thread(self._manager.resolve, device)

        start_idx = (
            max(0, min(book["total_chunks"] - 1, int(chunk_index)))
            if chunk_index is not None
            else (0 if book["status"] == "completed" else int(book["current_chunk"]))
        )
        chosen_voice = voice if voice is not None else book["voice"]
        if chosen_voice == "auto":
            chosen_voice = None
        chosen_speed = (
            max(0.5, min(2.0, float(speed)))
            if speed is not None
            else float(book["speed"] or 1.0)
        )

        if offset_ratio is not None:
            start_offset = 0.0
            self._pending_offset_ratio = max(0.0, min(0.98, float(offset_ratio)))
        elif offset_seconds is not None:
            start_offset = max(0.0, float(offset_seconds))
            self._pending_offset_ratio = None
        elif start_idx == int(book["current_chunk"]) and book["status"] != "completed":
            start_offset = max(0.0, float(book.get("current_offset") or 0.0))
            self._pending_offset_ratio = None
        else:
            start_offset = 0.0
            self._pending_offset_ratio = None

        chunk = self._store.get_chunk(book_id, start_idx)
        self._store.update_progress(
            book_id,
            start_idx,
            status="in_progress",
            voice=chosen_voice or "",
            speed=chosen_speed,
            touch_listened=True,
            current_offset=start_offset,
        )

        self._book_id = book_id
        self._book_title = book["title"]
        self._chunk_index = start_idx
        self._total_chunks = book["total_chunks"]
        self._chapter_title = chunk["chapter_title"]
        self._chunk_text = chunk["text"]
        self._chunk_offset = start_offset
        self._chunk_started_at = None
        self._device = device or str(cast.uuid)
        self._device_name = cast.cast_info.friendly_name.strip()
        self._voice = chosen_voice
        self._speed = chosen_speed
        self._error = None
        self._state = "synthesizing"

        self._task = asyncio.create_task(self._playback_loop())
        return self.status()

    async def pause(self) -> dict[str, Any]:
        """Pause playback and save the exact current chunk and second offset."""
        saved_offset = self._current_elapsed_seconds()
        await self._cancel_task()
        self._chunk_offset = saved_offset
        self._chunk_started_at = None
        if self._book_id is not None:
            try:
                self._store.update_progress(
                    self._book_id,
                    self._chunk_index,
                    status="in_progress",
                    touch_listened=True,
                    current_offset=saved_offset,
                )
            except Exception:
                pass
        if self._device is not None:
            try:
                await asyncio.to_thread(self._manager.stop, self._device)
            except Exception:
                pass
        if self._book_id is not None:
            self._state = "paused"
        else:
            self._state = "idle"
        return self.status()

    async def resume(self, device: Optional[str] = None) -> dict[str, Any]:
        """Resume the currently paused book from its saved position."""
        if not self._book_id:
            raise ValueError("No audiobook is currently loaded to resume.")
        return await self.start(
            book_id=self._book_id,
            chunk_index=self._chunk_index,
            device=device or self._device,
            voice=self._voice,
            speed=self._speed,
            offset_seconds=self._chunk_offset,
        )

    async def stop(self, stop_speaker: bool = True) -> dict[str, Any]:
        """Stop audiobook playback and persist current position."""
        saved_offset = self._current_elapsed_seconds()
        await self._cancel_task()
        if self._book_id is not None:
            try:
                self._store.update_progress(
                    self._book_id,
                    self._chunk_index,
                    touch_listened=True,
                    current_offset=saved_offset,
                )
            except Exception:
                pass
        if stop_speaker and self._device is not None:
            try:
                await asyncio.to_thread(self._manager.stop, self._device)
            except Exception:
                pass
        self._state = "idle"
        self._chunk_started_at = None
        self._chunk_offset = saved_offset
        self._chunk_duration = 0.0
        self._error = None
        return self.status()

    async def seek(
        self,
        book_id: str,
        chunk_index: int,
        device: Optional[str] = None,
        autoplay: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Jump to a specific chunk and optionally continue playing from there."""
        book = self._store.get_book(book_id)
        clamped = max(0, min(max(0, book["total_chunks"] - 1), int(chunk_index)))
        chunk = self._store.get_chunk(book_id, clamped)
        self._store.update_progress(book_id, clamped, status="in_progress", touch_listened=True)

        was_playing_this = self._book_id == book_id and self._state in ("playing", "synthesizing")
        should_play = was_playing_this if autoplay is None else autoplay

        if should_play:
            return await self.start(
                book_id=book_id,
                chunk_index=clamped,
                device=device or self._device,
                voice=self._voice if self._book_id == book_id else book["voice"],
                speed=self._speed if self._book_id == book_id else book["speed"],
            )

        if self._book_id == book_id:
            self._chunk_index = clamped
            self._chapter_title = chunk["chapter_title"]
            self._chunk_text = chunk["text"]
        return self.status()

    async def _playback_loop(self) -> None:
        prefetch_task: Optional[asyncio.Task[Any]] = None
        try:
            while self._book_id is not None and self._chunk_index < self._total_chunks:
                book_id = self._book_id
                idx = self._chunk_index
                chunk = self._store.get_chunk(book_id, idx)
                self._chapter_title = chunk["chapter_title"]
                self._chunk_text = chunk["text"]
                self._state = "synthesizing"

                wav_path, duration = await asyncio.to_thread(
                    self.synthesize_chunk_sync,
                    book_id,
                    idx,
                    self._voice,
                    self._speed,
                )

                # Prefetch the next chunk while this one plays
                if idx + 1 < self._total_chunks:
                    prefetch_task = asyncio.create_task(
                        asyncio.to_thread(
                            self.synthesize_chunk_sync,
                            book_id,
                            idx + 1,
                            self._voice,
                            self._speed,
                        )
                    )

                if self._pending_offset_ratio is not None:
                    self._chunk_offset = round(self._pending_offset_ratio * duration, 2)
                    self._pending_offset_ratio = None
                start_offset = self._chunk_offset
                if start_offset >= max(0.0, duration - 1.0):
                    start_offset = 0.0
                    self._chunk_offset = 0.0

                cast = await asyncio.to_thread(self._manager.resolve, self._device)
                url = self._build_book_audio_url(cast.cast_info.host, book_id, wav_path.name)
                await asyncio.to_thread(
                    self._manager.play_media,
                    self._device,
                    url,
                    "audio/wav",
                    start_offset if start_offset >= 0.5 else None,
                )

                self._state = "playing"
                self._chunk_duration = duration
                self._chunk_started_at = time.monotonic()
                self._store.update_progress(
                    book_id,
                    idx,
                    status="in_progress",
                    touch_listened=True,
                    current_offset=start_offset,
                )

                # Wait until the Cast speaker finishes this chunk
                started_at = time.monotonic()
                seen_playing = False
                remaining_dur = max(1.0, duration - start_offset)
                max_wait = max(3.0, remaining_dur + 6.0)
                min_idle_after = min(1.5, remaining_dur * 0.5)

                while True:
                    await asyncio.sleep(0.4)
                    elapsed = time.monotonic() - started_at
                    mc = cast.media_controller
                    pstate = mc.status.player_state if (mc and mc.status) else "UNKNOWN"

                    if pstate == "PLAYING":
                        seen_playing = True
                    elif pstate == "PAUSED":
                        # Speaker was paused externally (e.g. voice or touch on Nest)
                        self._chunk_offset = self._current_elapsed_seconds()
                        self._chunk_started_at = None
                        self._store.update_progress(
                            book_id,
                            idx,
                            status="in_progress",
                            touch_listened=True,
                            current_offset=self._chunk_offset,
                        )
                        self._state = "paused"
                        return
                    elif pstate == "IDLE" and (seen_playing or elapsed >= min_idle_after):
                        break

                    if elapsed >= max_wait:
                        break

                if prefetch_task is not None:
                    try:
                        await prefetch_task
                    except Exception:
                        pass
                    prefetch_task = None

                next_idx = idx + 1
                if next_idx >= self._total_chunks:
                    self._store.mark_completed(book_id)
                    self._chunk_offset = 0.0
                    self._chunk_started_at = None
                    self._state = "idle"
                    return

                self._chunk_index = next_idx
                self._chunk_offset = 0.0
                self._chunk_started_at = None
                self._store.update_progress(
                    book_id,
                    next_idx,
                    status="in_progress",
                    touch_listened=True,
                    current_offset=0.0,
                )
        except asyncio.CancelledError:
            if prefetch_task is not None and not prefetch_task.done():
                prefetch_task.cancel()
            raise
        except Exception as exc:
            self._error = str(exc)
            self._state = "paused"
            print(f"[audiobook] Playback error: {exc}")
