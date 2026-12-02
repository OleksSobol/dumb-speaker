"""Offline & Local AI TTS engines: Piper, Windows SAPI, Kokoro-FastAPI, XTTS, and Chatterbox."""

from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
import threading
import wave
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from requests.adapters import HTTPAdapter

_http_session = requests.Session()
_http_adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
_http_session.mount("http://", _http_adapter)
_http_session.mount("https://", _http_adapter)

VOICES_DIR = Path(__file__).resolve().parent.parent / "voices"
DEFAULT_EN_VOICE = "en_US-lessac-medium"
DEFAULT_UK_VOICE = "uk_UA-mykyta-high"

_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
_LANG_NAMES = {
    "uk": "Ukrainian",
    "en": "English",
}

_piper_cache: dict[Path, Any] = {}
_piper_lock = threading.Lock()
_uploaded_refs_cache: set[tuple[str, str]] = set()


def detect_language(text: str) -> str:
    """Detect 'uk' if text contains Cyrillic characters, otherwise 'en'."""
    return "uk" if _CYRILLIC_RE.search(text) else "en"


def list_piper_voices() -> list[str]:
    """Return names of installed Piper .onnx voice models in voices/."""
    if not VOICES_DIR.is_dir():
        return []
    return sorted(p.stem for p in VOICES_DIR.glob("*.onnx") if p.is_file())


def list_piper_voice_details() -> list[dict[str, str]]:
    """Return structured metadata for installed Piper voices (including multi-speaker voices)."""
    details: list[dict[str, str]] = []
    for stem in list_piper_voices():
        parts = stem.split("-")
        locale = parts[0] if parts else ""
        lang = locale.split("_")[0].lower() if locale else "unknown"
        name = parts[1] if len(parts) > 1 else stem
        quality = parts[2] if len(parts) > 2 else ""
        lang_label = _LANG_NAMES.get(lang, locale or "Other")
        suffix = f" ({quality})" if quality else ""

        speaker_map: dict[str, int] = {}
        cfg_path = VOICES_DIR / f"{stem}.onnx.json"
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                raw_map = cfg.get("speaker_id_map") or {}
                if isinstance(raw_map, dict) and len(raw_map) > 1:
                    speaker_map = raw_map
            except Exception:
                pass

        if speaker_map:
            for speaker_name in sorted(speaker_map, key=lambda k: speaker_map[k]):
                details.append(
                    {
                        "id": f"{stem}:{speaker_name}",
                        "lang": lang,
                        "label": f"{lang_label} — {speaker_name.capitalize()}{suffix}",
                    }
                )
        else:
            details.append(
                {
                    "id": stem,
                    "lang": lang,
                    "label": f"{lang_label} — {name.capitalize()}{suffix}",
                }
            )
    return details


