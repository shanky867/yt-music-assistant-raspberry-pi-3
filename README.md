# yt-music-assistant-raspberry-pi-3

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](https://github.com/the-shop/mitnc/blob/main/LICENSE)

Voice-controlled YouTube Music assistant for Raspberry Pi 3. Listens for a wake word locally with [openWakeWord](https://github.com/dscripka/openWakeWord), transcribes commands with Google Speech Recognition, and plays music via Chromium + Playwright and `ytmusicapi`.

## Files

- `assistant.py` â€” Wake-word loop, speech recognition, and voice command routing.
- `player.py` â€” `MusicPlayer` backed by Playwright (`/usr/bin/chromium`) and `ytmusicapi`.
- `tones.py` â€” Synthesized WAV feedback cues (boot, wake, end, wait, ok, err, cancel, shutdown).

## Setup

1. Install Chromium (expected at `/usr/bin/chromium`) and system audio libraries (PortAudio for `pyaudio`, plus a CLI WAV player).
2. Create a virtual environment and install the Python dependencies:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   pip install numpy pyaudio SpeechRecognition openwakeword playwright ytmusicapi
   ```
3. Provide YouTube Music credentials using either:
   - Environment variables: `YTM_EMAIL` and `YTM_PASSWORD`, or
   - `credentials.json` (auto-created as a template with `chmod 600` on first run):
     ```json
     {
       "email": "you@example.com",
       "password": "your-password"
     }
     ```
4. *(Optional)* Place `ytmusicapi` browser headers in `browser.json` for authenticated library/playlist lookups.

> `credentials.json`, `browser.json`, `cookies.txt`, and `chrome_profile/` are listed in `.gitignore` and should never be committed.

## Usage

```bash
source venv/bin/activate
python assistant.py
```

Say the wake word (default: `alexa`), wait for the chime, then speak a command. Press `Ctrl+C` to shut down.

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `YTM_EMAIL` | *(from `credentials.json`)* | Google account email for login |
| `YTM_PASSWORD` | *(from `credentials.json`)* | Google account password for login |
| `YTM_HEADLESS` | `1` | Set to `0` to run Chromium with a visible window |

### Key Defaults

In `assistant.py`:
- `WAKE_WORD = "alexa"` (supports `alexa`, `hey_jarvis`, `hey_mycroft`)
- `THRESHOLD = 0.5` (lower = more sensitive, higher = fewer false triggers)
- `STT_LANGUAGE = "en-IN"`

In `player.py`:
- `BASE_DIR = "/home/soham/yt-assistant"`
- `CHROMIUM_PATH = "/usr/bin/chromium"`

## Voice Commands

- **Playback:** `next song` / `skip`, `previous` / `last song` / `go back`, `pause` / `hold on`, `resume` / `unpause`, `stop` / `turn off music`
- **Mute:** `mute` / `silence`, `unmute` / `sound on`
- **Volume:** `max volume`, `half volume`, `volume up` / `louder`, `volume down` / `quieter`, `volume <0-100>`, `turn it up/down <n>`
- **Playlists & Shuffle:** `shuffle`, `play playlist <name>`, `play <name> playlist on shuffle`
- **Search & Play:** `play <song>`, `put on <song>`, `listen to <song>`, or just the song name

## License

This project is licensed under the **MIT + NO CLAUDE License (`MITNC-1.0`)** â€” see [LICENSE](LICENSE) for full terms.
