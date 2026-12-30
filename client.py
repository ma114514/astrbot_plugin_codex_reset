"""Separate caches and cooldowns for each public quota endpoint."""

import asyncio
import datetime as dt
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import aiohttp

from .gemini import Record, link_previous, merge_records, parse_gemini, parse_next
from .models import (
    DAY,
    GEMINI,
    SOURCE,
    Notice,
    codex_withdrawals,
    parse_forecast,
    parse_timeline,
    timestamp,
)

USER_AGENT = (
    "astrbot_plugin_codex_reset/0.4.0 (+https://github.com/ma114514/astrbot_plugin_codex_reset)"
)
ENDPOINTS = {
    "timeline": SOURCE + "api/timeline?group=reset&locale=zh",
    "forecast": SOURCE + "api/forecast?locale=zh&tz=Asia%2FShanghai",
    "nextreset": "https://nextreset.org/api/v1/antigravity/events.json",
    "geminireset": GEMINI + "api/v1/resets.json",
}
FEEDS = {"Codex": ("timeline", "forecast"), "Gemini": ("nextreset", "geminireset")}
LABELS = {
    "timeline": "Codex 确认",
    "forecast": "Codex 预告",
    "nextreset": "NextReset",
    "geminireset": "GeminiReset",
}
PARSERS = {"nextreset": parse_next, "geminireset": parse_gemini}
MINIMUM = {name: 300 if name == "nextreset" else 60 for name in ENDPOINTS}


class FetchError(ValueError):
    """A safe diagnostic whose text contains no server body or proxy secrets."""


@dataclass
class Snapshot:
    data: dict
    fetched_at: float
    expires_at: float
    verified: bool = False


