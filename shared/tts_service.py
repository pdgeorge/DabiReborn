"""
shared/tts_service.py
---------------------
TTS orchestrator. Text in, audio file path + duration out.
Routes to the correct engine based on the engine parameter.

Engines:
  - tiktok  (default)
  - edge
  - opensapi4  (the SAPI 4 voices, e.g. L&H TruVoice; takes pitch, speed and respellings)
  - elevenlabs  (not yet implemented)

Usage:
    from tts_service import TTSService

    tts = TTSService()
    path, duration = await tts.generate("Hello!", engine="tiktok", voice="en_us_001")

    # Or with Dabi's config:
    path, duration = await tts.generate(text, engine=dabi.voice_service, voice=dabi.voice)

    # OpenSAPI4 also takes pitch, speed and words to respell:
    path, duration = await tts.generate(text, engine="opensapi4", voice="Peter", pitch=100, speed=160,
                                        spellings={"Pdgeorge": "P D George"})

    # Caller is responsible for deleting the file after playback.
"""

import logging
import os
import time
from pathlib import Path

LOGGER = logging.getLogger(__name__)

TTS_OUTPUT_DIR = Path("./tmp/tts")


class TTSService:
    def __init__(self):
        self._tiktok = None
        self._edge = None
        self._opensapi4 = None

    async def generate(
        self,
        text: str,
        engine: str = "tiktok",
        voice: str = "en_us_001",
        pitch: int | None = None,
        speed: int | None = None,
        spellings: dict | None = None,
    ) -> tuple[str, int] | tuple[None, None]:
        """
        Generate TTS audio for the given text.

        Args:
            text:   The text to speak.
            engine: TTS engine to use. One of: tiktok, edge, opensapi4.
            voice:  Voice identifier for the chosen engine.
            pitch, speed, spellings: opensapi4 only (the others ignore them). Pitch in Hz and speed in words per
                    minute, in the voice's range; spellings swaps words the voice says wrong for ones it says right.

        Returns:
            (path, duration_seconds) on success
            (None, None) on failure

        Caller is responsible for deleting the file after playback.
        """
        TTS_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = int(time.time() * 1000)
        output_path = str(TTS_OUTPUT_DIR / f"dabi_{timestamp}.mp3")

        LOGGER.info("Generating TTS: engine=%s, voice=%s, chars=%d", engine, voice, len(text))

        if engine == "tiktok":
            return self._generate_tiktok(text, voice, output_path)
        elif engine == "edge":
            return await self._generate_edge(text, voice, output_path)
        elif engine == "opensapi4":
            return await self._generate_opensapi4(text, voice, output_path, pitch, speed, spellings)
        else:
            LOGGER.error("Unknown TTS engine: %s", engine)
            return None, None

    def _generate_tiktok(self, text: str, voice: str, output_path: str):
        session_id = os.getenv("TIKTOK_TOKEN")
        if not session_id:
            LOGGER.error("TIKTOK_TOKEN not set in environment")
            return None, None

        if self._tiktok is None:
            from tiktok_tts import tiktok_tts
            self._tiktok = tiktok_tts

        path, duration = self._tiktok(
            session_id=session_id,
            req_text=text,
            text_speaker=voice,
            filename=output_path,
        )
        if path is None:
            LOGGER.error("TikTok TTS failed for text: %s", text[:50])
            return None, None
        return path, duration

    async def _generate_edge(self, text: str, voice: str, output_path: str):
        if self._edge is None:
            from edge_tts_engine import edge_tts
            self._edge = edge_tts

        path, duration = await self._edge(text=text, voice=voice, filename=output_path)
        if path is None:
            LOGGER.error("Edge TTS failed for text: %s", text[:50])
            return None, None
        return path, duration

    async def _generate_opensapi4(self, text: str, voice: str, output_path: str, pitch, speed, spellings):
        if self._opensapi4 is None:
            from opensapi4_engine import opensapi4_tts
            self._opensapi4 = opensapi4_tts

        path, duration = await self._opensapi4(text=text, voice=voice, filename=output_path, pitch=pitch,
                                               speed=speed, spellings=spellings)
        if path is None:
            LOGGER.error("OpenSAPI4 TTS failed for text: %s", text[:50])
            return None, None
        return path, duration
