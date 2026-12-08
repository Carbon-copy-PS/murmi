import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import asyncio
import json
import unittest
from unittest import mock

from backend.app.analysis import AnalysisService
from backend.tools import benchmark_extraction as bench


class _Service(AnalysisService):
    def __init__(self, fail_every=None):
        super().__init__()
        self.fail_every = fail_every
        self.n = 0

    async def extract_statements(self, entries, existing, topic=None, language=None):
        self.n += 1
        if self.fail_every and self.n % self.fail_every == 0:
            return []  # mimics swallowed API error: no usage recorded
        self._note_chat_usage(
            type("R", (), {"model": "gpt-4o-mini", "usage": type("U", (), {"prompt_tokens": 10, "completion_tokens": 5})(), "choices": []})()
        )
        return ["claim"]


class WindowTests(unittest.TestCase):
    def test_windows_cover_all_turns_up_to_cutoff(self):
        turns = json.loads(bench.FIXTURE.read_text())
        for minutes in (15, 60, 120):
            ws = bench.windows(turns, minutes)
            self.assertEqual(len(ws), minutes * 60 // 20)
            expected = [t for t in turns if t["t"] < minutes * 60]
            self.assertEqual([t for w in ws for t in w], expected)


class RunTests(unittest.TestCase):
    def test_success_counts_calls(self):
        r = asyncio.run(bench.run(15, "gpt-4o-mini", _Service()))
        self.assertEqual(r["windows_failed"], 0)
        self.assertEqual(r["calls"], 30)
        self.assertEqual(r["total_tokens"], 30 * 15)

    def test_failed_calls_are_counted_and_exit_nonzero(self):
        r = asyncio.run(bench.run(15, "gpt-4o-mini", _Service(fail_every=3)))
        self.assertEqual(r["windows_failed"], 10)
        self.assertEqual(r["calls"], 20)
        with mock.patch.object(bench, "real_key_present", return_value=True), \
                mock.patch.object(bench, "run", mock.AsyncMock(return_value=r)):
            self.assertEqual(bench.main(["--minutes", "15", "--model", "x"]), 1)


if __name__ == "__main__":
    unittest.main()
