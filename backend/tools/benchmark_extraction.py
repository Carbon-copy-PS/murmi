"""Replay the synthetic transcript through extract_statements in 20 s windows.

    python -m backend.tools.benchmark_extraction --minutes 60 --model gpt-4o-mini

Needs a real OPENAI_API_KEY. Prints call count, total tokens, estimated
cost (CHF) and claim count.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from backend.app.analysis import AnalysisService
from backend.app.plans import estimate_cost_chf

FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "transcript_120min.json"
WINDOW_SECONDS = 20


def real_key_present() -> bool:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    return bool(key) and key != "your-key-here"


def windows(turns: list[dict], minutes: int) -> list[list[dict]]:
    """Fixed 20 s windows by elapsed time, including empty ones, up to the cutoff."""
    limit = minutes * 60
    count = -(-limit // WINDOW_SECONDS)
    out: list[list[dict]] = [[] for _ in range(count)]
    for turn in turns:
        if turn["t"] < limit:
            out[int(turn["t"] // WINDOW_SECONDS)].append(turn)
    return out


async def run(minutes: int, model: str, service: AnalysisService | None = None) -> dict:
    service = service or AnalysisService()
    turns = json.loads(FIXTURE.read_text())
    existing: list[str] = []
    calls = 0
    failed = 0
    usages: list = []
    for window in windows(turns, minutes):
        if not window:
            continue
        entries = [{"speaker": t["speaker"], "text": t["text"]} for t in window]
        token = service.begin_usage()
        try:
            existing.extend(await service.extract_statements(entries, existing))
        finally:
            window_usage = service.end_usage(token)
        # extract_statements swallows API errors, so success means a usage row exists.
        if window_usage:
            calls += 1
            usages.extend(window_usage)
        else:
            failed += 1
    # Cost is estimated for the requested model on the observed token counts.
    priced = [(model, p, c) for _m, p, c in usages]
    return {
        "calls": calls,
        "windows_failed": failed,
        "total_tokens": sum(p + c for _m, p, c in usages),
        "est_cost_chf": round(estimate_cost_chf(priced, minutes * 60, "gpt-4o-transcribe"), 4),
        "claims": len(existing),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--minutes", type=int, choices=[15, 60, 120], required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args(argv)
    if not real_key_present():
        print("error: OPENAI_API_KEY must be a real key to run the benchmark", file=sys.stderr)
        return 2
    os.environ["ANALYSIS_MODEL_STANDARD"] = args.model
    result = asyncio.run(run(args.minutes, args.model))
    for key, value in result.items():
        print(f"{key}: {value}")
    if result["windows_failed"]:
        print(f"error: {result['windows_failed']} window(s) produced no usage", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
