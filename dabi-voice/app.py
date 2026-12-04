"""
dabi-voice/app.py
-----------------
Dabi's mouth. Consumes dabi.tts.ready from the dabi_events exchange,
generates TTS audio via shared TTSService, runs Rhubarb Lip Sync to get
mouth-shape cues, and pushes it all to browser-source overlays over
WebSocket. The overlay page (served at /) plays the audio inside OBS
and animates the avatar.

Pipeline per event:
  text -> TTSService (engine/voice from dabi.json) -> mp3
       -> ffmpeg -> 16 kHz mono wav
       -> rhubarb -r phonetic -> mouth cues (A-H, X)
       -> broadcast {"type": "dabi.speak", text, audio_url, duration, mouth_cues}

If Rhubarb is missing or fails, mouth_cues is null and the overlay falls
back to amplitude-based mouth flapping — the pipeline still speaks.

Also consumes dabi.body from dabi_events: {"x", "y", "seat"} sends Dabi to
a spot, {"home": true} back to his own (twitch-broadcaster's controller does
this when Dabi's shop opens and closes, to put him on the shop's stool).

HTTP:
  GET  /           -> overlay page (add as OBS browser source)
  GET  /audio/...  -> generated audio files
  POST /say        -> {"text": "..."} manual test endpoint (LAN/tailnet only)
  WS   /ws/voice   -> overlay clients (greeted with the current dabi.position)

Chat commands (broadcaster only, consumed from the twitch_events exchange;
coordinates are page pixels — make the OBS browser source fullscreen so they
map 1:1 to screen pixels):
  !dabi <x>, <y>   -> his spot is now (x, y): the avatar's top-left corner,
                      or with ?renderer=3d where his rump goes (he walks there)
  !dabi reset      -> back to DABI_POS_X/Y, or the default spot

.env keys:
  RABBITMQ_URL
  DABI_EXCHANGE     (default: dabi_events)
  TWITCH_EXCHANGE   (default: twitch_events)
  VOICE_HTTP_PORT   (default: 8090)
  RHUBARB_BIN       (default: rhubarb — set to full path if not on PATH)
  RHUBARB_RECOGNIZER (default: phonetic — pocketSphinx is ~4x slower on the Pi)
  DABI_JSON         (default: shared/dabi.json — name/voice config: voice_service, voice, and for
                     opensapi4 also voice_pitch, voice_speed, voice_spellings)
  OPENSAPI4_BIN     (default: opensapi4 — the image sets /opt/opensapi4/opensapi4)
  DABI_POS_X        (optional: initial avatar x in px; needs DABI_POS_Y too)
  DABI_POS_Y        (optional: initial avatar y in px; needs DABI_POS_X too)
"""

import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional, Set

import aio_pika
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv()

# In Docker, shared/ is copied next to app.py; in the repo it lives one level up.
_HERE = os.path.dirname(os.path.abspath(__file__))
SHARED_DIR = next(
    (d for d in (os.path.join(_HERE, "shared"), os.path.join(_HERE, "..", "shared"))
     if os.path.isdir(d)),
    os.path.join(_HERE, "shared"),
)
sys.path.insert(0, SHARED_DIR)
from tts_service import TTSService

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
)
LOGGER = logging.getLogger("dabi-voice")

RABBITMQ_URL    = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
DABI_EXCHANGE   = os.getenv("DABI_EXCHANGE", "dabi_events")
TWITCH_EXCHANGE = os.getenv("TWITCH_EXCHANGE", "twitch_events")
QUEUE_NAME     = "dabi_voice_inbound"
BODY_QUEUE_NAME = "dabi_voice_body"
HTTP_PORT      = int(os.getenv("VOICE_HTTP_PORT", "8090"))
RHUBARB_BIN    = os.getenv("RHUBARB_BIN", "rhubarb")
RHUBARB_RECOGNIZER = os.getenv("RHUBARB_RECOGNIZER", "phonetic")
DABI_JSON      = os.getenv("DABI_JSON", os.path.join(SHARED_DIR, "dabi.json"))

BASE_DIR    = Path(__file__).resolve().parent
OVERLAY_DIR = BASE_DIR / "overlay"
WORK_DIR    = BASE_DIR / "tmp" / "voice"       # scratch: wav, dialog, cues
SERVE_DIR   = BASE_DIR / "tmp" / "serve"       # mp3s served at /audio
AUDIO_MAX_AGE_SECONDS = 900

