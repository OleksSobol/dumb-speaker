"""YouTube, YouTube Music, and web media audio player with queue for Google Cast speakers."""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import re
import shutil
import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlparse

from app.speaker_manager import SpeakerManager

MediaUrlFn = Callable[[str, str], str]

_DIRECT_AUDIO_EXTS = (".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".opus", ".m3u8", ".pls")
_YTDLP_HOSTS = (
    "youtube.com",
    "youtu.be",
    "music.youtube.com",
    "soundcloud.com",
    "vimeo.com",
    "mixcloud.com",
    "bandcamp.com",
    "twitch.tv",
    "dailymotion.com",
)
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def is_ytdlp_source(source: str) -> bool:
    """Return True if source should be resolved via yt-dlp (YouTube, YT Music, search query, etc.)."""
    s = (source or "").strip()
    if not s:
        return False
    if not s.startswith(("http://", "https://")):
        return True  # Treat plain text as a YouTube search query
    parsed = urlparse(s)
    host = (parsed.hostname or "").lower()
    if any(host == h or host.endswith(f".{h}") for h in _YTDLP_HOSTS):
        return True
    path_lower = (parsed.path or "").lower()
    if path_lower.endswith(_DIRECT_AUDIO_EXTS):
        return False
    return False


@dataclass
class MediaTrack:
    id: str
    title: str
    artist: str
    webpage_url: str
    duration: float = 0.0
    thumbnail: str = ""
    source_type: str = "ytdlp"  # "ytdlp" | "local_file" | "direct_url"
    local_filename: str = ""
    media_url: str = ""
    mime_type: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "webpage_url": self.webpage_url,
            "duration": round(self.duration, 1),
            "thumbnail": self.thumbnail,
            "source_type": self.source_type,
            "seekable": bool(self.duration > 0),
        }


def _probe_audio_duration(path: Path) -> float:
    """Best-effort duration probe for local audio files (WAV built-in, ffprobe fallback)."""
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                rate = wf.getframerate()
                if rate > 0:
                    return float(wf.getnframes()) / float(rate)
        except Exception:
            pass

    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            proc = subprocess.run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            val = float((proc.stdout or "").strip())
            if val > 0:
                return val
        except Exception:
            pass

    return 0.0


def _title_from_url(url: str) -> str:
    parsed = urlparse(url)
    name = Path(unquote(parsed.path or "")).name.strip()
    if name:
        return name
    return parsed.hostname or url


