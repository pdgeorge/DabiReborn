"""
dabi-voice/tests/test_opensapi4.py
----------------------------------
Dabi's voice engine (shared/opensapi4_engine.py): the respellings, and that a missing or failing
OpenSAPI4 gives (None, None) instead of an exception. Speaks for real only when OPENSAPI4_BIN points at
the program (it does in the Docker image).

From dabi-voice/:
    python -m unittest discover tests
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                "shared"))

import opensapi4_engine as eng  # noqa: E402


class RespellTest(unittest.TestCase):
    def test_whole_words_any_case(self):
        sp = {"Pdgeorge": "P D George"}
        self.assertEqual(eng.respell("Thanks, Pdgeorge!", sp), "Thanks, P D George!")
        self.assertEqual(eng.respell("pdgeorge and PDGEORGE", sp), "P D George and P D George")
        self.assertEqual(eng.respell("Pdgeorges", sp), "Pdgeorges")

    def test_nothing_to_respell(self):
        self.assertEqual(eng.respell("Hi chat", None), "Hi chat")


class SpeakTest(unittest.IsolatedAsyncioTestCase):
    async def test_missing_program(self):
        old = eng.OPENSAPI4_BIN
        eng.OPENSAPI4_BIN = "/nonexistent/opensapi4"
        try:
            self.assertEqual(await eng.opensapi4_tts("Hi", filename="x.mp3"), (None, None))
        finally:
            eng.OPENSAPI4_BIN = old

    @unittest.skipUnless(os.path.exists(eng.OPENSAPI4_BIN), "set OPENSAPI4_BIN to speak for real")
    async def test_speaks(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "hi.mp3")
            path, duration = await eng.opensapi4_tts("Hi everyone!", voice="Peter", filename=out, pitch=100,
                                                     speed=160)
            self.assertEqual(path, out)
            self.assertTrue(os.path.getsize(out) > 1000)
            self.assertGreaterEqual(duration, 1)
            self.assertFalse(os.path.exists(os.path.join(d, "hi.wav")))


if __name__ == "__main__":
    unittest.main()
