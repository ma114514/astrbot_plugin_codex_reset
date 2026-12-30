"""Read-only smoke test of public APIs; sends no AstrBot messages."""

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_codex_reset.client import ENDPOINTS, PARSERS, ResetClient
from astrbot_plugin_codex_reset.models import format_notice, parse_forecast, parse_timeline


async def main() -> int:
    client = ResetClient(proxy=os.environ.get("CODEX_RESET_PROXY", ""))
    try:
        await client.refresh()
        report = {"endpoints": {}, "total_notices": len(client.notices())}
        for name in ENDPOINTS:
            snapshot = client.snapshots.get(name)
            notices = []
            if snapshot and name in PARSERS:
                notices = [r.notice for r in PARSERS[name](snapshot.data, client.now()) if r.notice]
            elif snapshot:
                notices = (
                    parse_timeline(snapshot.data)
                    if name == "timeline"
                    else parse_forecast(snapshot.data, client.now())
                )
            latest = max(notices, key=lambda n: n.at, default=None)
            report["endpoints"][name] = {
                "source": ENDPOINTS[name],
                "fresh": client.fresh(name),
                "notice_count": len(notices),
                "latest_id": latest.id if latest else None,
                "has_original": bool(latest.original) if latest else None,
                "preview": format_notice(latest, now=client.now()) if latest else None,
                "error": client.errors.get(name),
            }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if all(client.fresh(name) for name in ENDPOINTS) else 1
    finally:
        await client.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
