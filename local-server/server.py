"""
comLedger local transcription server for Apple Silicon Macs.

Runs speech-to-text entirely on this machine (MLX on the Apple GPU) and
streams results to the browser over a WebSocket, so no audio leaves the Mac.

Protocol (ws://localhost:8765 by default):

  client -> server
    binary frames      16-bit little-endian PCM, mono, 16 kHz
    {"type": "stop"}   flush the current utterance and close

  server -> client
    {"type": "ready", "engine": ..., "model": ...}
    {"type": "partial", "text": ...}     text of the utterance in progress
    {"type": "committed", "text": ...}   final text of a finished utterance
    {"type": "error", "message": ...}

Utterances are cut on silence (simple adaptive energy VAD) or when they grow
longer than --max-utterance seconds. While someone is speaking the whole
current utterance is re-transcribed every --partial-interval seconds to give
live partial results.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import websockets

SAMPLE_RATE = 16000
FRAME = 480  # 30 ms VAD frame

log = logging.getLogger("comledger")


# --------------------------------------------------------------------------
# Engines
# --------------------------------------------------------------------------


class ParakeetEngine:
    """NVIDIA Parakeet TDT v3 via parakeet-mlx (25 European languages incl. Finnish)."""

    name = "parakeet"
    default_model = "mlx-community/parakeet-tdt-0.6b-v3"

    def __init__(self, model: str | None, language: str | None):
        import mlx.core as mx
        from parakeet_mlx import from_pretrained
        from parakeet_mlx.audio import get_logmel

        self.mx = mx
        self.get_logmel = get_logmel
        self.model_id = model or self.default_model
        # Parakeet v3 detects the language itself; there is no language flag.
        self.model = from_pretrained(self.model_id)
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))

    def transcribe(self, audio: np.ndarray) -> str:
        # parakeet-mlx's mel code expects float32 input (it is what load_audio returns).
        samples = self.mx.array(audio, dtype=self.mx.float32)
        mel = self.get_logmel(samples, self.model.preprocessor_config)
        result = self.model.generate(mel)[0]
        return result.text.strip()


class WhisperEngine:
    """OpenAI Whisper via mlx-whisper."""

    name = "whisper"
    default_model = "mlx-community/whisper-large-v3-turbo"

    def __init__(self, model: str | None, language: str | None):
        import mlx_whisper

        self.mlx_whisper = mlx_whisper
        self.model_id = model or self.default_model
        self.language = language
        # Warm up so the first real request does not pay the load cost.
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))

    def transcribe(self, audio: np.ndarray) -> str:
        result = self.mlx_whisper.transcribe(
            audio,
            path_or_hf_repo=self.model_id,
            language=self.language,
            condition_on_previous_text=False,
            verbose=None,
        )
        return str(result.get("text", "")).strip()


ENGINES = {"parakeet": ParakeetEngine, "whisper": WhisperEngine}


# --------------------------------------------------------------------------
# Streaming session
# --------------------------------------------------------------------------


class Session:
    """Segments incoming audio into utterances and emits partial/committed text."""

    def __init__(self, ws, engine, executor: ThreadPoolExecutor, args):
        self.ws = ws
        self.engine = engine
        self.executor = executor
        self.args = args

        self.pending = np.zeros(0, dtype=np.float32)  # not yet VAD-processed
        self.utterance: list[np.ndarray] = []
        self.utterance_len = 0
        self.preroll: list[np.ndarray] = []  # audio just before speech starts
        self.in_speech = False
        self.silence_frames = 0
        self.speech_frames = 0
        self.noise_floor = 0.003
        self.last_partial_at = 0.0
        self.last_partial_text = ""
        self.partial_task: asyncio.Task | None = None

    async def send(self, payload: dict) -> None:
        try:
            await self.ws.send(json.dumps(payload, ensure_ascii=False))
        except websockets.ConnectionClosed:
            pass

    async def run_engine(self, audio: np.ndarray) -> str:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, self.engine.transcribe, audio)

    # -- audio input -------------------------------------------------------

    async def feed(self, data: bytes) -> None:
        samples = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
        self.pending = np.concatenate([self.pending, samples])

        while len(self.pending) >= FRAME:
            frame, self.pending = self.pending[:FRAME], self.pending[FRAME:]
            await self.process_frame(frame)

        if self.in_speech:
            self.maybe_partial()

    async def process_frame(self, frame: np.ndarray) -> None:
        rms = float(np.sqrt(np.mean(frame * frame)) + 1e-9)
        threshold = max(self.noise_floor * self.args.vad_ratio, self.args.vad_min_rms)
        voiced = rms > threshold

        if not voiced:
            # Track background noise slowly; only from non-speech frames.
            self.noise_floor = 0.95 * self.noise_floor + 0.05 * rms

        if not self.in_speech:
            self.preroll.append(frame)
            self.preroll = self.preroll[-10:]  # keep ~300 ms before onset
            if voiced:
                self.speech_frames += 1
                if self.speech_frames >= 3:  # ~90 ms of voice starts an utterance
                    self.in_speech = True
                    self.silence_frames = 0
                    self.utterance = list(self.preroll)
                    self.utterance_len = sum(len(f) for f in self.utterance)
                    self.preroll = []
                    self.last_partial_at = time.monotonic()
            else:
                self.speech_frames = 0
            return

        self.utterance.append(frame)
        self.utterance_len += len(frame)
        self.silence_frames = 0 if voiced else self.silence_frames + 1

        silence_s = self.silence_frames * FRAME / SAMPLE_RATE
        length_s = self.utterance_len / SAMPLE_RATE
        if silence_s >= self.args.silence or length_s >= self.args.max_utterance:
            await self.commit()

    # -- results -----------------------------------------------------------

    def maybe_partial(self) -> None:
        now = time.monotonic()
        if now - self.last_partial_at < self.args.partial_interval:
            return
        if self.partial_task and not self.partial_task.done():
            return  # previous partial still running; skip rather than queue up
        self.last_partial_at = now
        audio = np.concatenate(self.utterance)
        self.partial_task = asyncio.create_task(self.emit_partial(audio))

    async def emit_partial(self, audio: np.ndarray) -> None:
        try:
            text = await self.run_engine(audio)
        except Exception as exc:  # keep streaming even if one pass fails
            log.exception("partial transcription failed")
            await self.send({"type": "error", "message": str(exc)})
            return
        if self.in_speech and text and text != self.last_partial_text:
            self.last_partial_text = text
            await self.send({"type": "partial", "text": text})

    async def commit(self) -> None:
        audio = np.concatenate(self.utterance) if self.utterance else None
        self.in_speech = False
        self.utterance = []
        self.utterance_len = 0
        self.silence_frames = 0
        self.speech_frames = 0
        self.last_partial_text = ""

        if self.partial_task and not self.partial_task.done():
            self.partial_task.cancel()

        if audio is None or len(audio) < SAMPLE_RATE * 0.3:
            await self.send({"type": "partial", "text": ""})
            return

        started = time.monotonic()
        try:
            text = await self.run_engine(audio)
        except Exception as exc:
            log.exception("transcription failed")
            await self.send({"type": "error", "message": str(exc)})
            return
        log.info(
            "committed %.1fs audio in %.2fs: %s",
            len(audio) / SAMPLE_RATE,
            time.monotonic() - started,
            text,
        )
        if text:
            await self.send({"type": "committed", "text": text})
        else:
            await self.send({"type": "partial", "text": ""})

    async def flush(self) -> None:
        if self.in_speech:
            await self.commit()


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------


async def serve(args) -> None:
    engine_cls = ENGINES[args.engine]
    log.info("loading %s model %s ...", args.engine, args.model or engine_cls.default_model)
    started = time.monotonic()
    # MLX streams are bound to the thread that created them, so the model is
    # loaded and run on one dedicated thread. This also serialises inference
    # across clients, which keeps memory use predictable.
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx")
    loop = asyncio.get_running_loop()
    engine = await loop.run_in_executor(executor, engine_cls, args.model, args.language)
    log.info("model ready in %.1fs", time.monotonic() - started)

    async def handler(ws):
        origin = ws.request.headers.get("Origin") if ws.request else None
        if args.allowed_origins and origin and origin not in args.allowed_origins:
            log.warning("rejected connection from origin %s", origin)
            await ws.close(code=1008, reason="origin not allowed")
            return

        log.info("client connected (%s)", origin or "no origin")
        session = Session(ws, engine, executor, args)
        await session.send({"type": "ready", "engine": engine.name, "model": engine.model_id})
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    await session.feed(message)
                    continue
                try:
                    msg = json.loads(message)
                except json.JSONDecodeError:
                    continue
                if msg.get("type") == "stop":
                    await session.flush()
                    await ws.close()
                    break
        except websockets.ConnectionClosed:
            pass
        finally:
            log.info("client disconnected")

    async with websockets.serve(handler, args.host, args.port, max_size=2**22):
        log.info("listening on ws://%s:%d", args.host, args.port)
        await asyncio.Future()


def main() -> None:
    parser = argparse.ArgumentParser(description="comLedger local transcription server")
    parser.add_argument("--engine", choices=sorted(ENGINES), default="parakeet")
    parser.add_argument("--model", help="Hugging Face repo id or local path of the model")
    parser.add_argument(
        "--language",
        default="fi",
        help="Language code for Whisper (Parakeet detects the language itself). "
        "Use 'auto' to let Whisper detect it.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--silence", type=float, default=0.7, help="seconds of silence that end an utterance")
    parser.add_argument("--max-utterance", type=float, default=15.0, help="force a cut after this many seconds")
    parser.add_argument("--partial-interval", type=float, default=0.8, help="seconds between partial results")
    parser.add_argument("--vad-ratio", type=float, default=3.0, help="speech threshold relative to noise floor")
    parser.add_argument("--vad-min-rms", type=float, default=0.008, help="absolute minimum speech level")
    parser.add_argument(
        "--allowed-origins",
        nargs="*",
        default=["http://localhost:3000", "http://127.0.0.1:3000"],
        help="browser origins allowed to connect (empty list allows any)",
    )
    args = parser.parse_args()
    if args.language == "auto":
        args.language = None

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
