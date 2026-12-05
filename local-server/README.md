# Local transcription (Apple Silicon Macs)

comLedger can transcribe entirely on your own Mac instead of sending audio to
ElevenLabs. A small Python server runs a speech model on the Apple GPU (MLX)
and streams text to the browser over a WebSocket on `localhost`. No API key is
needed, and no audio leaves the computer.

## Requirements

- Mac with an M-series chip (M1 or newer), macOS 14 or newer
- Python 3.10–3.13 (`brew install python@3.12`); MLX has no wheels for newer Pythons yet
- ~3 GB free disk for the default model (2.5 GB download); 8 GB RAM is enough for the default model

## Start

```bash
./local-server/start.sh
```

The first run creates `local-server/.venv`, installs the dependencies and
downloads the model from Hugging Face. Wait for `listening on ws://127.0.0.1:8765`.

Then start the app (`npm run dev`), open **Settings → Transcription Engine** and
pick **Local (this Mac)**.

## Models

| Command | Model | Notes |
|---|---|---|
| `./local-server/start.sh` | `mlx-community/parakeet-tdt-0.6b-v3` | Default. Fast, small, 25 European languages incl. Finnish, detects the language itself. |
| `./local-server/start.sh --engine whisper` | `mlx-community/whisper-large-v3-turbo` | Whisper; language fixed with `--language` (default `fi`, `auto` to detect). |
| `./local-server/start.sh --engine whisper --model <repo>` | any mlx-whisper model | For example `mlx-community/whisper-large-v3-mlx` (more accurate, slower, needs more memory). |

## Tuning

| Option | Default | Meaning |
|---|---|---|
| `--silence` | `0.7` | Seconds of silence that end a sentence (commit it) |
| `--max-utterance` | `15` | Force a cut after this many seconds of continuous speech |
| `--partial-interval` | `0.8` | Seconds between live partial results |
| `--vad-ratio` / `--vad-min-rms` | `3.0` / `0.008` | Speech detection sensitivity; raise in noisy rooms |
| `--port` | `8765` | Change together with the address in Settings |
| `--allowed-origins` | `http://localhost:3000 http://127.0.0.1:3000` | Browser origins allowed to connect |

## Testing without a microphone

```bash
say -v Satu -o /tmp/a.aiff "Hyvää huomenta kaikille."
ffmpeg -i /tmp/a.aiff -ar 16000 -ac 1 -f s16le /tmp/a.pcm
local-server/.venv/bin/python local-server/test_client.py /tmp/a.pcm
```

## Protocol

`ws://localhost:8765`. The browser sends 16-bit little-endian mono PCM at
16 kHz as binary frames and `{"type":"stop"}` to finish. The server answers with
JSON: `ready`, `partial` (text of the sentence in progress), `committed` (final
text of a finished sentence) and `error`.
