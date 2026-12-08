import os

os.environ["POSTGRES_HOST"] = ""
os.environ["HOST_AUTH_SECRET"] = "test-secret"

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from backend.app.analysis import AnalysisService
from backend.app.plans import COST_TABLE, estimate_cost_chf


def _response(model, prompt, completion, content="{}"):
    return SimpleNamespace(
        model=model,
        usage=SimpleNamespace(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
        ),
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
    )


class UsageTelemetryTests(unittest.TestCase):
    def test_end_usage_returns_per_model_rows(self):
        service = AnalysisService()
        token = service.begin_usage()
        service._note_chat_usage(_response("gpt-4o-mini", 100, 20))
        self.assertEqual(service.end_usage(token), [("gpt-4o-mini", 100, 20)])

    def test_end_usage_keeps_one_row_per_call(self):
        service = AnalysisService()
        token = service.begin_usage()
        service._note_chat_usage(_response("gpt-4o-mini", 10, 2))
        service._note_chat_usage(_response("gpt-4.1-mini", 30, 4))
        self.assertEqual(
            service.end_usage(token),
            [("gpt-4o-mini", 10, 2), ("gpt-4.1-mini", 30, 4)],
        )

    def test_estimate_cost_for_one_hour_audio_only(self):
        cost = estimate_cost_chf([], 3600, "gpt-4o-transcribe")
        self.assertGreater(cost, 0.30)
        self.assertLess(cost, 0.40)

    def test_estimate_cost_includes_llm_tokens(self):
        self.assertIn("gpt-4o-mini", COST_TABLE)
        cost = estimate_cost_chf([("gpt-4o-mini", 1_000_000, 1_000_000)], 0, "gpt-4o-transcribe")
        in_usd, out_usd = COST_TABLE["gpt-4o-mini"]
        self.assertAlmostEqual(cost, (in_usd + out_usd) * 0.9, places=4)

    def test_fixture_is_synthetic_120_minute_transcript(self):
        path = Path(__file__).parent / "fixtures" / "transcript_120min.json"
        turns = json.loads(path.read_text())
        self.assertEqual(len(turns), 240)
        self.assertLess(path.stat().st_size, 300_000)
        self.assertTrue(all({"speaker", "text", "t"} <= set(t) for t in turns))


if __name__ == "__main__":
    unittest.main()
