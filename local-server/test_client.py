"""
Smoke test for server.py: streams raw 16 kHz mono PCM files to the server at
real-time speed, with silence between them, and prints the messages it gets.

    .venv/bin/python test_client.py speech1.pcm speech2.pcm

Make test audio on a Mac with, for example:
    say -v Satu -o a.aiff "Hyvää huomenta kaikille."
    ffmpeg -i a.aiff -ar 16000 -ac 1 -f s16le a.pcm
"""

import argparse
import asyncio
import json
import time

import numpy as np
import websockets

CHUNK = 1600  # 100 ms


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+")
    parser.add_argument("--url", default="ws://localhost:8765")
    parser.add_argument("--gap", type=float, default=1.5, help="seconds of silence between files")
    args = parser.parse_args()

    audio = []
    rng = np.random.default_rng(0)
    for path in args.files:
        audio.append(np.fromfile(path, dtype="<i2"))
        noise = (rng.normal(0, 30, int(16000 * args.gap))).astype("<i2")  # quiet room noise
        audio.append(noise)
    stream = np.concatenate(audio)

    started = time.monotonic()
    async with websockets.connect(args.url, origin="http://localhost:3000") as ws:

        async def reader():
            async for message in ws:
                msg = json.loads(message)
                print(f"{time.monotonic() - started:6.2f}s  {msg}", flush=True)

        reader_task = asyncio.create_task(reader())
        for i in range(0, len(stream), CHUNK):
            await ws.send(stream[i : i + CHUNK].tobytes())
            await asyncio.sleep(CHUNK / 16000)
        await ws.send(json.dumps({"type": "stop"}))
        await reader_task


if __name__ == "__main__":
    asyncio.run(main())
