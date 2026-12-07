"""FastAPI daemon and local Web UI for dumb-speaker."""

from __future__ import annotations

import asyncio
import contextlib
import mimetypes
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from app.audiobook_player import AudiobookPlayer
from app.book_exporter import BookExportManager
from app.ebook_parser import SUPPORTED_EXTENSIONS, parse_ebook
from app.library_store import DEFAULT_PROFILE_ID, LibraryStore
from app.media_player import MediaPlayer, is_ytdlp_source
from app.pomodoro import PomodoroTimer
from app.speaker_manager import SpeakerManager, get_lan_ip_for_target
from app.tts import (
    fetch_remote_tts_voices,
    list_piper_voice_details,
    list_piper_voices,
    synthesize_wav,
    test_remote_tts_connection,
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
MEDIA_DIR = BASE_DIR / "media"
DATA_DIR = Path(os.environ.get("DUMB_SPEAKER_DATA_DIR", str(BASE_DIR / "data")))
DEFAULT_PORT = int(os.environ.get("DUMB_SPEAKER_PORT", "8765"))

manager = SpeakerManager()
library = LibraryStore(DATA_DIR)


def _cleanup_old_media(max_age_seconds: int = 3600) -> None:
    if not MEDIA_DIR.is_dir():
        return
    active_name = media_player.active_local_filename() if "media_player" in globals() else None
    cutoff = time.time() - max_age_seconds
    for item in MEDIA_DIR.iterdir():
        if active_name and item.name == active_name:
            continue
        if item.is_file() and item.stat().st_mtime < cutoff:
            try:
                item.unlink()
            except OSError:
                pass


def _build_media_url(
    target_ip: str,
    filename: str,
    request: Optional[Request] = None,
) -> str:
    public_url = os.environ.get("DUMB_SPEAKER_PUBLIC_URL", "").strip().rstrip("/")
    if public_url:
        return f"{public_url}/audio/{filename}"
    lan_ip = get_lan_ip_for_target(target_ip)
    port = (request.url.port if request is not None else None) or DEFAULT_PORT
    return f"http://{lan_ip}:{port}/audio/{filename}"


def _build_book_audio_url(target_ip: str, book_id: str, filename: str) -> str:
    public_url = os.environ.get("DUMB_SPEAKER_PUBLIC_URL", "").strip().rstrip("/")
    if public_url:
        return f"{public_url}/book-audio/{book_id}/{filename}"
    lan_ip = get_lan_ip_for_target(target_ip)
    return f"http://{lan_ip}:{DEFAULT_PORT}/book-audio/{book_id}/{filename}"


def _speak_sync(
    text: str,
    device: Optional[str] = None,
    engine: str = "auto",
    voice: Optional[str] = None,
    request: Optional[Request] = None,
) -> dict:
    _cleanup_old_media()
    cast = manager.resolve(device)
    filename = f"tts_{uuid.uuid4().hex[:12]}.wav"
    wav_path = MEDIA_DIR / filename
    engine_used = synthesize_wav(
        text,
        wav_path,
        engine=engine,
        voice=voice,
        remote_config=library.get_tts_settings(),
        voice_sample_resolver=library.get_voice_sample_path,
    )
    url = _build_media_url(cast.cast_info.host, filename, request=request)
    device_info = manager.play_media(device, url, content_type="audio/wav")
    return {"ok": True, "engine": engine_used, "device": device_info, "url": url}


async def _speak_async(
    text: str,
    device: Optional[str] = None,
    voice: Optional[str] = None,
) -> dict:
    return await asyncio.to_thread(_speak_sync, text, device, "auto", voice, None)


async def _announce_pomodoro(
    text: str,
    device: Optional[str] = None,
    voice: Optional[str] = None,
) -> None:
    await _speak_async(text, device=device, voice=voice)


pomodoro = PomodoroTimer(_announce_pomodoro)
audiobook_player = AudiobookPlayer(library, manager, _build_book_audio_url)
book_exporter = BookExportManager(library, audiobook_player)
media_player = MediaPlayer(
    MEDIA_DIR,
    manager,
    lambda target_ip, filename: _build_media_url(target_ip, filename, request=None),
)


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        await asyncio.to_thread(manager.refresh, 4.0)
    except Exception as exc:
        print(f"Initial speaker discovery failed: {exc}")
    yield
    await book_exporter.shutdown()
    await media_player.stop(stop_speaker=False)
    await audiobook_player.stop(stop_speaker=False)
    await pomodoro.stop()
    await asyncio.to_thread(manager.close)


app = FastAPI(title="Dumb Speaker", lifespan=lifespan)


class SayRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    device: Optional[str] = None
    engine: str = "auto"
    voice: Optional[str] = None


class PlayRequest(BaseModel):
    url: str = Field(..., min_length=1)
    device: Optional[str] = None
    content_type: Optional[str] = None


class VolumeRequest(BaseModel):
    level: int = Field(..., ge=0, le=100)
    device: Optional[str] = None


class MuteRequest(BaseModel):
    muted: bool
    device: Optional[str] = None


class DeviceRequest(BaseModel):
    device: Optional[str] = None


class PomodoroStartRequest(BaseModel):
    work_minutes: int = Field(25, ge=1, le=180)
    break_minutes: int = Field(5, ge=1, le=60)
    cycles: int = Field(4, ge=1, le=12)
    device: Optional[str] = None
    voice: Optional[str] = None
    lang: str = "uk"


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, (ValueError, FileNotFoundError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


@app.get("/health")
def health() -> dict:
    return {
        "ok": True,
        "devices": len(manager.list_devices()),
        "pomodoro_state": pomodoro.status()["state"],
    }


@app.get("/", response_class=HTMLResponse)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/devices")
def get_devices() -> dict:
    return {"devices": manager.list_devices()}


@app.post("/api/discover")
def discover_devices() -> dict:
    try:
        return {"devices": manager.refresh(timeout=4.0)}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/voices")
def get_voices() -> dict:
    engines = ["auto", "piper", "remote", "sapi"] if sys.platform == "win32" else ["auto", "piper", "remote"]
    voices = list(list_piper_voice_details())

    for sample in library.list_voice_samples():
        voices.append(
            {
                "id": f"clone:{sample['id']}",
                "lang": "clone",
                "label": f"Cloned Voice — {sample['name']}",
            }
        )

    tts_cfg = library.get_tts_settings()
    remote_voices: list[dict[str, str]] = []
    if tts_cfg.get("enabled") and tts_cfg.get("base_url"):
        remote_voices = fetch_remote_tts_voices(
            str(tts_cfg["base_url"]),
            api_key=str(tts_cfg.get("api_key") or ""),
            timeout=2.0,
        )
        if not remote_voices and tts_cfg.get("voice"):
            v = str(tts_cfg["voice"])
            remote_voices = [{"id": f"remote:{v}", "lang": "ai", "label": f"Local AI — {v}"}]
        voices.extend(remote_voices)

    return {
        "piper": list_piper_voices(),
        "voices": voices,
        "remote_voices": remote_voices,
        "engines": engines,
    }


@app.get("/audio/{filename}")
def serve_audio(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    file_path = MEDIA_DIR / safe_name
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Audio file not found.")
    mime, _ = mimetypes.guess_type(str(file_path))
    return FileResponse(file_path, media_type=mime or "application/octet-stream")


@app.post("/api/say")
def say(req: SayRequest, request: Request) -> dict:
    try:
        return _speak_sync(
            req.text,
            device=req.device,
            engine=req.engine,
            voice=req.voice,
            request=request,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/pomodoro")
def get_pomodoro() -> dict:
    return pomodoro.status()


@app.post("/api/pomodoro/start")
async def start_pomodoro(req: PomodoroStartRequest) -> dict:
    try:
        return await pomodoro.start(
            work_minutes=req.work_minutes,
            break_minutes=req.break_minutes,
            cycles=req.cycles,
            device=req.device,
            voice=req.voice,
            lang=req.lang,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/pomodoro/pause")
async def pause_pomodoro() -> dict:
    return await pomodoro.toggle_pause()


@app.post("/api/pomodoro/stop")
async def stop_pomodoro() -> dict:
    return await pomodoro.stop()


@app.post("/api/play")
async def play(req: PlayRequest) -> dict:
    try:
        if audiobook_player.status().get("state") in ("playing", "synthesizing"):
            await audiobook_player.pause()
        if is_ytdlp_source(req.url):
            st = await media_player.play_source(req.url, device=req.device, include_playlist=False)
            return {"ok": True, "media": st, "device": {"name": st.get("device_name", "speaker")}}
        st = await media_player.play_direct_url(
            req.url,
            mime_type=req.content_type,
            device=req.device,
        )
        return {"ok": True, "media": st, "device": {"name": st.get("device_name", "speaker")}}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/upload")
async def upload_and_play(
    request: Request,
    file: UploadFile = File(...),
    device: Optional[str] = Form(None),
) -> dict:
    try:
        _cleanup_old_media()
        if audiobook_player.status().get("state") in ("playing", "synthesizing"):
            await audiobook_player.pause()
        orig_name = Path(file.filename or "audio.mp3").name
        ext = Path(orig_name).suffix or ".mp3"
        filename = f"upload_{uuid.uuid4().hex[:12]}{ext}"
        dest = MEDIA_DIR / filename
        content = await file.read()
        if not content:
            raise ValueError("Uploaded file is empty.")
        dest.write_bytes(content)

        mime = file.content_type
        if not mime or mime == "application/octet-stream":
            mime, _ = mimetypes.guess_type(str(dest))
        st = await media_player.play_local_file(
            dest,
            title=orig_name,
            mime_type=mime or "audio/mpeg",
            device=device,
        )
        cast = await asyncio.to_thread(manager.resolve, device)
        url = _build_media_url(cast.cast_info.host, filename, request=request)
        return {
            "ok": True,
            "media": st,
            "device": {"name": st.get("device_name", "speaker")},
            "url": url,
        }
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/volume")
def set_volume(req: VolumeRequest) -> dict:
    try:
        return {"ok": True, "device": manager.set_volume(req.device, req.level)}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/mute")
def set_mute(req: MuteRequest) -> dict:
    try:
        return {"ok": True, "device": manager.set_muted(req.device, req.muted)}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/stop")
async def stop(req: DeviceRequest) -> dict:
    try:
        await media_player.stop(stop_speaker=False)
        await audiobook_player.stop(stop_speaker=False)
        return {"ok": True, "device": await asyncio.to_thread(manager.stop, req.device)}
    except Exception as exc:
        raise _handle_error(exc) from exc


# ---- Local Profiles / Accounts (no password) ----


class ProfileCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    default_voice: Optional[str] = None
    default_speed: float = Field(1.0, ge=0.5, le=2.0)


class ProfileUpdateRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=60)
    default_voice: Optional[str] = None
    default_speed: Optional[float] = Field(None, ge=0.5, le=2.0)
    clear_voice: bool = False


class BookProgressRequest(BaseModel):
    current_chunk: int = Field(..., ge=0)
    current_offset: Optional[float] = Field(None, ge=0.0)
    status: Optional[str] = None
    voice: Optional[str] = None
    speed: Optional[float] = Field(None, ge=0.5, le=2.0)


class BookmarkCreateRequest(BaseModel):
    chunk_index: int = Field(..., ge=0)
    label: str = Field("", max_length=120)


class AudiobookPlayRequest(BaseModel):
    book_id: str = Field(..., min_length=1)
    chunk_index: Optional[int] = Field(None, ge=0)
    offset_seconds: Optional[float] = Field(None, ge=0.0)
    offset_ratio: Optional[float] = Field(None, ge=0.0, le=1.0)
    device: Optional[str] = None
    voice: Optional[str] = None
    speed: Optional[float] = Field(None, ge=0.5, le=2.0)


class AudiobookSeekRequest(BaseModel):
    book_id: str = Field(..., min_length=1)
    chunk_index: int = Field(..., ge=0)
    device: Optional[str] = None
    autoplay: Optional[bool] = None


@app.get("/api/profiles")
def list_profiles() -> dict:
    return {"profiles": library.list_profiles()}


@app.post("/api/profiles")
def create_profile(req: ProfileCreateRequest) -> dict:
    try:
        profile = library.create_profile(
            name=req.name,
            default_voice=req.default_voice,
            default_speed=req.default_speed,
        )
        return {"ok": True, "profile": profile}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.patch("/api/profiles/{profile_id}")
def update_profile(profile_id: str, req: ProfileUpdateRequest) -> dict:
    try:
        profile = library.update_profile(
            profile_id=profile_id,
            name=req.name,
            default_voice=req.default_voice,
            default_speed=req.default_speed,
            clear_voice=req.clear_voice,
        )
        return {"ok": True, "profile": profile}
    except Exception as exc:
        raise _handle_error(exc) from exc


# ---- Books & Library ----


@app.get("/api/books")
def list_books(
    profile_id: str = DEFAULT_PROFILE_ID,
    status: Optional[str] = None,
) -> dict:
    try:
        return {
            "profile": library.get_profile(profile_id),
            "books": library.list_books(profile_id=profile_id, status=status),
            "supported_formats": sorted(SUPPORTED_EXTENSIONS),
        }
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/books/upload")
async def upload_book(
    file: UploadFile = File(...),
    profile_id: str = Form(DEFAULT_PROFILE_ID),
    title: Optional[str] = Form(None),
    voice: Optional[str] = Form(None),
    speed: Optional[float] = Form(None),
) -> dict:
    try:
        raw = await file.read()
        filename = file.filename or "book.txt"
        parsed = await asyncio.to_thread(parse_ebook, filename, raw)
        chosen_voice = None if (not voice or voice == "auto") else voice
        book = library.add_book(
            profile_id=profile_id,
            filename=filename,
            parsed=parsed,
            title_override=title,
            voice=chosen_voice,
            speed=speed,
        )
        return {"ok": True, "book": book}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/books/{book_id}")
def get_book(book_id: str) -> dict:
    try:
        return {"book": library.get_book(book_id)}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/books/{book_id}/chunks")
def get_book_chunks(book_id: str, start: int = 0, limit: int = 25) -> dict:
    try:
        book = library.get_book(book_id)
        chunks = library.get_chunks_window(book_id, start=start, limit=limit)
        return {
            "book_id": book_id,
            "total_chunks": book["total_chunks"],
            "start": max(0, start),
            "chunks": chunks,
        }
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/books/{book_id}/progress")
def save_book_progress(book_id: str, req: BookProgressRequest) -> dict:
    try:
        voice_val = req.voice
        if voice_val == "auto":
            voice_val = ""
        book = library.update_progress(
            book_id=book_id,
            current_chunk=req.current_chunk,
            status=req.status,
            voice=voice_val,
            speed=req.speed,
            touch_listened=True,
            current_offset=req.current_offset,
        )
        return {"ok": True, "book": book}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.delete("/api/books/{book_id}")
async def delete_book(book_id: str) -> dict:
    try:
        if audiobook_player.status().get("book_id") == book_id:
            await audiobook_player.stop(stop_speaker=True)
        library.delete_book(book_id)
        return {"ok": True}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/books/{book_id}/bookmarks")
def add_book_bookmark(book_id: str, req: BookmarkCreateRequest) -> dict:
    try:
        bm = library.add_bookmark(book_id=book_id, chunk_index=req.chunk_index, label=req.label)
        return {"ok": True, "bookmark": bm}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.delete("/api/bookmarks/{bookmark_id}")
def delete_book_bookmark(bookmark_id: str) -> dict:
    try:
        library.delete_bookmark(bookmark_id)
        return {"ok": True}
    except Exception as exc:
        raise _handle_error(exc) from exc


# ---- Audiobook Audio & Cast Speaker Playback ----


@app.get("/book-audio/{book_id}/{filename}")
def serve_book_audio(book_id: str, filename: str) -> FileResponse:
    safe_book = Path(book_id).name
    safe_file = Path(filename).name
    file_path = library.books_dir / safe_book / "audio" / safe_file
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Book audio chunk not found.")
    return FileResponse(file_path, media_type="audio/wav")


@app.get("/api/books/{book_id}/chunks/{chunk_index}/audio")
async def get_book_chunk_audio(
    book_id: str,
    chunk_index: int,
    voice: Optional[str] = None,
    speed: Optional[float] = None,
) -> FileResponse:
    try:
        book = library.get_book(book_id)
        chosen_voice = book["voice"] if voice is None else (None if voice == "auto" else voice)
        chosen_speed = float(book["speed"] or 1.0) if speed is None else max(0.5, min(2.0, float(speed)))
        wav_path, _ = await asyncio.to_thread(
            audiobook_player.synthesize_chunk_sync,
            book_id,
            chunk_index,
            chosen_voice,
            chosen_speed,
        )
        return FileResponse(wav_path, media_type="audio/wav")
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/audiobook/status")
def get_audiobook_status() -> dict:
    return audiobook_player.status()


@app.post("/api/audiobook/play")
async def play_audiobook(req: AudiobookPlayRequest) -> dict:
    try:
        await media_player.stop(stop_speaker=False)
        return await audiobook_player.start(
            book_id=req.book_id,
            chunk_index=req.chunk_index,
            device=req.device,
            voice=req.voice,
            speed=req.speed,
            offset_seconds=req.offset_seconds,
            offset_ratio=req.offset_ratio,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/audiobook/pause")
async def pause_audiobook() -> dict:
    try:
        return await audiobook_player.pause()
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/audiobook/resume")
async def resume_audiobook(req: DeviceRequest) -> dict:
    try:
        await media_player.stop(stop_speaker=False)
        return await audiobook_player.resume(device=req.device)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/audiobook/stop")
async def stop_audiobook() -> dict:
    try:
        return await audiobook_player.stop(stop_speaker=True)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/audiobook/seek")
async def seek_audiobook(req: AudiobookSeekRequest) -> dict:
    try:
        await media_player.stop(stop_speaker=False)
        return await audiobook_player.seek(
            book_id=req.book_id,
            chunk_index=req.chunk_index,
            device=req.device,
            autoplay=req.autoplay,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc


# ---- Local AI TTS Settings (Kokoro / XTTS / Chatterbox) & Voice Cloning ----


class LocalTTSSettingsRequest(BaseModel):
    enabled: Optional[bool] = None
    use_as_default: Optional[bool] = None
    provider: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    voice: Optional[str] = None
    api_key: Optional[str] = None


class LocalTTSTestRequest(BaseModel):
    base_url: str = Field(..., min_length=1)
    api_key: str = ""


@app.get("/api/tts/settings")
def get_tts_settings() -> dict:
    return {
        "settings": library.get_tts_settings(),
        "samples": library.list_voice_samples(),
    }


@app.post("/api/tts/settings")
def save_tts_settings(req: LocalTTSSettingsRequest) -> dict:
    try:
        saved = library.save_tts_settings(req.model_dump(exclude_none=True))
        return {"ok": True, "settings": saved}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/tts/test")
async def test_tts_connection(req: LocalTTSTestRequest) -> dict:
    try:
        return await asyncio.to_thread(
            test_remote_tts_connection,
            req.base_url,
            req.api_key,
            4.0,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/tts/samples")
def list_voice_samples() -> dict:
    return {"samples": library.list_voice_samples()}


@app.post("/api/tts/samples")
async def upload_voice_sample(
    file: UploadFile = File(...),
    name: str = Form(...),
) -> dict:
    try:
        content = await file.read()
        sample = library.add_voice_sample(
            name=name,
            orig_filename=file.filename or "sample.wav",
            content=content,
        )
        return {"ok": True, "sample": sample}
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/tts/samples/{sample_id}/audio")
def serve_voice_sample(sample_id: str) -> FileResponse:
    try:
        _, path = library.get_voice_sample_path(sample_id)
        mime, _ = mimetypes.guess_type(str(path))
        return FileResponse(path, media_type=mime or "audio/wav")
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.delete("/api/tts/samples/{sample_id}")
def delete_voice_sample(sample_id: str) -> dict:
    try:
        library.delete_voice_sample(sample_id)
        return {"ok": True}
    except Exception as exc:
        raise _handle_error(exc) from exc


# ---- Single-File Audiobook Export ----


class BookExportRequest(BaseModel):
    voice: Optional[str] = None
    speed: Optional[float] = Field(None, ge=0.5, le=2.0)
    start_chunk: Optional[int] = Field(None, ge=0)
    end_chunk: Optional[int] = Field(None, ge=0)
    output_format: str = "wav"


@app.get("/api/books/{book_id}/export")
def get_book_export_status(book_id: str) -> dict:
    try:
        library.get_book(book_id)
        return book_exporter.status(book_id)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/books/{book_id}/export")
async def start_book_export(book_id: str, req: BookExportRequest) -> dict:
    try:
        return await book_exporter.start(
            book_id=book_id,
            voice=req.voice,
            speed=req.speed,
            start_chunk=req.start_chunk,
            end_chunk=req.end_chunk,
            output_format=req.output_format,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/books/{book_id}/export/cancel")
async def cancel_book_export(book_id: str) -> dict:
    try:
        return await book_exporter.cancel(book_id)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.get("/api/books/{book_id}/export/download/{filename}")
def download_book_export(book_id: str, filename: str) -> FileResponse:
    try:
        path = book_exporter.get_export_file(book_id, filename)
        mime = "audio/mpeg" if path.suffix.lower() == ".mp3" else "audio/wav"
        return FileResponse(path, media_type=mime, filename=path.name)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.delete("/api/books/{book_id}/export/{filename}")
def delete_book_export(book_id: str, filename: str) -> dict:
    try:
        book_exporter.delete_export(book_id, filename)
        return {"ok": True}
    except Exception as exc:
        raise _handle_error(exc) from exc


# ---- YouTube / YouTube Music / Web Media Casting ----


class MediaPlayRequest(BaseModel):
    source: str = Field(..., min_length=1, max_length=1000)
    device: Optional[str] = None
    include_playlist: bool = False
    max_items: int = Field(200, ge=1, le=200)


class MediaJumpRequest(BaseModel):
    index: int = Field(..., ge=0)
    device: Optional[str] = None


class MediaSeekRequest(BaseModel):
    position: float = Field(..., ge=0.0)
    device: Optional[str] = None


@app.get("/api/media/status")
def get_media_status() -> dict:
    return media_player.status()


@app.post("/api/media/play")
async def play_media_source(req: MediaPlayRequest) -> dict:
    try:
        if audiobook_player.status().get("state") in ("playing", "synthesizing"):
            await audiobook_player.pause()
        return await media_player.play_source(
            source=req.source,
            device=req.device,
            include_playlist=req.include_playlist,
            max_items=req.max_items,
        )
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/media/pause")
async def pause_media() -> dict:
    try:
        return await media_player.pause()
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/media/resume")
async def resume_media(req: DeviceRequest) -> dict:
    try:
        if audiobook_player.status().get("state") in ("playing", "synthesizing"):
            await audiobook_player.pause()
        return await media_player.resume(device=req.device)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/media/next")
async def next_media(req: DeviceRequest) -> dict:
    try:
        st = media_player.status()
        if st["total_tracks"] <= 0:
            raise ValueError("Queue is empty.")
        next_idx = min(st["total_tracks"] - 1, st["index"] + 1)
        return await media_player.jump_to(next_idx, device=req.device)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/media/prev")
async def prev_media(req: DeviceRequest) -> dict:
    try:
        st = media_player.status()
        if st["total_tracks"] <= 0:
            raise ValueError("Queue is empty.")
        prev_idx = max(0, st["index"] - 1)
        return await media_player.jump_to(prev_idx, device=req.device)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/media/jump")
async def jump_media(req: MediaJumpRequest) -> dict:
    try:
        return await media_player.jump_to(req.index, device=req.device)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/media/seek")
async def seek_media(req: MediaSeekRequest) -> dict:
    try:
        return await media_player.seek(req.position, device=req.device)
    except Exception as exc:
        raise _handle_error(exc) from exc


@app.post("/api/media/stop")
async def stop_media() -> dict:
    try:
        return await media_player.stop(stop_speaker=True)
    except Exception as exc:
        raise _handle_error(exc) from exc