def _parse_voice_spec(voice: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    if not voice or voice.strip().lower() == "auto":
        return None, None
    cleaned = voice.strip()
    if ":" in cleaned:
        model_name, speaker_name = cleaned.split(":", 1)
        return model_name.strip(), speaker_name.strip() or None
    return cleaned, None


def _resolve_piper_model(
    voice: Optional[str] = None,
    text: str = "",
) -> Optional[Path]:
    if not VOICES_DIR.is_dir():
        return None

    model_name, _ = _parse_voice_spec(voice)
    if model_name:
        candidate = VOICES_DIR / f"{model_name}.onnx"
        if candidate.is_file():
            return candidate
        raise FileNotFoundError(f"Piper voice {model_name!r} not found in {VOICES_DIR}")

    lang = detect_language(text) if text else "en"
    preferred = DEFAULT_UK_VOICE if lang == "uk" else DEFAULT_EN_VOICE
    preferred_path = VOICES_DIR / f"{preferred}.onnx"
    if preferred_path.is_file():
        return preferred_path

    models = sorted(VOICES_DIR.glob("*.onnx"))
    if not models:
        return None

    prefix = f"{lang}_"
    for model in models:
        if model.stem.lower().startswith(prefix):
            return model
    return models[0]


def synthesize_piper_wav(
    text: str,
    output_wav: Path,
    voice: Optional[str] = None,
    speed: float = 1.0,
) -> str:
    """Synthesize speech to output_wav using a cached PiperVoice model."""
    from piper import PhonemeType, PiperVoice
    from piper.config import SynthesisConfig

    _, speaker_name = _parse_voice_spec(voice)
    model_path = _resolve_piper_model(voice=voice, text=text)
    if model_path is None:
        raise FileNotFoundError(
            f"No Piper .onnx models found in {VOICES_DIR}. "
            f"Run: python -m piper.download_voices --download-dir voices {DEFAULT_EN_VOICE}"
        )

    with _piper_lock:
        loaded = _piper_cache.get(model_path)
        if loaded is None:
            loaded = PiperVoice.load(model_path)
            _piper_cache[model_path] = loaded

    clamped_speed = max(0.5, min(2.0, float(speed or 1.0)))
    length_scale = 1.0 / clamped_speed if abs(clamped_speed - 1.0) > 0.01 else None

    speaker_id = None
    label = model_path.stem
    if speaker_name:
        speaker_map = getattr(loaded.config, "speaker_id_map", None) or {}
        if speaker_name not in speaker_map:
            available = ", ".join(sorted(speaker_map))
            raise ValueError(
                f"Unknown speaker {speaker_name!r} for {model_path.stem}. Available: {available}"
            )
        speaker_id = speaker_map[speaker_name]
        label = f"{model_path.stem}:{speaker_name}"

    syn_config = None
    if speaker_id is not None or length_scale is not None:
        syn_config = SynthesisConfig(speaker_id=speaker_id, length_scale=length_scale)

    synth_text = text.lower() if loaded.config.phoneme_type == PhonemeType.TEXT else text

    with wave.open(str(output_wav), "wb") as wav_file:
        loaded.synthesize_wav(synth_text, wav_file, syn_config=syn_config)

    if not output_wav.exists() or output_wav.stat().st_size == 0:
        raise RuntimeError("Piper TTS produced an empty audio file.")
    return f"piper:{label}"


def synthesize_sapi_wav(text: str, output_wav: Path) -> str:
    """Synthesize speech to output_wav using Windows built-in System.Speech."""
    if sys.platform != "win32":
        raise RuntimeError("Windows SAPI TTS is only available on Windows. Use Piper instead.")
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.SetOutputToWaveFile($env:DUMB_TTS_OUT); "
        "$s.Speak($env:DUMB_TTS_TEXT); "
        "$s.Dispose()"
    )
    env = os.environ.copy()
    env["DUMB_TTS_OUT"] = str(output_wav)
    env["DUMB_TTS_TEXT"] = text
    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Windows TTS failed: {result.stderr.strip() or result.stdout.strip()}")
    if not output_wav.exists() or output_wav.stat().st_size == 0:
        raise RuntimeError("Windows TTS produced an empty audio file.")
    return "sapi"


def _auth_headers(api_key: str = "") -> dict[str, str]:
    headers: dict[str, str] = {}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    return headers


_GRADE_RANK = {
    "A+": 0, "A": 1, "A-": 2,
    "B+": 3, "B": 4, "B-": 5,
    "C+": 6, "C": 7, "C-": 8,
    "D+": 9, "D": 10, "D-": 11,
    "F+": 12, "F": 13, "F-": 14,
}

_KOKORO_PREFIX_RE = re.compile(r"^([a-z]{2})_(.+)$")
_KOKORO_ALLOWED_PREFIXES = {
    "af": ("en", "US Female"),
    "am": ("en", "US Male"),
    "bf": ("en", "UK Female"),
    "bm": ("en", "UK Male"),
    "uk": ("uk", "Ukrainian"),
}