class ResetClient:
    def __init__(self, timeout: int = 20, proxy: str = "", now=time.time):
        self.now = now
        self.timeout = timeout
        self.proxy = proxy.strip() or None
        if self.proxy:
            try:
                parsed = urlsplit(self.proxy)
                valid = parsed.scheme in {"http", "https"} and parsed.hostname and parsed.port
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("HTTP 代理地址无效，请填写 http(s)://主机:端口")
        self.snapshots: dict[str, Snapshot] = {}
        self.errors: dict[str, str] = {}
        self.next_allowed = dict.fromkeys(ENDPOINTS, 0.0)
        self._failures = dict.fromkeys(ENDPOINTS, 0)
        self._locks = {name: asyncio.Lock() for name in ENDPOINTS}
        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    def restore(self, snapshots: dict[str, Snapshot]) -> None:
        self.snapshots = snapshots
        for name, item in snapshots.items():
            self.next_allowed[name] = item.fetched_at + MINIMUM[name]

    def notices(
        self, *, fresh_only: bool = True, include_withdrawals: bool = False
    ) -> list[Notice]:
        now = self.now()
        notices = []
        records = []
        withdrawn = {}
        known_resets = set()
        for name, snapshot in self.snapshots.items():
            usable = not fresh_only or self.fresh(name)
            if name in PARSERS:
                for record in PARSERS[name](snapshot.data, now):
                    if usable:
                        records.append(record)
                    else:
                        # Stale evidence can link IDs and suppress obsolete alerts, never emit one.
                        records.append(
                            Record(record.ids, None, record.priority if record.priority >= 3 else 0)
                        )
            else:
                is_forecast = name == "forecast"
                for change in codex_withdrawals(snapshot.data, forecast=is_forecast):
                    if change.at > now:
                        continue
                    # A retracted timeline record carries more information than
                    # a cancelled forecast, regardless of the response order.
                    previous = withdrawn.get(change.id)
                    if usable and (previous is None or not is_forecast):
                        withdrawn[change.id] = change
                    elif not usable:
                        withdrawn.setdefault(change.id, None)
                if name == "timeline":
                    resets = parse_timeline(snapshot.data)
                    known_resets.update(n.id for n in resets if n.at <= now)
                    if usable:
                        notices.extend(resets)
                elif usable:
                    notices.extend(parse_forecast(snapshot.data, now))
        notices = [n for n in notices if n.kind != "watch" or n.id not in withdrawn]
        if include_withdrawals:
            notices.extend(
                n
                for n in withdrawn.values()
                if n is not None and not (n.withdraws_watch_only and n.id in known_resets)
            )
        notices.extend(merge_records(records, include_withdrawals=include_withdrawals))
        confirmed = {(n.product, n.id) for n in notices if n.kind == "reset" and n.at <= now}
        return sorted(
            (
                n
                for n in notices
                if n.at <= now and (n.kind == "reset" or (n.product, n.id) not in confirmed)
            ),
            key=lambda n: (n.at, n.kind, n.id),
        )

    def fresh(self, name: str) -> bool:
        item = self.snapshots.get(name)
        return bool(
            item and item.verified and item.expires_at > self.now() and name not in self.errors
        )

    @staticmethod
    def _expiry(value: str | None, now: float) -> float:
        if value is None:
            return now + 60
        try:
            number = float(value)
            return number / 1000 if number > 100_000_000_000 else number
        except ValueError:
            return timestamp(value)

    @staticmethod
    def _retry_after(value: str | None, now: float) -> float:
        if value is None:
            return 60
        try:
            return max(60, float(value))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(value)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone.utc)
                return max(60, parsed.timestamp() - now)
            except (ValueError, TypeError, OverflowError):
                return 60

    async def _get(self, name: str) -> tuple[dict, str | None]:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                trust_env=False,
            )
        async with self._session.get(ENDPOINTS[name], proxy=self.proxy) as response:
            if response.status == 429:
                delay = self._retry_after(response.headers.get("Retry-After"), self.now())
                self.next_allowed[name] = max(self.next_allowed[name], self.now() + delay)
                raise FetchError("HTTP 429：请求受限，将遵守 Retry-After 后重试")
            if response.status != 200:
                raise FetchError(f"HTTP {response.status}：数据源暂不可用")
            return await response.json(), response.headers.get("x-published-expires-at")

    async def fetch(self, name: str) -> Snapshot | None:
        async with self._locks[name]:
            if self._closed or self.now() < self.next_allowed[name]:
                return self.snapshots.get(name)
            self.next_allowed[name] = self.now() + MINIMUM[name]
            try:
                data, expiry = await self._get(name)
                if name in PARSERS:
                    if not isinstance(data, dict):
                        raise ValueError("数据格式不符")
                    field = "dataAsOf" if name == "nextreset" else "generated_at"
                    updated = timestamp(data.get(field))
                    expires_at = min(updated + DAY, self.now() + MINIMUM[name])
                else:
                    expires_at = self._expiry(expiry, self.now())
                if expires_at <= self.now():
                    raise FetchError("站点发布快照已过期")
                if name == "timeline":
                    parse_timeline(data)
                elif name == "forecast":
                    parse_forecast(data, self.now())
                else:
                    if name == "nextreset":
                        last = self.snapshots.get(name)
                        if last and timestamp(last.data["dataAsOf"]) > updated:
                            raise FetchError("NextReset 返回了更早的快照，等待重试")
                        data = link_previous(data, last.data if last else None)
                    PARSERS[name](data, self.now())
                snapshot = Snapshot(data, self.now(), expires_at, verified=True)
                self.snapshots[name] = snapshot
                self.errors.pop(name, None)
                self._failures[name] = 0
            except asyncio.CancelledError:
                raise
            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                TimeoutError,
                ValueError,
                TypeError,
                OverflowError,
            ) as exc:
                # Never echo exception text: proxy URLs can contain credentials.
                self._failures[name] += 1
                delay = min(900, 60 * 2 ** min(self._failures[name] - 1, 4))
                self.next_allowed[name] = max(self.next_allowed[name], self.now() + delay)
                self.errors[name] = (
                    str(exc)
                    if isinstance(exc, FetchError)
                    else "获取失败（超时、网络异常或数据无效），等待重试"
                )
            return self.snapshots.get(name)

    async def refresh(self, names: tuple[str, ...] = tuple(ENDPOINTS)) -> None:
        await asyncio.gather(*(self.fetch(name) for name in names))

    async def close(self) -> None:
        self._closed = True
        async with AsyncExitStack() as stack:
            for lock in self._locks.values():
                await stack.enter_async_context(lock)
            if self._session is not None:
                await self._session.close()
