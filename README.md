# Dumb Speaker

Turn your Google Home / Nest speaker into a fast, local-only LAN speaker.
Flip the physical mic switch off on the speaker, and control it via a **local Web UI**, **HTTP API**, or **CLI** with natural offline neural TTS (**Piper**).

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Download offline Piper neural voices (English + Ukrainian)
python -m piper.download_voices --download-dir voices en_US-lessac-medium
python -m piper.download_voices --download-dir voices uk_UA-mykyta-high
# Optional Ukrainian voices: uk_UA-tetiana-high, uk_UA-oleksa-high, uk_UA-ukrainian_tts-medium
```

## Web UI & HTTP API (Recommended)

Start the persistent server (keeps speaker connections warm so commands are instant):

```powershell
python speaker.py serve
```

Then open **http://localhost:8765** in your browser (or `http://<your-pc-ip>:8765` from your phone on the same Wi-Fi).

## Local AI Voices & Voice Cloning (Optional)

In **My Library & Books → AI Voices & Voice Cloning**, you can connect any local neural TTS server:

- **Kokoro-FastAPI** (fast, super natural English voices on GPU or CPU):
  ```powershell
  docker compose -f docker-compose.tts.yml --profile kokoro up -d kokoro-tts
  # CPU-only fallback:
  docker compose -f docker-compose.tts.yml --profile kokoro-cpu up -d kokoro-tts-cpu
  ```
  Then click **Kokoro-FastAPI (:8880)** → **Test Connection & Load Voices**.
- **Chatterbox / XTTS-v2** (zero-shot **voice cloning** from a 10–15s WAV/MP3 clip of your own voice):
  - Start **OpenedAI-Speech / XTTS-v2** with `docker compose -f docker-compose.tts.yml --profile xtts up -d xtts` on port `8000` (or Chatterbox-TTS-Server on port `8004`).
  - Upload a 10–15s voice clip under **My Voice Cloning Samples**, then pick **Cloned Voice — …** in any Voice dropdown.

## Deploy Locally on Coolify / Docker

### Option A: Docker Compose (Recommended — Automatic Speaker Discovery)
1. In Coolify, create a **New Resource → Public/Private Git Repository** pointing to this repo (`https://github.com/OleksSobol/dumb-speaker.git`).
2. Set **Build Pack** to **Docker Compose** (uses `docker-compose.yml`).
3. Deploy! Because `docker-compose.yml` uses `network_mode: host`, mDNS automatically discovers all Google speakers on your LAN, and the UI is available at `http://<your-server-ip>:8765`.

### Option B: Coolify Dockerfile / Bridge Mode (Behind Reverse Proxy)
If you deploy with the **Dockerfile** build pack (bridge network + Traefik domain):
1. Set **Ports Exposes** to `8765` and **Healthcheck Path** to `/health`.
2. Add these environment variables in Coolify:
   - `DUMB_SPEAKER_HOSTS=192.168.50.108,192.168.50.92` *(your speakers' LAN IPs, since mDNS doesn't cross Docker bridge networks)*
   - `DUMB_SPEAKER_PUBLIC_URL=http://<your-server-lan-ip>:8765` *(or your local HTTP/HTTPS domain reachable by the Google speakers so they can stream `/audio/*.wav`)*

### Connect to Your Existing TelegramBot

In your deployed `TelegramBot` Coolify environment variables, set:

- `DUMB_SPEAKER_URL=http://<your-coolify-server-lan-ip>:8765`
- `DUMB_SPEAKER_DEFAULT_DEVICE=Speakeroo` *(optional)*

Then use `/speaker`, `/say <text>`, `/pomo`, `/pomostop`, `/speakerstop`, or `/menu` → **🔊 Speaker & Pomodoro** in Telegram.

### HTTP API Endpoints

- `GET /health` — server health, device count, Telegram & Pomodoro status
- `GET /api/devices` — list cached speakers
- `POST /api/discover` — refresh mDNS discovery
- `POST /api/say` — `{"text": "Dinner is ready", "device": "Speakeroo", "engine": "auto", "voice": "uk_UA-mykyta-high"}`
- `POST /api/play` — `{"url": "https://example.com/stream.mp3", "device": "Speakeroo"}`
- `POST /api/upload` — multipart form upload (`file`, optional `device`)
- `POST /api/volume` — `{"level": 35, "device": "Speakeroo"}`
- `POST /api/mute` — `{"muted": true, "device": "Speakeroo"}`
- `POST /api/stop` — `{"device": "Speakeroo"}`
- `GET /api/pomodoro` — Pomodoro timer status
- `POST /api/pomodoro/start` — `{"work_minutes": 25, "break_minutes": 5, "cycles": 4, "lang": "uk", "device": "Speakeroo"}`
- `POST /api/pomodoro/pause` — toggle pause/resume
- `POST /api/pomodoro/stop` — stop Pomodoro
- `GET /api/profiles`, `POST /api/profiles`, `PATCH /api/profiles/{id}` — local personal profiles (no password)
- `GET /api/books`, `POST /api/books/upload`, `GET /api/books/{id}`, `DELETE /api/books/{id}` — personal PDF/ebook library (PDF, EPUB, FB2, DOCX, TXT, MD, HTML)
- `POST /api/books/{id}/progress`, `POST /api/books/{id}/bookmarks` — save exact listening position & bookmarks
- `GET /api/books/{id}/chunks/{index}/audio` — stream synthesized TTS audio for any book segment
- `POST /api/audiobook/play`, `/pause`, `/resume`, `/stop`, `/seek`, `GET /api/audiobook/status` — cast audiobook playback on Google speakers with automatic resume memory

## CLI Usage

```powershell
# Find Google speakers on your network
python speaker.py discover

# Check status of a speaker (partial name or IP works)
python speaker.py status --device "Speakeroo"
python speaker.py status --device 192.168.50.108

# Speak text (Piper neural TTS by default, Windows SAPI fallback)
python speaker.py say "Dinner is ready" --device "Cave speaker"
python speaker.py say "System check" --device "Speakeroo" --engine sapi

# Play a local audio file or a stream URL
python speaker.py play path\to\sound.mp3 --device "Speakeroo"
python speaker.py play https://example.com/stream.mp3 --device "Speakeroo"

# Volume & playback controls
python speaker.py volume 40 --device "Speakeroo"
python speaker.py stop --device "Speakeroo"
```
