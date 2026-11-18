"""Transcribe short mono PCM clips with an optional, operator-configured CPU worker."""
import asyncio
import io
import os
from pathlib import Path
import sys
import wave


RATE = 16_000
MAX_SECONDS = 10
MAX_BYTES = MAX_SECONDS * RATE * 2
_busy = asyncio.Lock()


async def transcribe_request(request):
    from fastapi import HTTPException
    from .. import config
    if request.headers.get("authorization") or request.headers.get("content-type") != "application/octet-stream":
        raise HTTPException(403, "Use the operator microphone")
    python = Path(config.ASR_PYTHON)
    model = Path(config.ASR_MODEL)
    if not (python.is_absolute() and python.is_file() and model.is_absolute() and (model / "model.bin").is_file()):
        raise HTTPException(503, "Configure a local ASR interpreter and model")
    if _busy.locked():
        raise HTTPException(409, "The speech recognizer is busy")
    async with _busy:
        samples = bytearray()
        try:
            async with asyncio.timeout(12):
                async for chunk in request.stream():
                    if len(samples) + len(chunk) > MAX_BYTES:
                        raise HTTPException(413, "Voice clip is too long")
                    samples.extend(chunk)
        except TimeoutError:
            raise HTTPException(408, "Voice upload timed out")
        if not samples or len(samples) % 2:
            raise HTTPException(422, "Expected signed 16-bit mono audio")
        env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "LD_LIBRARY_PATH") if k in os.environ}
        try:
            proc = await asyncio.create_subprocess_exec(
                str(python), "-I", __file__, str(model), stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env)
        except OSError as error:
            raise HTTPException(503, "The configured local speech interpreter could not start") from error
        try:
            output, _ = await asyncio.wait_for(proc.communicate(samples), timeout=60)
        except TimeoutError:
            raise HTTPException(504, "Local speech recognition timed out")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise HTTPException(503, "Local speech recognition failed")
        return {"transcript": output.decode("utf-8").strip()}


def recognize(model):
    from faster_whisper import WhisperModel
    samples = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not samples or len(samples) > MAX_BYTES or len(samples) % 2:
        raise ValueError("invalid PCM length")
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", ""))
        wav.writeframes(samples)
    audio.seek(0)
    recognizer = WhisperModel(model, device="cpu", compute_type="int8", local_files_only=True)
    parts, _ = recognizer.transcribe(audio, language="zh", vad_filter=True, condition_on_previous_text=False)
    text = "".join(p.text for p in parts).strip()
    from opencc import OpenCC
    print(OpenCC("t2s").convert(text))


if __name__ == "__main__":
    recognize(sys.argv[1])