def fetch_remote_tts_voices(
    base_url: str,
    api_key: str = "",
    timeout: float = 4.0,
) -> list[dict[str, str]]:
    """Query a local OpenAI-compatible or Chatterbox TTS server for English/Ukrainian voices."""
    clean_url = (base_url or "").strip().rstrip("/")
    if not clean_url:
        return []

    headers = _auth_headers(api_key)
    raw_items: list[tuple[str, Optional[str]]] = []

    for endpoint in ("/v1/audio/voices", "/get_reference_files", "/v1/voices"):
        try:
            resp = requests.get(f"{clean_url}{endpoint}", headers=headers, timeout=timeout)
            if resp.status_code != 200:
                continue
            data = resp.json()
            if isinstance(data, dict):
                candidates = data.get("voices") or data.get("files") or data.get("data") or []
            elif isinstance(data, list):
                candidates = data
            else:
                candidates = []

            for item in candidates:
                if isinstance(item, str) and item.strip():
                    raw_items.append((item.strip(), None))
                elif isinstance(item, dict):
                    vid = item.get("id") or item.get("name") or item.get("voice_id")
                    grade = item.get("overall_grade") or item.get("target_quality")
                    if isinstance(vid, str) and vid.strip():
                        raw_items.append((vid.strip(), str(grade).strip() if grade else None))
            if raw_items:
                break
        except Exception:
            continue

    seen: set[str] = set()
    ranked: list[tuple[int, str, dict[str, str]]] = []
    for vid, grade in raw_items:
        if vid in seen:
            continue
        seen.add(vid)

        lang = "ai"
        label = f"Local AI — {vid}"
        m = _KOKORO_PREFIX_RE.match(vid)
        if m:
            prefix, rest = m.group(1), m.group(2)
            # Filter out non-English/non-Ukrainian Kokoro voices (e.g. Spanish ef_/em_, Portuguese pf_/pm_, etc.)
            if prefix not in _KOKORO_ALLOWED_PREFIXES:
                continue
            # Skip legacy v0 duplicates (e.g. af_v0bella)
            if rest.startswith("v0"):
                continue
            lang, region_label = _KOKORO_ALLOWED_PREFIXES[prefix]
            nice_name = rest.replace("_", " ").title()
            label = f"Kokoro ({region_label}) — {nice_name}"

        rank = _GRADE_RANK.get(grade or "", 99)
        grade_suffix = f" (Grade {grade})" if grade else ""
        ranked.append(
            (
                rank,
                vid,
                {
                    "id": f"remote:{vid}",
                    "lang": lang,
                    "label": f"{label}{grade_suffix}",
                },
            )
        )
    ranked.sort(key=lambda x: (x[0], x[1]))
    return [entry for _, _, entry in ranked]


def test_remote_tts_connection(
    base_url: str,
    api_key: str = "",
    timeout: float = 2.5,
) -> dict[str, Any]:
    """Check reachability of a local TTS server and list discovered voices."""
    clean_url = (base_url or "").strip().rstrip("/")
    if not clean_url:
        raise ValueError("Local TTS Server URL cannot be empty.")

    # Quick reachability check first so dead ports fail immediately instead of timing out repeatedly
    headers = _auth_headers(api_key)
    reachable = False
    for endpoint in ("/v1/audio/voices", "/v1/models", "/health", "/"):
        try:
            resp = requests.get(f"{clean_url}{endpoint}", headers=headers, timeout=timeout)
            if resp.status_code < 500:
                reachable = True
                break
        except requests.exceptions.ConnectionError:
            raise RuntimeError(
                f"Nothing is listening at {clean_url}. "
                "Start Kokoro (:8880), XTTS (:8000), or Chatterbox (:8004) first."
            )
        except Exception:
            continue

    if not reachable:
        raise RuntimeError(
            f"Could not connect to local TTS server at {clean_url}. "
            "Make sure Kokoro-FastAPI, XTTS, or Chatterbox is running."
        )

    voices = fetch_remote_tts_voices(clean_url, api_key=api_key, timeout=timeout)
    return {"ok": True, "reachable": True, "voices": voices, "count": len(voices)}


def _fix_streaming_wav_header(data: bytes) -> bytes:
    """Patch placeholder RIFF/data sizes in streaming WAVs (e.g. ffmpeg/XTTS) so browsers and Cast know exact duration."""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return data
    buf = bytearray(data)
    riff_size = struct.unpack_from("<I", buf, 4)[0]
    actual_riff_size = len(buf) - 8
    if riff_size == 0xFFFFFFFF or riff_size == 0x7FFFFFFF or riff_size > actual_riff_size:
        struct.pack_into("<I", buf, 4, actual_riff_size)

    pos = 12
    while pos + 8 <= len(buf):
        chunk_id = bytes(buf[pos : pos + 4])
        chunk_size = struct.unpack_from("<I", buf, pos + 4)[0]
        if chunk_id == b"data":
            actual_data_size = len(buf) - (pos + 8)
            if chunk_size == 0xFFFFFFFF or chunk_size == 0x7FFFFFFF or chunk_size > actual_data_size:
                struct.pack_into("<I", buf, pos + 4, actual_data_size)
            break
        pos += 8 + chunk_size + (chunk_size & 1)
    return bytes(buf)


