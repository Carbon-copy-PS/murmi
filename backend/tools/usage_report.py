"""Per-session usage report.

    python -m backend.tools.usage_report --since 2026-11-01

Columns: session_id, owner, stream_minutes, billed_minutes,
llm_tokens_by_model, est_cost_chf. Reads usage_events from Postgres.
Usage events from the v1 ledger carry no model name, so LLM tokens
appear under "unattributed" until per-model metering is wired in.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.app.db import Database, HostRow, UsageEventRow
from backend.app.plans import AUDIO_TOKENS_PER_MINUTE, COST_TABLE, estimate_cost_chf

COLUMNS = [
    "session_id",
    "owner",
    "stream_minutes",
    "billed_minutes",
    "llm_tokens_by_model",
    "est_cost_chf",
]


def build_rows(events: list[tuple[str, str, str, int]]) -> list[dict]:
    """events: (session_id, owner, kind, tokens)."""
    sessions: dict[str, dict] = defaultdict(
        lambda: {"owner": "", "audio": 0, "llm": 0}
    )
    for session_id, owner, kind, tokens in events:
        row = sessions[session_id or "-"]
        row["owner"] = owner or row["owner"]
        row["audio" if kind == "audio" else "llm"] += int(tokens)
    rows = []
    transcription_model = os.environ.get(
        "TRANSCRIPTION_MODELS", "gpt-4o-transcribe"
    ).split(",")[0].strip()
    for session_id, row in sorted(sessions.items()):
        stream_minutes = row["audio"] / AUDIO_TOKENS_PER_MINUTE
        billed_minutes = (row["audio"] + row["llm"]) / AUDIO_TOKENS_PER_MINUTE
        # Assume the default analysis model's input rate for unattributed tokens.
        default_model = next(iter(COST_TABLE))
        cost = estimate_cost_chf(
            [(default_model, 0, row["llm"])], stream_minutes * 60, transcription_model
        )
        rows.append(
            {
                "session_id": session_id,
                "owner": row["owner"],
                "stream_minutes": round(stream_minutes, 1),
                "billed_minutes": round(billed_minutes, 1),
                "llm_tokens_by_model": json.dumps({"unattributed": row["llm"]}),
                "est_cost_chf": round(cost, 4),
            }
        )
    return rows


def format_rows(rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().rstrip("\n")


async def fetch_events(since: datetime) -> list[tuple[str, str, str, int]]:
    db = Database()
    if not db.enabled:
        raise SystemExit("POSTGRES_HOST is not set; nothing to report on.")
    engine = create_async_engine(db._url())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as session:
            result = await session.execute(
                select(
                    UsageEventRow.session_id,
                    HostRow.email,
                    UsageEventRow.kind,
                    UsageEventRow.tokens,
                )
                .join(HostRow, HostRow.id == UsageEventRow.host_id)
                .where(UsageEventRow.created_at >= since)
            )
            return [(r[0] or "", r[1], r[2], r[3]) for r in result.all()]
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", required=True, help="YYYY-MM-DD")
    args = parser.parse_args(argv)
    since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    events = asyncio.run(fetch_events(since))
    print(format_rows(build_rows(events)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
