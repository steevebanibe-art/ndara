"""Before the goodbye, the caller hears what the others have said."""
from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from ndara.voice.script import so_far
from tests.voice_fakes import Call

SENTENCE = ("Before you go: so far, four callers out of five say they pay more for the same "
            "food.")


class TheSentence(unittest.TestCase):
    def test_nothing_is_said_while_there_is_little_to_say(self):
        self.assertEqual(so_far({}, "en"), "")
        self.assertEqual(so_far({"more": 4, "same": 0, "less": 0}, "en"), "")
        self.assertEqual(so_far({"more": 1, "same": 9, "less": 0}, "en"), "")

    def test_the_numbers_are_said_in_words(self):
        self.assertEqual(so_far({"more": 4, "same": 1, "less": 0}, "en"), SENTENCE)
        self.assertIn("quatre appelants sur cinq", so_far({"more": 4, "same": 1}, "fr"))


class TheGoodbye(unittest.IsolatedAsyncioTestCase):
    async def _to_the_end(self, call):
        await call.agree()
        for keys in ("4#", "1", "90#", "1", "2", "2", "#"):
            await call.press(keys)

    async def test_it_gives_back_what_the_others_said(self):
        async with Call() as call:
            call.desk.counts = AsyncMock(return_value={"more": 4, "same": 1, "less": 0})
            await self._to_the_end(call)
            self.assertIn(SENTENCE, await call.say("No."))

    async def test_it_is_silent_for_the_first_callers(self):
        async with Call() as call:
            await self._to_the_end(call)
            self.assertEqual(await call.desk.counts("price_change"),
                             {"more": 1, "same": 0, "less": 0})
            self.assertNotIn("Before you go", await call.say("No."))


if __name__ == "__main__":
    unittest.main()