def _upload_chatterbox_reference(
    clean_url: str,
    ref_path: Path,
    api_key: str = "",
) -> str:
    """Upload a reference voice clip to Chatterbox-TTS-Server once per session."""
    cache_key = (clean_url, ref_path.name)
    if cache_key in _uploaded_refs_cache:
        return ref_path.name

    headers = _auth_headers(api_key)
    with ref_path.open("rb") as fh:
        resp = requests.post(
            f"{clean_url}/upload_reference",
            headers=headers,
            files={"files": (ref_path.name, fh, "audio/wav")},
            timeout=30,
        )
    if resp.status_code < 400:
        _uploaded_refs_cache.add(cache_key)
    return ref_path.name


def synthesize_remote_wav(
    text: str,
    output_wav: Path,
    base_url: str,
    voice: Optional[str] = None,
    model: str = "kokoro",
    speed: float = 1.0,
    api_key: str = "",
    provider: str = "openai_compat",
    reference_audio_path: Optional[Path] = None,
) -> str:
    """Synthesize speech via a local Kokoro-FastAPI, XTTS, or Chatterbox TTS server."""
    clean_url = (base_url or "").strip().rstrip("/")
    if not clean_url:
        raise ValueError("Local AI TTS URL is not configured.")

    headers = _auth_headers(api_key)
    clamped_speed = max(0.5, min(2.0, float(speed or 1.0)))
    chosen_voice = (voice or "").strip() or "af_heart"

    # Chatterbox-TTS-Server native /tts endpoint (supports zero-shot voice cloning)
    if provider == "chatterbox":
        payload: dict[str, Any] = {
            "text": text,
            "output_format": "wav",
            "speed_factor": clamped_speed,
        }
        if reference_audio_path is not None:
            ref_name = _upload_chatterbox_reference(clean_url, reference_audio_path, api_key=api_key)
            payload["voice_mode"] = "clone"
            payload["reference_audio_filename"] = ref_name
            label = f"clone:{reference_audio_path.stem}"
        else:
            payload["voice_mode"] = "predefined"
            payload["predefined_voice_id"] = chosen_voice
            label = f"chatterbox:{chosen_voice}"

        resp = _http_session.post(
            f"{clean_url}/tts",
            headers={**headers, "Content-Type": "application/json"},
            json=payload,
            timeout=120,
        )
        if resp.status_code == 200 and resp.content:
            output_wav.write_bytes(_fix_streaming_wav_header(resp.content))
            return label
        if resp.status_code != 404:
            detail = resp.text[:240].strip()
            raise RuntimeError(f"Chatterbox TTS error ({resp.status_code}): {detail}")

    # OpenAI-compatible /v1/audio/speech (Kokoro-FastAPI, OpenedAI-Speech / XTTS, Speaches)
    openai_voice = (
        reference_audio_path.stem if reference_audio_path is not None else chosen_voice
    )
    req_model = (model or "kokoro").strip()
    if reference_audio_path is not None and req_model.lower() in ("", "tts-1", "kokoro"):
        req_model = "tts-1-hd"
    resp = _http_session.post(
        f"{clean_url}/v1/audio/speech",
        headers={**headers, "Content-Type": "application/json"},
        json={
            "model": req_model,
            "input": text,
            "voice": openai_voice,
            "response_format": "wav",
            "speed": clamped_speed,
        },
        timeout=180,
    )
    if resp.status_code != 200 or not resp.content:
        detail = resp.text[:240].strip()
        raise RuntimeError(f"Local AI TTS error ({resp.status_code}): {detail}")

    output_wav.write_bytes(_fix_streaming_wav_header(resp.content))
    return f"remote:{openai_voice}"


