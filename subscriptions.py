"""会话内的产品偏好和独立的预告、确认起点。"""

from dataclasses import dataclass, field, replace

from .models import DAY, Notice

PRODUCTS = ("Codex", "Gemini")
FULL = "预告和确认"
CONFIRMED = "仅确认"


def products_for(value: str) -> tuple[str, ...]:
    text = value.strip().casefold()
    if text in ("", "全部"):
        return PRODUCTS
    for product in PRODUCTS:
        if text == product.casefold():
            return (product,)
    raise ValueError("产品请填 Codex、Gemini 或全部。")


@dataclass(frozen=True)
class Subscription:
    since: float
    watch_since: float | None
    # 模式切换保留本次订阅身份，退订再订阅即使同秒也会获得新身份。
    session: object = field(default_factory=object, compare=False, repr=False)

    @property
    def mode(self) -> str:
        return CONFIRMED if self.watch_since is None else FULL

    def includes(self, notice: Notice, now: float) -> bool:
        start = self.watch_since if notice.kind == "watch" else self.since
        return (
            start is not None
            and max(start, now - DAY) <= notice.at <= now
            and (notice.end_at is None or now < notice.end_at)
        )


def subscribe_to(
    current: dict[str, Subscription], products: tuple[str, ...], mode: str, now: float
) -> dict[str, Subscription]:
    if mode not in ("", FULL, CONFIRMED):
        raise ValueError("通知模式请填“仅确认”或“预告和确认”。")
    result = current.copy()
    for product in products:
        old = current.get(product)
        if old and (not mode or old.mode == mode):
            continue
        watch_since = None if mode == CONFIRMED else now
        result[product] = (
            replace(old, watch_since=watch_since) if old else Subscription(now, watch_since)
        )
    return result
