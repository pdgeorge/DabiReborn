"""
shared/opensapi4_engine.py
--------------------------
The SAPI 4 voices (L&H TruVoice, Microsoft Sam and friends) through OpenSAPI4
(https://github.com/phyce/OpenSAPI4), a native rebuild of those 1990s engines in Go: no Windows, no Wine. Dabi's
voice is TruVoice's "Adult Male #1" (speaker Peter), the Speakonia / Strawberry Clock voice.

The program comes with dabi-voice's Docker image (see dabi-voice/Dockerfile); elsewhere set OPENSAPI4_BIN.

Usage:
    from opensapi4_engine import opensapi4_tts
    path, duration = await opensapi4_tts("Hello!", voice="Peter", filename="out.mp3", pitch=100, speed=160)

It speaks to a WAV and converts it to MP3, so callers get the same format as from the other engines.
"""

import asyncio
import logging
import os
import re
import wave
from pathlib import Path

LOGGER = logging.getLogger(__name__)

OPENSAPI4_BIN = os.getenv("OPENSAPI4_BIN", "opensapi4")


def respell(text: str, spellings: dict | None) -> str:
    """Swap words the voice says wrong for spellings it says right, e.g. {"Pdgeorge": "P D George"}. Whole words,
    any case. Only what's spoken changes; captions keep the original text."""
    for word, spoken in (spellings or {}).items():
        text = re.sub(rf"\b{re.escape(word)}\b", spoken, text, flags=re.IGNORECASE)
    return text


async def _run(cmd: list[str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    _, err = await proc.communicate()
    return proc.returncode, err.decode(errors="replace").strip()


async def opensapi4_tts(
    text: str,
    voice: str = "Peter",
    filename: str = "out.mp3",
    pitch: int | None = None,
    speed: int | None = None,
    spellings: dict | None = None,
) -> tuple[str, int] | tuple[None, None]:
    """Speak `text` into `filename` (MP3). Returns (filename, duration in whole seconds), or (None, None).

    `-untagged` reads backslashes as text: SAPI 4 tags like \\Pit=400\\ or \\Vce=...\\ in a chatter's message
    can't change the voice.
    """
    wav_path = str(Path(filename).with_suffix(".wav"))
    cmd = [OPENSAPI4_BIN, "speak", "-voice", voice, "-untagged", "-output", wav_path]
    if pitch is not None:
        cmd += ["-pitch", str(int(pitch))]
    if speed is not None:
        cmd += ["-speed", str(int(speed))]
    cmd += ["--", respell(text, spellings)]
    try:
        code, err = await _run(cmd)
    except FileNotFoundError:
        LOGGER.error("OpenSAPI4 not found at %s (set OPENSAPI4_BIN)", OPENSAPI4_BIN)
        return None, None
    if code != 0:
        LOGGER.error("OpenSAPI4 failed (%d): %s", code, err)
        return None, None

    try:
        with wave.open(wav_path) as w:
            duration = round(w.getnframes() / w.getframerate())
        code, err = await _run(["ffmpeg", "-y", "-loglevel", "error", "-i", wav_path, "-codec:a", "libmp3lame",
                                "-q:a", "4", filename])
    except (OSError, wave.Error) as e:
        LOGGER.error("OpenSAPI4 gave no usable WAV: %s", e)
        return None, None
    finally:
        try:
            os.remove(wav_path)
        except OSError:
            pass
    if code != 0:
        LOGGER.error("ffmpeg (WAV to MP3) failed: %s", err)
        return None, None

    LOGGER.info("OpenSAPI4 ready: voice=%s, pitch=%s, speed=%s, duration=%ds", voice, pitch, speed, duration)
    return filename, duration