def _mime_for_audio(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".m4a":
        return "audio/mp4"
    if ext == ".webm":
        return "audio/webm"
    if ext == ".opus":
        return "audio/ogg"
    if ext == ".mp3":
        return "audio/mpeg"
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "audio/mp4"


class MediaPlayer:
    """Downloads/caches audio via yt-dlp and casts tracks/queues to Google speakers."""

    def __init__(
        self,
        media_dir: Path,
        manager: SpeakerManager,
        build_media_url: MediaUrlFn,
    ) -> None:
        self._media_dir = media_dir
        self._manager = manager
        self._build_media_url = build_media_url

        self._state: str = "idle"  # idle | loading | playing | paused
        self._queue: list[MediaTrack] = []
        self._index: int = 0
        self._offset: float = 0.0
        self._started_at: Optional[float] = None
        self._device: Optional[str] = None
        self._device_name: str = ""
        self._error: Optional[str] = None
        self._task: Optional[asyncio.Task[None]] = None

    def _elapsed_seconds(self) -> float:
        elapsed = self._offset
        if self._state == "playing" and self._started_at is not None:
            elapsed = self._offset + max(0.0, time.monotonic() - self._started_at)
        track = self._current_track()
        if track and track.duration > 0:
            elapsed = min(elapsed, track.duration)
        return max(0.0, elapsed)

    def _current_track(self) -> Optional[MediaTrack]:
        if 0 <= self._index < len(self._queue):
            return self._queue[self._index]
        return None

    def status(self) -> dict[str, Any]:
        track = self._current_track()
        elapsed = self._elapsed_seconds()
        pct = (
            round((elapsed / track.duration) * 100.0, 1)
            if (track and track.duration > 0)
            else 0.0
        )
        return {
            "state": self._state,
            "index": self._index,
            "total_tracks": len(self._queue),
            "track": track.to_dict() if track else None,
            "elapsed": round(elapsed, 1),
            "progress_percent": pct,
            "device": self._device,
            "device_name": self._device_name,
            "queue": [t.to_dict() for t in self._queue],
            "error": self._error,
        }

    def _prune_yt_cache(self, keep: int = 20) -> None:
        try:
            files = sorted(
                (p for p in self._media_dir.glob("yt_*") if p.is_file() and not p.name.endswith(".part")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[keep:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def _extract_tracks_sync(
        self,
        source: str,
        include_playlist: bool = False,
        max_items: int = 200,
    ) -> list[MediaTrack]:
        import yt_dlp

        query = source.strip()
        if not query.startswith(("http://", "https://")):
            query = f"ytsearch1:{query}"
            include_playlist = False

        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": not include_playlist,
            "extract_flat": "in_playlist" if include_playlist else False,
            "playlistend": max(1, min(200, int(max_items))),
            "socket_timeout": 15,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query, download=False)

        if not info:
            raise ValueError("Could not extract any playable media from that link.")

        entries = info.get("entries") if isinstance(info, dict) else None
        raw_list = [e for e in entries if e] if entries is not None else [info]
        tracks: list[MediaTrack] = []

        for item in raw_list[:max_items]:
            vid = str(item.get("id") or hashlib.sha1(str(item.get("url") or item.get("webpage_url") or "").encode()).hexdigest()[:11])
            url = item.get("webpage_url") or item.get("url") or source
            if url and not str(url).startswith(("http://", "https://")):
                url = f"https://www.youtube.com/watch?v={vid}"
            title = str(item.get("title") or "Untitled Track").strip()
            artist = str(
                item.get("artist")
                or item.get("creator")
                or item.get("uploader")
                or item.get("channel")
                or ""
            ).strip()
            dur = float(item.get("duration") or 0.0)
            thumb = str(item.get("thumbnail") or "")
            if not thumb and isinstance(item.get("thumbnails"), list) and item["thumbnails"]:
                thumb = str(item["thumbnails"][-1].get("url") or "")
            tracks.append(
                MediaTrack(
                    id=_SAFE_ID_RE.sub("_", vid)[:32],
                    title=title,
                    artist=artist,
                    webpage_url=str(url),
                    duration=dur,
                    thumbnail=thumb,
                )
            )

        if not tracks:
            raise ValueError("No playable audio tracks found.")
        return tracks

    def _download_track_sync(self, track: MediaTrack) -> Path:
        import yt_dlp

        self._media_dir.mkdir(parents=True, exist_ok=True)
        # Reuse already-cached audio file if present
        for existing in self._media_dir.glob(f"yt_{track.id}.*"):
            if existing.is_file() and not existing.name.endswith(".part") and existing.stat().st_size > 1024:
                return existing

        outtmpl = str(self._media_dir / f"yt_{track.id}.%(ext)s")
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            # Prefer m4a/mp4 (universally supported by Google Home/Nest Cast speakers)
            "format": "bestaudio[ext=m4a]/bestaudio[ext=mp4]/bestaudio[ext=webm]/bestaudio/best",
            "outtmpl": outtmpl,
            "socket_timeout": 20,
            "retries": 2,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(track.webpage_url, download=True)
            if isinstance(info, dict):
                if not track.duration and info.get("duration"):
                    track.duration = float(info["duration"])
                if not track.artist:
                    track.artist = str(
                        info.get("artist") or info.get("uploader") or info.get("channel") or ""
                    ).strip()
                if not track.title or track.title == "Untitled Track":
                    track.title = str(info.get("title") or track.title).strip()
                prepared = ydl.prepare_filename(info)
                p = Path(prepared)
                if p.is_file() and p.stat().st_size > 0:
                    self._prune_yt_cache()
                    return p

        for candidate in self._media_dir.glob(f"yt_{track.id}.*"):
            if candidate.is_file() and not candidate.name.endswith(".part") and candidate.stat().st_size > 0:
                self._prune_yt_cache()
                return candidate

        raise RuntimeError(f"Failed to download audio for {track.title!r}.")

    async def _cancel_task(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    def active_local_filename(self) -> Optional[str]:
        track = self._current_track()
        if track and track.source_type == "local_file" and track.local_filename:
            return track.local_filename
        return None

    async def play_local_file(
        self,
        file_path: Path,
        title: Optional[str] = None,
        mime_type: Optional[str] = None,
        device: Optional[str] = None,
    ) -> dict[str, Any]:
        """Cast an uploaded local audio file with full playback controls."""
        await self._cancel_task()
        if not file_path.is_file():
            raise FileNotFoundError("Uploaded audio file not found.")
        cast = await asyncio.to_thread(self._manager.resolve, device)
        duration = await asyncio.to_thread(_probe_audio_duration, file_path)
        display_title = (title or file_path.name).strip() or "Audio File"
        mime = mime_type or _mime_for_audio(file_path)

        track = MediaTrack(
            id=_SAFE_ID_RE.sub("_", file_path.stem)[:32] or "local",
            title=display_title,
            artist="Local Audio",
            webpage_url="",
            duration=duration,
            thumbnail="",
            source_type="local_file",
            local_filename=file_path.name,
            mime_type=mime,
        )
        self._queue = [track]
        self._index = 0
        self._offset = 0.0
        self._started_at = None
        self._device = device or str(cast.uuid)
        self._device_name = cast.cast_info.friendly_name.strip()
        self._error = None
        self._state = "loading"

        self._task = asyncio.create_task(self._playback_loop())
        return self.status()

    async def play_direct_url(
        self,
        url: str,
        title: Optional[str] = None,
        mime_type: Optional[str] = None,
        device: Optional[str] = None,
    ) -> dict[str, Any]:
        """Cast a direct audio URL or radio stream with playback controls."""
        await self._cancel_task()
        clean_url = (url or "").strip()
        if not clean_url:
            raise ValueError("Stream URL cannot be empty.")
        cast = await asyncio.to_thread(self._manager.resolve, device)
        mime = mime_type
        if not mime:
            mime, _ = mimetypes.guess_type(clean_url)
        mime = mime or "audio/mpeg"

        parsed = urlparse(clean_url)
        display_title = (title or _title_from_url(clean_url)).strip() or "Audio Stream"
        artist = parsed.hostname or "Audio Stream"

        track = MediaTrack(
            id=hashlib.sha1(clean_url.encode()).hexdigest()[:12],
            title=display_title,
            artist=artist,
            webpage_url=clean_url,
            duration=0.0,
            thumbnail="",
            source_type="direct_url",
            media_url=clean_url,
            mime_type=mime,
        )
        self._queue = [track]
        self._index = 0
        self._offset = 0.0
        self._started_at = None
        self._device = device or str(cast.uuid)
        self._device_name = cast.cast_info.friendly_name.strip()
        self._error = None
        self._state = "loading"

        self._task = asyncio.create_task(self._playback_loop())
        return self.status()

    async def seek(
        self,
        position: float,
        device: Optional[str] = None,
    ) -> dict[str, Any]:
        """Seek within the current media track."""
        track = self._current_track()
        if not track:
            raise ValueError("No media track loaded.")
        was_paused = self._state == "paused"
        target = max(0.0, float(position))
        if track.duration > 0:
            target = min(target, max(0.0, track.duration - 1.0))

        await self._cancel_task()
        if device:
            cast = await asyncio.to_thread(self._manager.resolve, device)
            self._device = device
            self._device_name = cast.cast_info.friendly_name.strip()

        self._offset = target
        self._started_at = None
        self._error = None

        if was_paused:
            self._state = "paused"
            return self.status()

        self._state = "loading"
        self._task = asyncio.create_task(self._playback_loop())
        return self.status()

    async def play_source(
        self,
        source: str,
        device: Optional[str] = None,
        include_playlist: bool = False,
        max_items: int = 200,
    ) -> dict[str, Any]:
        """Extract track(s) from YouTube/YT Music/etc. and cast to the speaker."""
        await self._cancel_task()
        cast = await asyncio.to_thread(self._manager.resolve, device)
        tracks = await asyncio.to_thread(
            self._extract_tracks_sync,
            source,
            include_playlist,
            max_items,
        )

        self._queue = tracks
        self._index = 0
        self._offset = 0.0
        self._started_at = None
        self._device = device or str(cast.uuid)
        self._device_name = cast.cast_info.friendly_name.strip()
        self._error = None
        self._state = "loading"

        self._task = asyncio.create_task(self._playback_loop())
        return self.status()

    async def pause(self) -> dict[str, Any]:
        saved_offset = self._elapsed_seconds()
        await self._cancel_task()
        self._offset = saved_offset
        self._started_at = None
        if self._device is not None:
            try:
                await asyncio.to_thread(self._manager.stop, self._device)
            except Exception:
                pass
        if self._queue and self._index >= len(self._queue):
            self._index = len(self._queue) - 1
        self._state = "paused" if self._current_track() else "idle"
        return self.status()

    async def resume(self, device: Optional[str] = None) -> dict[str, Any]:
        if not self._current_track():
            raise ValueError("No media track loaded to resume.")
        await self._cancel_task()
        if device:
            cast = await asyncio.to_thread(self._manager.resolve, device)
            self._device = device
            self._device_name = cast.cast_info.friendly_name.strip()
        self._error = None
        self._state = "loading"
        self._task = asyncio.create_task(self._playback_loop())
        return self.status()

    async def jump_to(self, index: int, device: Optional[str] = None) -> dict[str, Any]:
        if not self._queue:
            raise ValueError("Queue is empty.")
        clamped = max(0, min(len(self._queue) - 1, int(index)))
        await self._cancel_task()
        if device:
            cast = await asyncio.to_thread(self._manager.resolve, device)
            self._device = device
            self._device_name = cast.cast_info.friendly_name.strip()
        self._index = clamped
        self._offset = 0.0
        self._started_at = None
        self._error = None
        self._state = "loading"
        self._task = asyncio.create_task(self._playback_loop())
        return self.status()

    async def stop(self, stop_speaker: bool = True) -> dict[str, Any]:
        await self._cancel_task()
        if stop_speaker and self._device is not None:
            try:
                await asyncio.to_thread(self._manager.stop, self._device)
            except Exception:
                pass
        self._state = "idle"
        self._offset = 0.0
        self._started_at = None
        self._error = None
        return self.status()

    async def _playback_loop(self) -> None:
        prefetch_task: Optional[asyncio.Task[Any]] = None
        try:
            while 0 <= self._index < len(self._queue):
                track = self._queue[self._index]
                self._state = "loading"

                cast = await asyncio.to_thread(self._manager.resolve, self._device)

                if track.source_type == "local_file":
                    audio_path = self._media_dir / track.local_filename
                    if not audio_path.is_file():
                        raise FileNotFoundError(f"Audio file {track.local_filename!r} is no longer available.")
                    url = self._build_media_url(cast.cast_info.host, audio_path.name)
                    mime = track.mime_type or _mime_for_audio(audio_path)
                elif track.source_type == "direct_url":
                    url = track.media_url or track.webpage_url
                    mime = track.mime_type or mimetypes.guess_type(url)[0] or "audio/mpeg"
                else:
                    audio_path = await asyncio.to_thread(self._download_track_sync, track)

                    # Prefetch next track in queue
                    if self._index + 1 < len(self._queue):
                        next_track = self._queue[self._index + 1]
                        if next_track.source_type == "ytdlp":
                            prefetch_task = asyncio.create_task(
                                asyncio.to_thread(self._download_track_sync, next_track)
                            )

                    url = self._build_media_url(cast.cast_info.host, audio_path.name)
                    mime = _mime_for_audio(audio_path)

                start_offset = self._offset
                if track.duration > 0:
                    tail_margin = min(2.0, track.duration * 0.2)
                    if start_offset >= max(0.0, track.duration - tail_margin):
                        start_offset = 0.0
                        self._offset = 0.0

                seek_pos = start_offset if (track.duration > 0 and start_offset >= 0.5) else None

                await asyncio.to_thread(
                    self._manager.play_media,
                    self._device,
                    url,
                    mime,
                    seek_pos,
                )

                self._state = "playing"
                self._started_at = time.monotonic()

                started_at = time.monotonic()
                seen_playing = False
                idle_streak = 0

                while True:
                    await asyncio.sleep(0.6)
                    elapsed = time.monotonic() - started_at
                    mc = cast.media_controller
                    mc_status = mc.status if mc else None
                    pstate = mc_status.player_state if mc_status else "UNKNOWN"
                    idle_reason = getattr(mc_status, "idle_reason", None) if mc_status else None

                    # Discover duration from Cast metadata if not probed locally
                    if (
                        track.duration <= 0
                        and mc_status is not None
                        and getattr(mc_status, "duration", None)
                        and float(mc_status.duration) > 0
                    ):
                        track.duration = float(mc_status.duration)

                    if pstate == "PLAYING":
                        seen_playing = True
                        idle_streak = 0
                    elif pstate == "BUFFERING":
                        idle_streak = 0
                    elif pstate == "PAUSED":
                        self._offset = self._elapsed_seconds()
                        self._started_at = None
                        self._state = "paused"
                        return
                    elif pstate == "IDLE":
                        idle_streak += 1
                        if idle_reason == "FINISHED":
                            break
                        if idle_reason == "ERROR":
                            self._error = "Speaker failed to play this audio."
                            self._offset = self._elapsed_seconds()
                            self._started_at = None
                            self._state = "paused"
                            return
                        if seen_playing:
                            if idle_reason in ("CANCELLED", "INTERRUPTED"):
                                self._offset = self._elapsed_seconds()
                                self._started_at = None
                                self._state = "paused"
                                return
                            if idle_streak >= 5:
                                if track.duration > 0 and self._elapsed_seconds() < max(0.0, track.duration - 15.0):
                                    self._offset = self._elapsed_seconds()
                                    self._started_at = None
                                    self._state = "paused"
                                    return
                                break
                        elif elapsed >= 30.0 and idle_streak >= 5:
                            # Cast did not transition to PLAYING/BUFFERING within 30s; keep track paused instead of dropping it
                            self._offset = start_offset
                            self._started_at = None
                            self._state = "paused"
                            return
                    else:
                        idle_streak = 0

                    if track.duration > 0:
                        remaining = max(5.0, track.duration - start_offset)
                        if elapsed >= remaining + 15.0:
                            break

                if prefetch_task is not None:
                    try:
                        await prefetch_task
                    except Exception:
                        pass
                    prefetch_task = None

                self._index += 1
                self._offset = 0.0
                self._started_at = None

            self._state = "idle"
        except asyncio.CancelledError:
            if prefetch_task is not None and not prefetch_task.done():
                prefetch_task.cancel()
            raise
        except Exception as exc:
            self._error = str(exc)
            self._state = "paused" if self._current_track() else "idle"
            print(f"[media] Playback error: {exc}")
