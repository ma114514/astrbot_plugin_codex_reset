"""SQLite state outside the plugin source directory; no legacy migrations."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .client import Snapshot
from .models import Notice
from .subscriptions import PRODUCTS, Subscription


class ResetStore:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "state.sqlite3"
        with closing(self._connect()) as conn, conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    umo TEXT PRIMARY KEY, subscribed_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS product_rules (
                    umo TEXT NOT NULL, product TEXT NOT NULL, since REAL, watch_since REAL,
                    PRIMARY KEY (umo, product),
                    FOREIGN KEY (umo) REFERENCES subscriptions(umo) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS receipts (
                    umo TEXT NOT NULL, kind TEXT NOT NULL, event_id TEXT NOT NULL,
                    PRIMARY KEY (umo, kind, event_id),
                    FOREIGN KEY (umo) REFERENCES subscriptions(umo) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS snapshots (
                    endpoint TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    fetched_at REAL NOT NULL, expires_at REAL NOT NULL
                );
            """)

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def subscriptions(self) -> dict[str, dict[str, Subscription]]:
        # 会话的默认订阅覆盖两种产品。仅保存偏离默认设置的规则，since 为空表示已退订。
        with closing(self._connect()) as conn:
            result = {
                umo: {p: Subscription(start, start) for p in PRODUCTS}
                for umo, start in conn.execute("SELECT umo, subscribed_at FROM subscriptions")
            }
            for umo, product, since, watch in conn.execute(
                "SELECT umo, product, since, watch_since FROM product_rules"
            ):
                if since is None:
                    result[umo].pop(product, None)
                else:
                    result[umo][product] = Subscription(since, watch)
            return result

    def save_subscriptions(
        self, umo: str, choices: dict[str, Subscription], baseline: list[Notice]
    ) -> None:
        """一次事务保存偏好、清理已退订产品的回执并记录订阅时可见的历史。"""
        with closing(self._connect()) as conn, conn:
            if not choices:
                conn.execute("DELETE FROM subscriptions WHERE umo=?", (umo,))
                return
            start = min(rule.since for rule in choices.values())
            conn.execute(
                """INSERT INTO subscriptions VALUES (?, ?)
                ON CONFLICT(umo) DO UPDATE SET subscribed_at=excluded.subscribed_at""",
                (umo, start),
            )
            conn.execute("DELETE FROM product_rules WHERE umo=?", (umo,))
            for product in PRODUCTS:
                rule = choices.get(product)
                if rule == Subscription(start, start):
                    continue
                conn.execute(
                    "INSERT INTO product_rules VALUES (?, ?, ?, ?)",
                    (
                        umo,
                        product,
                        rule.since if rule else None,
                        rule.watch_since if rule else None,
                    ),
                )
                if not rule:
                    prefix = "gemini." if product == "Gemini" else ""
                    conn.executemany(
                        "DELETE FROM receipts WHERE umo=? AND kind=?",
                        [
                            (umo, quiet + prefix + phase)
                            for quiet in ("", "baseline.")
                            for phase in ("watch", "reset", "withdrawal")
                        ],
                    )
            # 订阅起点已有的公告不推送，也不能作为发送更正的依据。
            conn.executemany(
                "INSERT OR IGNORE INTO receipts VALUES (?, ?, ?)",
                [
                    (umo, "baseline." + kind, event_id)
                    for item in baseline
                    for kind, event_id in item.keys
                ],
            )

    @staticmethod
    def _seen(conn, umo: str, notice: Notice) -> bool:
        phase, _ = notice.key
        prefix = "gemini." if notice.product == "Gemini" else ""
        phases = [phase]
        if notice.kind == "watch":
            phases.extend([prefix + "reset", prefix + "withdrawal"])
        # Use the same aliases for a pre-existing notice and for a sent one, but
        # never promote subscription baselines to delivery receipts.
        phases.extend(["baseline." + p for p in phases])
        ids = (notice.id, *notice.aliases)

        def matches(kind):
            return any(
                conn.execute(
                    "SELECT 1 FROM receipts WHERE umo=? AND kind=? AND event_id=?",
                    (umo, kind, event_id),
                ).fetchone()
                for event_id in ids
            )

        for kind in phases:
            if matches(kind):
                if notice.aliases:
                    conn.executemany(
                        "INSERT OR IGNORE INTO receipts VALUES (?, ?, ?)",
                        [(umo, kind, alias) for alias in ids],
                    )
                return True
        if notice.kind == "withdrawal":
            if notice.withdraws_watch_only and matches(prefix + "reset"):
                return True
            return not any(matches(prefix + k) for k in ("watch", "reset"))
        return False

    def seen(self, umo: str, notice: Notice) -> bool:
        with closing(self._connect()) as conn, conn:
            return self._seen(conn, umo, notice)

    def pending(self, candidates: dict[str, list[Notice]]) -> dict[str, list[Notice]]:
        """Prepare the whole round in one transaction before starting any IM calls."""
        with closing(self._connect()) as conn, conn:
            return {
                umo: [n for n in items if not self._seen(conn, umo, n)]
                for umo, items in candidates.items()
            }

    def mark_sent(self, umo: str, notice: Notice) -> None:
        with closing(self._connect()) as conn, conn:
            if notice.kind == "reset":
                # A confirmation after a cancelled watch can itself be revoked later.
                phase = "gemini.withdrawal" if notice.product == "Gemini" else "withdrawal"
                conn.executemany(
                    "DELETE FROM receipts WHERE umo=? AND kind=? AND event_id=?",
                    [(umo, phase, event_id) for _, event_id in notice.keys],
                )
            conn.executemany(
                "INSERT OR IGNORE INTO receipts VALUES (?, ?, ?)",
                [(umo, *key) for key in notice.keys],
            )

    def save_snapshot(self, endpoint: str, snapshot: Snapshot) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO snapshots VALUES (?, ?, ?, ?)",
                (
                    endpoint,
                    json.dumps(snapshot.data, ensure_ascii=False),
                    snapshot.fetched_at,
                    snapshot.expires_at,
                ),
            )

    def snapshots(self) -> dict[str, Snapshot]:
        with closing(self._connect()) as conn:
            return {
                name: Snapshot(json.loads(payload), fetched, expires)
                for name, payload, fetched, expires in conn.execute("SELECT * FROM snapshots")
            }