# ---------------------------------------------------------------------------
# Voice config + services
# ---------------------------------------------------------------------------
with open(DABI_JSON) as f:
    _dabi_cfg = json.load(f)
TTS_ENGINE = _dabi_cfg.get("voice_service", "edge")
TTS_VOICE  = _dabi_cfg.get("voice", "en-GB-RyanNeural")
# opensapi4 only: pitch (Hz), speed (words per minute) and words to respell, e.g. {"Pdgeorge": "P D George"}
TTS_OPTIONS = {
    "pitch": _dabi_cfg.get("voice_pitch"),
    "speed": _dabi_cfg.get("voice_speed"),
    "spellings": _dabi_cfg.get("voice_spellings"),
}

tts = TTSService()

# ---------------------------------------------------------------------------
# Avatar position (page pixels: top-left of the avatar box, or in 3D where
# his rump goes; None = the renderer's default spot). "home" is where !dabi
# (or DABI_POS_X/Y) put him; dabi.body can send him somewhere else for a
# while, e.g. the shop's stool, with seat = how far above the floor that is.
# ---------------------------------------------------------------------------
def _env_position() -> Optional[dict]:
    x, y = os.getenv("DABI_POS_X"), os.getenv("DABI_POS_Y")
    if x is None or y is None:
        return None
    try:
        return {"x": int(x), "y": int(y)}
    except ValueError:
        LOGGER.warning("Ignoring non-integer DABI_POS_X/Y: %r, %r", x, y)
        return None


INITIAL_POSITION = _env_position()
home_position: Optional[dict] = INITIAL_POSITION
avatar_position: Optional[dict] = INITIAL_POSITION   # where he is now: home, or where dabi.body sent him

# "!dabi 1800, 800" / "!dabi 1800 800" / "!dabi reset"
DABI_CMD_RE = re.compile(r"^!dabi\s+(?:(-?\d+)\s*[, ]\s*(-?\d+)|(reset))\s*$", re.I)


def _position_payload(walk: bool = False) -> dict:
    """walk: the 3D renderer walks him there; False (a page just connected) puts him there."""
    p = avatar_position or {}
    return {
        "type": "dabi.position",
        "x": p.get("x"),
        "y": p.get("y"),
        "seat": p.get("seat", 0),
        "walk": walk,
    }


# ---------------------------------------------------------------------------
# WebSocket hub
# ---------------------------------------------------------------------------
connected_clients: Set[WebSocket] = set()


async def broadcast(message: dict) -> None:
    if not connected_clients:
        LOGGER.info("No overlay clients connected — dropping %s", message.get("type"))
        return
    payload = json.dumps(message)
    dead = set()
    for ws in connected_clients:
        try:
            await ws.send_text(payload)
        except Exception:
            dead.add(ws)
    connected_clients.difference_update(dead)