def synthesize_wav(
    text: str,
    output_wav: Path,
    engine: str = "auto",
    voice: Optional[str] = None,
    speed: float = 1.0,
    remote_config: Optional[dict[str, Any]] = None,
    voice_sample_resolver: Optional[Callable[[str], tuple[dict[str, Any], Path]]] = None,
) -> str:
    """Generate a WAV file using Local AI TTS, Piper (preferred offline), or Windows SAPI."""
    if not text or not text.strip():
        raise ValueError("Text to speak cannot be empty.")

    cfg = remote_config or {}
    raw_voice = (voice or "").strip()

    # Explicit cloned voice sample (clone:<sample_id>)
    if raw_voice.startswith("clone:"):
        sample_id = raw_voice.split(":", 1)[1].strip()
        if not voice_sample_resolver:
            raise ValueError("Voice cloning sample resolver is unavailable.")
        clone_url = str(cfg.get("base_url") or "")
        clone_provider = str(cfg.get("provider") or "openai_compat")
        fallback_xtts_url = os.environ.get("DUMB_SPEAKER_CLONE_TTS_URL", "http://127.0.0.1:8000")
        # Kokoro (:8880) does not support voice cloning — auto-route clones to local XTTS (:8000)
        if ":8880" in clone_url or not clone_url:
            clone_url = fallback_xtts_url
            clone_provider = "openai_compat"
        _, ref_path = voice_sample_resolver(sample_id)
        try:
            return synthesize_remote_wav(
                text,
                output_wav,
                base_url=clone_url,
                voice=cfg.get("voice"),
                model="tts-1-hd" if clone_provider == "openai_compat" else str(cfg.get("model") or "chatterbox"),
                speed=speed,
                api_key=str(cfg.get("api_key") or ""),
                provider=clone_provider,
                reference_audio_path=ref_path,
            )
        except requests.exceptions.ConnectionError:
            if clone_url != fallback_xtts_url:
                return synthesize_remote_wav(
                    text,
                    output_wav,
                    base_url=fallback_xtts_url,
                    voice=cfg.get("voice"),
                    model="tts-1-hd",
                    speed=speed,
                    api_key=str(cfg.get("api_key") or ""),
                    provider="openai_compat",
                    reference_audio_path=ref_path,
                )
            raise

    # Explicit remote AI voice (remote:<voice_id>)
    if raw_voice.startswith("remote:"):
        remote_voice = raw_voice.split(":", 1)[1].strip()
        return synthesize_remote_wav(
            text,
            output_wav,
            base_url=str(cfg.get("base_url", "")),
            voice=remote_voice or cfg.get("voice"),
            model=str(cfg.get("model") or "kokoro"),
            speed=speed,
            api_key=str(cfg.get("api_key") or ""),
            provider=str(cfg.get("provider") or "openai_compat"),
        )

    chosen = engine.lower().strip()
    if chosen == "remote":
        return synthesize_remote_wav(
            text,
            output_wav,
            base_url=str(cfg.get("base_url", "")),
            voice=raw_voice or cfg.get("voice"),
            model=str(cfg.get("model") or "kokoro"),
            speed=speed,
            api_key=str(cfg.get("api_key") or ""),
            provider=str(cfg.get("provider") or "openai_compat"),
        )
    if chosen == "sapi":
        return synthesize_sapi_wav(text, output_wav)
    if chosen == "piper":
        return synthesize_piper_wav(text, output_wav, voice=voice, speed=speed)
    if chosen == "auto":
        if (
            not raw_voice or raw_voice.lower() == "auto"
        ) and cfg.get("enabled") and cfg.get("use_as_default") and cfg.get("base_url"):
            try:
                return synthesize_remote_wav(
                    text,
                    output_wav,
                    base_url=str(cfg.get("base_url", "")),
                    voice=cfg.get("voice"),
                    model=str(cfg.get("model") or "kokoro"),
                    speed=speed,
                    api_key=str(cfg.get("api_key") or ""),
                    provider=str(cfg.get("provider") or "openai_compat"),
                )
            except Exception as exc:
                print(f"[tts] Local AI TTS unavailable, falling back to Piper: {exc}")
        if _resolve_piper_model(voice=voice, text=text) is not None:
            return synthesize_piper_wav(text, output_wav, voice=voice, speed=speed)
        return synthesize_sapi_wav(text, output_wav)
    raise ValueError(f"Unknown TTS engine {engine!r}. Expected 'auto', 'piper', 'remote', or 'sapi'.")
