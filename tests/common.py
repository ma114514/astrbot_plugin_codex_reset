"""Small public-contract fixtures, deliberately excluding classifier internals."""

import datetime as dt
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
NOW = dt.datetime(2026, 10, 23, 7, tzinfo=dt.timezone.utc).timestamp()


def iso(value=NOW):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()


def reset_row(event_id="one", at=NOW, **changes):
    return {
        "id": event_id,
        "group": "reset",
        "confirmed": True,
        "announced_at": iso(at),
        "summary": "Reset &amp; enjoy",
        "url": "https://x.com/example/status/1",
        **changes,
    }


def timeline(*rows):
    return {"updated_at": iso(), "events": list(rows)}


def forecast(event_id="one", at=NOW, **changes):
    return {
        "updated_at": iso(),
        "latest_alert": {
            "id": event_id,
            "kind": "watch",
            "state": "active",
            "source_at": iso(at),
            "summary": "Coming soon",
            "url": "https://x.com/example/status/1",
            "window": {"end_at": iso(NOW + 7200)},
            **changes,
        },
    }


def next_event(post="111", state="announced", at=NOW, confirmed=None, **changes):
    evidence = [
        {
            "postId": post,
            "sourceUrl": "https://x.com/official/status/" + post,
            "publishedAt": iso(at),
        }
    ]
    if confirmed is not None:
        evidence.append(
            {
                "postId": "222",
                "sourceUrl": "https://x.com/team/status/222",
                "publishedAt": iso(confirmed),
            }
        )
    return {
        "eventType": "extra_public_reset",
        "eventId": "antigravity-" + post,
        "revision": 1,
        "modelScope": {"kind": "explicit_models", "models": ["Gemini"], "gemini": True},
        "lifecycle": state,
        "announcementAt": iso(at),
        "confirmedAt": iso(confirmed) if confirmed is not None else None,
        "expiresAt": iso(at + 7200),
        "affectedUsers": "all_users",
        "affectedPlans": [],
        "evidence": evidence,
        **changes,
    }


def next_data(*rows, now=NOW):
    return {
        "schemaVersion": "1.0",
        "productId": "antigravity",
        "dataAsOf": iso(now),
        "events": list(rows),
    }


def gem_event(post="111", at=NOW, **changes):
    return {
        "id": "row-" + post,
        "kind": "reset",
        "posted_at": iso(at),
        "models": ["Gemini"],
        "source": {"id": post, "url": "https://x.com/official/status/" + post},
        "related": [],
        **changes,
    }


def gem_data(*rows, now=NOW):
    return {"generated_at": iso(now), "data": list(rows)}