# ---------------------------------------------------------------------------
# Pipeline steps
# ---------------------------------------------------------------------------
async def _run(cmd: list[str], timeout: float) -> tuple[int, str]:
    """Run a subprocess, return (returncode, stderr)."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return -1, f"timed out after {timeout}s"
    return proc.returncode, (stderr or b"").decode(errors="replace")


async def generate_mouth_cues(mp3_path: str, text: str, stem: str) -> Optional[list]:
    """
    mp3 -> wav -> rhubarb -> [{"start": s, "end": e, "value": "A".."H"/"X"}, ...]
    Returns None on any failure (overlay falls back to amplitude mode).
    """
    wav_path    = WORK_DIR / f"{stem}.wav"
    dialog_path = WORK_DIR / f"{stem}.txt"
    cues_path   = WORK_DIR / f"{stem}.json"

    try:
        # 16 kHz mono is what Rhubarb's recognizer wants — also faster on a Pi
        code, err = await _run(
            ["ffmpeg", "-y", "-loglevel", "error",
             "-i", mp3_path, "-ar", "16000", "-ac", "1", str(wav_path)],
            timeout=30,
        )
        if code != 0:
            LOGGER.error("ffmpeg failed: %s", err.strip())
            return None

        # We know the exact text. Only pocketSphinx uses --dialogFile; the
        # phonetic recognizer ignores it, and on the Pi takes ~1.9 s instead of
        # ~8 s per 10 s of speech with the mouth opening at nearly the same times.
        dialog_path.write_text(text)

        code, err = await _run(
            [RHUBARB_BIN, "-f", "json", "-r", RHUBARB_RECOGNIZER,
             "--dialogFile", str(dialog_path),
             "-o", str(cues_path), str(wav_path)],
            timeout=90,
        )
        if code != 0:
            LOGGER.error("rhubarb failed: %s", err.strip())
            return None

        with open(cues_path) as f:
            data = json.load(f)
        cues = data.get("mouthCues")
        LOGGER.info("Rhubarb produced %d mouth cues", len(cues or []))
        return cues

    except FileNotFoundError as e:
        LOGGER.warning("Lip sync unavailable (%s) — falling back to amplitude", e)
        return None
    except Exception as e:
        LOGGER.error("Mouth cue generation failed: %s", e)
        return None
    finally:
        for p in (wav_path, dialog_path, cues_path):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def _cleanup_old_audio() -> None:
    cutoff = time.time() - AUDIO_MAX_AGE_SECONDS
    for p in SERVE_DIR.glob("*.mp3"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


async def speak(text: str) -> Optional[dict]:
    """Full pipeline: text -> audio + cues -> broadcast. Returns the payload."""
    text = (text or "").strip()
    if not text:
        return None

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    SERVE_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_old_audio()

    LOGGER.info("Speaking (%d chars): %s", len(text), text[:80])

    mp3_path, duration = await tts.generate(text, engine=TTS_ENGINE, voice=TTS_VOICE, **TTS_OPTIONS)
    if not mp3_path:
        LOGGER.error("TTS failed, nothing to speak")
        return None

    stem = Path(mp3_path).stem
    cues = await generate_mouth_cues(mp3_path, text, stem)

    # Move the mp3 into the served directory
    serve_path = SERVE_DIR / f"{stem}.mp3"
    os.replace(mp3_path, serve_path)

    payload = {
        "type": "dabi.speak",
        "id": stem,
        "text": text,
        "audio_url": f"/audio/{serve_path.name}",
        "duration": duration,
        "mouth_cues": cues,
    }
    await broadcast(payload)
    return payload


# ---------------------------------------------------------------------------
# RabbitMQ consumers
# ---------------------------------------------------------------------------
async def _handle_tts_ready(data: dict) -> None:
    await speak(str(data.get("text", "")))


async def _handle_chat_message(data: dict) -> None:
    """!dabi <x>, <y> / !dabi reset — broadcaster only."""
    global avatar_position, home_position
    event = data.get("event") or {}
    text = ((event.get("message") or {}).get("text") or "").strip()
    if not text.lower().startswith("!dabi"):
        return

    chatter = event.get("chatter_user_id")
    if not chatter or chatter != event.get("broadcaster_user_id"):
        LOGGER.info("Ignoring !dabi from non-broadcaster %r",
                    event.get("chatter_user_login"))
        return

    m = DABI_CMD_RE.match(text)
    if not m:
        LOGGER.info("Unrecognized !dabi syntax: %r", text)
        return

    if m.group(3):  # reset
        home_position = INITIAL_POSITION
    else:
        home_position = {"x": int(m.group(1)), "y": int(m.group(2))}
    avatar_position = home_position
    LOGGER.info("Avatar position -> %s", avatar_position or "default layout")
    await broadcast(_position_payload(walk=True))


async def _handle_body(data: dict) -> None:
    """dabi.body: {"x", "y", "seat"} sends him to a spot, {"home": true} back home."""
    global avatar_position
    if data.get("home"):
        avatar_position = home_position
    else:
        try:
            avatar_position = {"x": int(data["x"]), "y": int(data["y"]),
                               "seat": max(0, int(data.get("seat") or 0))}
        except (KeyError, TypeError, ValueError):
            LOGGER.warning("Ignoring dabi.body without a usable x and y: %r", data)
            return
    LOGGER.info("Dabi walks to %s", avatar_position or "his default spot")
    await broadcast(_position_payload(walk=True))


async def _consume(queue, wanted_type: str, handler) -> None:
    async with queue.iterator() as queue_iter:
        async for message in queue_iter:
            async with message.process():
                if message.type != wanted_type:
                    continue
                try:
                    data = json.loads(message.body)
                except json.JSONDecodeError:
                    LOGGER.warning("Invalid JSON in %s", wanted_type)
                    continue
                try:
                    await handler(data)
                except Exception as e:
                    LOGGER.error("%s handler failed: %s", wanted_type, e,
                                 exc_info=True)


async def _rabbitmq_consumer() -> None:
    backoff = 2
    while True:
        try:
            LOGGER.info("Connecting to RabbitMQ…")
            connection = await aio_pika.connect_robust(RABBITMQ_URL)
            async with connection:
                # Voice queue: durable, prefetch 1 → lines spoken in order.
                voice_ch = await connection.channel()
                await voice_ch.set_qos(prefetch_count=1)
                dabi_ex = await voice_ch.declare_exchange(
                    DABI_EXCHANGE, aio_pika.ExchangeType.FANOUT, durable=True
                )
                voice_q = await voice_ch.declare_queue(QUEUE_NAME, durable=True)
                await voice_q.bind(dabi_ex)

                # Twitch chat queue: own channel so a slow TTS run can't hold
                # up !dabi; exclusive/server-named so no backlog accumulates
                # while dabi-voice is down.
                twitch_ch = await connection.channel()
                twitch_ex = await twitch_ch.declare_exchange(
                    TWITCH_EXCHANGE, aio_pika.ExchangeType.FANOUT, durable=True
                )
                twitch_q = await twitch_ch.declare_queue(exclusive=True)
                await twitch_q.bind(twitch_ex)

                # Body queue: own channel too, so he sets off while a line is
                # still being voiced. Durable, but anything older than two
                # minutes is dropped: a short restart doesn't lose the shop's
                # walk, and a long one doesn't replay stale ones.
                body_ch = await connection.channel()
                body_ex = await body_ch.declare_exchange(
                    DABI_EXCHANGE, aio_pika.ExchangeType.FANOUT, durable=True
                )
                body_q = await body_ch.declare_queue(
                    BODY_QUEUE_NAME, durable=True, arguments={"x-message-ttl": 120_000}
                )
                await body_q.bind(body_ex)

                backoff = 2
                LOGGER.info("RabbitMQ connected. Waiting for dabi.tts.ready "
                            "+ channel.chat.message + dabi.body…")

                consumers = asyncio.gather(
                    _consume(voice_q, "dabi.tts.ready", _handle_tts_ready),
                    _consume(twitch_q, "channel.chat.message", _handle_chat_message),
                    _consume(body_q, "dabi.body", _handle_body),
                )
                try:
                    await consumers
                finally:
                    consumers.cancel()

        except Exception as e:
            LOGGER.error("RabbitMQ error: %s. Retrying in %ds…", e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------
from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.get_event_loop().create_task(_rabbitmq_consumer())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


app = FastAPI(lifespan=lifespan)


class SayRequest(BaseModel):
    text: str


@app.post("/say")
async def say(req: SayRequest):
    """Manual test endpoint: make Dabi speak without RabbitMQ."""
    payload = await speak(req.text)
    if payload is None:
        return JSONResponse({"ok": False, "error": "TTS failed or empty text"}, status_code=500)
    return {"ok": True, "id": payload["id"], "clients": len(connected_clients)}


@app.post("/debug")
async def client_debug(req: Request):
    """Overlay clients (incl. the OBS browser source) beacon their state
    here so headless playback problems show up in the server log."""
    try:
        info = await req.json()
    except Exception:
        info = {"raw": (await req.body())[:200].decode(errors="replace")}
    LOGGER.info("[client %s] %s", req.client.host if req.client else "?", info)
    return {"ok": True}


@app.get("/healthz")
async def healthz():
    return {"ok": True, "clients": len(connected_clients), "engine": TTS_ENGINE, "voice": TTS_VOICE,
            "pitch": TTS_OPTIONS["pitch"], "speed": TTS_OPTIONS["speed"]}


@app.websocket("/ws/voice")
async def voice_ws(ws: WebSocket):
    await ws.accept()
    await ws.send_text(json.dumps(_position_payload()))
    connected_clients.add(ws)
    LOGGER.info("Overlay client connected (%d total)", len(connected_clients))
    try:
        while True:
            await ws.receive_text()  # keepalive pings from the page; content ignored
    except WebSocketDisconnect:
        pass
    finally:
        connected_clients.discard(ws)
        LOGGER.info("Overlay client disconnected (%d left)", len(connected_clients))


SERVE_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/audio", StaticFiles(directory=str(SERVE_DIR)), name="audio")
app.mount("/", StaticFiles(directory=str(OVERLAY_DIR), html=True), name="overlay")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=HTTP_PORT)
