"""Public API parsing and plain-text messages; no account or classifier data."""

import datetime as dt
import html
import math
from dataclasses import dataclass, replace

SOURCE = "https://codex-reset.com/"
NEXT = "https://nextreset.org/antigravity-reset/"
GEMINI = "https://geminireset.com/"
DAY = 86400
BEIJING = dt.timezone(dt.timedelta(hours=8))


def timestamp(value: object) -> float:
    if not isinstance(value, str):
        raise ValueError("时间字段必须为带时区的 ISO 8601 字符串")
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("时间字段缺少时区")
    return parsed.timestamp()


def local_time(value: float) -> str:
    return dt.datetime.fromtimestamp(value, BEIJING).strftime("%Y-%m-%d %H:%M:%S 北京时间")


@dataclass(frozen=True)
class Notice:
    kind: str
    id: str
    at: float
    original: str
    url: str | None = None
    end_at: float | None = None
    pending: str | None = None
    source: str = SOURCE
    aliases: tuple[str, ...] = ()
    scope: str = ""
    expected_at: float | None = None
    deadline: bool = False
    announcement_only: bool = False
    withdraws_watch_only: bool = False

    @property
    def product(self) -> str:
        return "Codex" if self.source == SOURCE else "Gemini"

    @property
    def key(self) -> tuple[str, str]:
        phase = self.kind if self.product == "Codex" else "gemini." + self.kind
        return phase, self.id

    @property
    def keys(self) -> list[tuple[str, str]]:
        return [(self.key[0], event_id) for event_id in (self.id, *self.aliases)]


def _notice(row: dict, kind: str, at: str) -> Notice:
    event_id = row.get("id")
    summary = row.get("summary")
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("公告缺少事件 ID")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("公告缺少摘要")
    url = row.get("url")
    if url is not None and (not isinstance(url, str) or not url.startswith("https://")):
        raise ValueError("公告链接无效")
    return Notice(kind, event_id, timestamp(row.get(at)), html.unescape(summary), url)


def _withdrawn(row: dict) -> bool:
    return any(
        row.get(k) in ("cancelled", "withdrawn", "retracted")
        for k in ("announcement_state", "state")
    )


def codex_withdrawals(data: dict, *, forecast: bool) -> list[Notice]:
    """缺少公告、预告过期和一般文字更正都不是撤回信号。"""
    rows = [data["latest_alert"]] if forecast else data["events"]
    key, expected = ("kind", "watch") if forecast else ("group", "reset")
    results = []
    for row in rows:
        if not row or not _withdrawn(row):
            continue
        if row.get(key) != expected:
            continue
        event_id = row.get("id")
        if not isinstance(event_id, str) or not event_id:
            continue
        url = row.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            url = None
        results.append(
            Notice(
                "withdrawal",
                event_id,
                timestamp(data["updated_at"]),
                "",
                url,
                scope="来源已撤回这条预告。" if forecast else "来源已撤回或取消这次重置。",
                withdraws_watch_only=forecast,
            )
        )
    return results


def parse_timeline(data: dict) -> list[Notice]:
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise ValueError("timeline 响应缺少 events 数组")
    timestamp(data.get("updated_at"))
    notices = []
    for row in data["events"]:
        if not isinstance(row, dict):
            raise ValueError("timeline 公告必须为对象")
        if row.get("group") == "reset" and row.get("confirmed") is True and not _withdrawn(row):
            clock = next((k for k in ("confirmed_at", "observed_at") if row.get(k)), "announced_at")
            notices.append(
                replace(_notice(row, "reset", clock), announcement_only=clock == "announced_at")
            )
    return sorted(notices, key=lambda item: (item.at, item.id))


def parse_forecast(data: dict, now: float) -> list[Notice]:
    if not isinstance(data, dict) or "latest_alert" not in data:
        raise ValueError("forecast 响应缺少 latest_alert")
    timestamp(data.get("updated_at"))
    row = data["latest_alert"]
    if row is None:
        return []
    if not isinstance(row, dict):
        raise ValueError("latest_alert 必须为对象或 null")
    if row.get("kind") != "watch" or row.get("state") != "active" or _withdrawn(row):
        return []
    notice = _notice(row, "watch", "source_at")
    if row.get("pending") is not None and not isinstance(row["pending"], str):
        raise ValueError("预告进度无效")
    window = row.get("window")
    end_at = None
    if window is not None:
        if not isinstance(window, dict):
            raise ValueError("预告窗口无效")
        end_at = timestamp(window.get("end_at"))
        if end_at <= now:
            return []
    expected = None
    deadline = False
    if window:
        deadline = window.get("target_kind") == "deadline"
        if window.get("target_at"):
            expected = timestamp(window["target_at"])
        elif deadline:
            expected = end_at
    return [
        replace(
            notice,
            end_at=end_at,
            pending=row.get("pending"),
            expected_at=expected,
            deadline=deadline,
        )
    ]


def _clock(value: float) -> str:
    return dt.datetime.fromtimestamp(value, BEIJING).strftime("%Y-%m-%d %H:%M")


def format_notice(
    notice: Notice,
    *,
    credit: bool = True,
    translation: str = "",
    now: float | None = None,
    subscribed: bool = False,
    query: bool = False,
) -> str:
    name = "Codex" if notice.product == "Codex" else "Gemini（Antigravity）"
    if notice.kind == "withdrawal":
        lines = [f"{name} 重置公告变更", "请忽略此前这条重置通知。"]
        if not notice.url:
            lines.append(f"事件编号：{notice.id}")
    elif notice.kind == "reset":
        title = f"{name} 最近一次额度重置" if query else f"{name} 额度已重置"
        label = "公告时间" if notice.announcement_only else "确认时间"
        lines = [f"✅ {title}", f"{label}：{_clock(notice.at)}（北京时间）"]
    else:
        lines = [f"⏳ {name} 额度重置预告"]
        if notice.pending == "done":
            lines.append("官方表示已完成，追踪站尚未确认。")
        elif notice.pending == "on_its_way":
            lines.append("官方已开始重置，尚未确认完成。")
        if notice.pending != "done" and notice.expected_at is not None:
            target = notice.expected_at
            if now is not None and target <= now:
                lines.append("预计时间已过，仍待确认。")
            elif notice.deadline:
                # A 23:59:59.999 deadline is the following minute's exclusive boundary.
                limit = math.ceil(target / 60) * 60
                lines.append(f"预计在北京时间 {_clock(limit)} 前重置。")
            else:
                lines.append(f"预计重置时间：{_clock(target)}（北京时间）")
        elif notice.pending not in ("done", "on_its_way"):
            lines.append("具体重置时间待定。")
        if subscribed:
            lines.append("确认重置后会再通知。")
    if notice.scope:
        lines.append(notice.scope)
    if translation:
        lines.append(f"公告要点：{translation}")
    if notice.url:
        lines.append(f"原文：{notice.url}")
    if credit:
        lines.append(f"数据来源：{notice.source}")
    return "\n".join(lines)
