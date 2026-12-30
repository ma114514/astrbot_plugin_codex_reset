"""AstrBot commands, subscriptions and the cancellable delivery loop."""

import asyncio
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, StarTools, register

from .client import FEEDS, LABELS, ResetClient
from .models import Notice, format_notice, local_time
from .storage import ResetStore
from .subscriptions import CONFIRMED, FULL, PRODUCTS, Subscription, products_for, subscribe_to
from .translation import Translator

PLUGIN_NAME = "astrbot_plugin_codex_reset"


@register(PLUGIN_NAME, "ma114514", "Codex 与 Antigravity Gemini 额度重置推送", "0.4.0")
class CodexResetPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._translator = Translator(context, config)
        self._store: ResetStore | None = None
        self._client: ResetClient | None = None
        self._subscriptions: dict[str, dict[str, Subscription]] = {}
        self._sending: dict[str, tuple[Notice, asyncio.Task]] = {}
        self._refresh_lock = asyncio.Lock()
        self._initialize_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._cycle_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._closed = False
        self._delivery_errors: dict[tuple[str, str], str] = {}

    def _now(self) -> float:
        return time.time()

    def _int_config(self, name: str, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(self.config.get(name, default))
        except (TypeError, ValueError, OverflowError):
            return default
        return max(minimum, min(value, maximum))

    def _data_dir(self) -> Path:
        return StarTools.get_data_dir(PLUGIN_NAME)

    async def initialize(self):
        async with self._initialize_lock:
            if self._store is not None or self._closed:
                return
            client = ResetClient(
                timeout=self._int_config("request_timeout_seconds", 20, 1, 120),
                proxy=str(self.config.get("proxy", "") or ""),
                now=self._now,
            )
            store = await asyncio.to_thread(ResetStore, self._data_dir())
            subscriptions = await asyncio.to_thread(store.subscriptions)
            client.restore(await asyncio.to_thread(store.snapshots))
            self._saved = dict(client.snapshots)
            self._store, self._client = store, client
            self._subscriptions = subscriptions
            self._task = asyncio.create_task(self._scheduler(), name=f"{PLUGIN_NAME}:poll")
            logger.info("[codex_reset] 订阅及通知记录已加载")

    async def terminate(self):
        self._closed = True
        async with self._initialize_lock:
            tasks = [task for _, task in self._sending.values()]
            if self._task is not None:
                tasks.append(self._task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._translator.close()
            # Command requests can also be in flight; close only after they release the locks.
            if self._client is not None:
                await self._client.close()

    async def _refresh(self, products: tuple[str, ...] = PRODUCTS):
        names = tuple(name for product in products for name in FEEDS[product])
        async with self._refresh_lock:
            if self._closed:
                return
            await self._client.refresh(names)
            if self._closed:
                return
            for name in names:
                snapshot = self._client.snapshots.get(name)
                if self._client.fresh(name) and self._saved.get(name) is not snapshot:
                    await asyncio.to_thread(self._store.save_snapshot, name, snapshot)
                    self._saved[name] = snapshot

    def _source_status(self, name: str) -> str:
        snapshot = self._client.snapshots.get(name)
        details = []
        if name in self._client.errors:
            details.append(self._client.errors[name])
        if snapshot:
            label = "最近成功获取" if self._client.fresh(name) else "缓存，可能已过期，获取于"
            details.append(f"{label} {local_time(snapshot.fetched_at)}")
        elif not details:
            details.append("尚未获取")
        return LABELS[name] + " · " + "，".join(details)

    def _selected(self, products: tuple[str, ...], confirmed: set[str]) -> dict[str, list[Notice]]:
        notices = self._client.notices(fresh_only=False)
        selected = {}
        for product in products:
            items = [n for n in notices if n.product == product]
            resets = [n for n in items if n.kind == "reset"]
            selected[product] = [
                n for n in items if n.kind == "watch" and product not in confirmed
            ] + resets[-1:]
        return selected

    async def _query_text(
        self, products: tuple[str, ...] = PRODUCTS, confirmed: set[str] | None = None
    ) -> str:
        confirmed = confirmed or set()
        visible = [n for group in self._selected(products, confirmed).values() for n in group]
        try:
            translated = await asyncio.gather(*(self._translator.translate(n) for n in visible))
        except asyncio.CancelledError:
            if self._closed:
                return ""
            raise
        translations = dict(zip(visible, translated, strict=True))
        # A watch may expire or be superseded while the model is responding.
        current = self._selected(products, confirmed)
        sections = []
        for product in products:
            endpoints = FEEDS[product]
            selected = current[product]
            lines = [
                format_notice(
                    n,
                    credit=False,
                    translation=translations.get(n, ""),
                    now=self._now(),
                    query=True,
                )
                for n in selected
            ]
            if not lines:
                lines.append(f"{product} 暂无重置记录")
            elif (
                product not in confirmed
                and not any(n.kind == "watch" for n in selected)
                and all(self._client.fresh(k) for k in endpoints)
            ):
                lines.insert(0, f"{product} 暂无新的重置预告。")
            if len(selected) > 1:
                lines = ["\n\n".join(lines)]
            for name in endpoints:
                if not self._client.fresh(name):
                    lines.append(self._source_status(name))
            if selected:
                lines.append("数据来源：" + " ".join(dict.fromkeys(n.source for n in selected)))
            sections.append("\n".join(lines))
        return "\n\n".join(sections)

    def _active(
        self, umo: str, product: str, subscription: Subscription, kind: str = "watch"
    ) -> bool:
        current = self._subscriptions.get(umo, {}).get(product)
        if self._closed or current is None:
            return False
        # 预告受模式变更影响，确认与已发公告的更正仅在退订时失效。
        return (
            current is subscription if kind == "watch" else current.session is subscription.session
        )

    def _failed(self, key: tuple[str, str], error: str) -> None:
        # Move the most recent failure to the back of the retry queue.
        self._delivery_errors.pop(key, None)
        self._delivery_errors[key] = error

    async def _deliver(self, umo: str, subscription: Subscription, notice: Notice) -> bool | None:
        """Return False on failure, None when the notification no longer applies."""
        key = (umo, notice.product)
        try:
            if not self._active(*key, subscription, notice.kind) or not subscription.includes(
                notice, self._now()
            ):
                return
            translation = await self._translator.translate(notice)
            # Revalidate the actual event, not just its ID. A revision may have
            # withdrawn it while this target was queued or awaiting translation.
            if (
                not self._active(*key, subscription, notice.kind)
                or not subscription.includes(notice, self._now())
                or notice not in self._client.notices(include_withdrawals=True)
            ):
                return
            message = format_notice(
                notice, translation=translation, now=self._now(), subscribed=True
            )
            chain = MessageChain(chain=[Plain(message)])
            success = await asyncio.wait_for(self.context.send_message(umo, chain), timeout=15)
            async with self._state_lock:
                if not self._active(*key, subscription, notice.kind):
                    return
                if success is True:
                    await asyncio.to_thread(self._store.mark_sent, umo, notice)
                    self._delivery_errors.pop(key, None)
                    return True
                self._failed(key, "未找到可主动发送的平台，通知有效时重试")
                return False
        except asyncio.CancelledError:
            raise
        except Exception:
            # Adapter exception messages may contain private endpoints or credentials.
            if self._active(*key, subscription, notice.kind):
                self._failed(key, "发送失败或超时，通知有效时重试")
                logger.warning("[codex_reset] 会话通知发送失败，将单独重试")
                return False
            return None

    async def _send_session(self, umo: str, rules: dict[str, Subscription], notices: list[Notice]):
        failed = set()
        for notice in notices:
            product = notice.product
            rule = rules[product]
            if product in failed or not self._active(umo, product, rule, notice.kind):
                continue
            task = asyncio.create_task(self._deliver(umo, rule, notice))
            self._sending[umo] = (notice, task)
            try:
                # Cancelling one product must not cancel the other product or the poll.
                (outcome,) = await asyncio.gather(task, return_exceptions=True)
            finally:
                self._sending.pop(umo, None)
            if outcome is False:
                failed.add(product)

    async def _poll_once(self):
        async with self._cycle_lock:
            if self._closed or not self._subscriptions:
                return
            products = tuple(
                p for p in PRODUCTS if any(p in r for r in self._subscriptions.values())
            )
            await self._refresh(products)
            async with self._state_lock:
                if self._closed or not self._subscriptions:
                    return
                now = self._now()
                # Repeated rows in one upstream response must not schedule a double send.
                notices = {n.key: n for n in self._client.notices(include_withdrawals=True)}
                sessions = self._subscriptions.copy()
                candidates = {
                    umo: [
                        n
                        for n in notices.values()
                        if n.product in rules and rules[n.product].includes(n, now)
                    ]
                    for umo, rules in sessions.items()
                }
                pending = await asyncio.to_thread(self._store.pending, candidates)
                for umo, product in list(self._delivery_errors):
                    if all(self._client.fresh(name) for name in FEEDS[product]) and not any(
                        n.product == product for n in pending[umo]
                    ):
                        self._delivery_errors.pop((umo, product))
            # Healthy chats first. Rotate failed chats so that a slow one cannot
            # repeatedly exhaust the fresh time window of the other retries.
            rank = {umo: i for i, (umo, _) in enumerate(self._delivery_errors, start=1)}
            targets = sorted(
                (umo for umo, items in pending.items() if items), key=lambda umo: rank.get(umo, 0)
            )
            queue = iter(targets)

            async def worker():
                for umo in queue:
                    if self._closed:
                        return
                    await self._send_session(umo, sessions[umo], pending[umo])

            limit = self._int_config("delivery_concurrency", 4, 1, 16)
            await asyncio.gather(*(worker() for _ in range(min(limit, len(targets)))))

    async def _scheduler(self):
        while not self._closed:
            self._wake.clear()
            if self._subscriptions:
                try:
                    await self._poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("[codex_reset] 本轮检查失败，稍后重试")
                delay = self._int_config("poll_interval_seconds", 120, 60, 86400)
            else:
                delay = None
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    @filter.command("额度重置")
    async def query(self, event: AstrMessageEvent, product: str = "", extra: str = ""):
        """查看额度重置，产品可选 Codex、Gemini 或全部。"""
        if self._closed:
            return
        try:
            products = products_for(product)
            if extra:
                raise ValueError("用法：/额度重置 [Codex|Gemini|全部]")
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        await self._refresh(products)
        if not self._closed:
            reply = await self._query_text(products)
            if not self._closed:
                yield event.plain_result(reply)

    def _schedule_text(self, rules: dict[str, Subscription]) -> str:
        seconds = self._int_config("poll_interval_seconds", 120, 60, 86400)
        interval = f"{seconds // 60} 分钟" if seconds % 60 == 0 else f"{seconds} 秒"
        schedule = f"约每 {interval}检查一次。"
        if "Gemini" in rules and seconds < 300:
            schedule += "Gemini 确认数据的检查间隔至少为 5 分钟。"
        return schedule

    @staticmethod
    def _summary(rules: dict[str, Subscription]) -> str:
        return "，".join(f"{p}（{rules[p].mode}）" for p in PRODUCTS if p in rules)

    async def _save(self, umo: str, rules: dict[str, Subscription], baseline: list[Notice]):
        # Called under the state lock. Keep the other product's in-flight delivery alive.
        await asyncio.to_thread(self._store.save_subscriptions, umo, rules, baseline)
        if rules:
            self._subscriptions[umo] = rules
        else:
            self._subscriptions.pop(umo, None)
        for product in PRODUCTS:
            if product not in rules:
                self._delivery_errors.pop((umo, product), None)
        self._wake.set()
        if umo in self._sending:
            active, task = self._sending[umo]
            selected = rules.get(active.product)
            if selected is None or (active.kind == "watch" and selected.watch_since is None):
                task.cancel()
                return task
        return None

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("额度订阅")
    async def subscribe(
        self, event: AstrMessageEvent, product: str = "", mode: str = "", extra: str = ""
    ):
        """订阅指定产品，可选仅确认或预告和确认。省略产品表示全部。"""
        if self._closed:
            return
        if not mode and product in (FULL, CONFIRMED):
            mode, product = product, ""
        try:
            if extra:
                raise ValueError("用法：/额度订阅 [Codex|Gemini|全部] [仅确认|预告和确认]")
            products = products_for(product)
            umo = event.unified_msg_origin
            async with self._state_lock:
                if self._closed:
                    return
                now = self._now()
                previous = self._subscriptions.get(umo, {})
                choices = subscribe_to(previous, products, mode, now)
                changed = tuple(p for p in products if choices[p] is not previous.get(p))
                task = None
                if changed:
                    baseline = [
                        n
                        for n in self._client.notices()
                        if n.product in changed
                        and (n.product not in previous or n.kind == "watch")
                        and n.at <= now
                    ]
                    task = await self._save(umo, choices, baseline)
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        if not changed:
            yield event.plain_result("当前会话已订阅 " + self._summary(choices))
            return
        await self._refresh(changed)
        if any(not self._active(umo, p, choices[p]) for p in changed):
            return
        # A confirmation-only subscription should not translate or show a watch
        # during registration. Manual public queries remain independent.
        confirmed = {p for p in changed if choices[p].watch_since is None}
        reply = await self._query_text(changed, confirmed)
        if any(not self._active(umo, p, choices[p]) for p in changed):
            return
        current = self._subscriptions[umo]
        lines = [
            "已订阅 " + self._summary(current) + "。",
            "新增通知从现在开始，历史不补发。",
            self._schedule_text(current),
        ]
        if not all(self._client.fresh(name) for p in changed for name in FEEDS[p]):
            lines.append("部分来源暂不可用。恢复后将补发订阅以来近 24 小时的有效通知。")
        yield event.plain_result("\n".join(lines) + "\n\n" + reply)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("额度退订")
    async def unsubscribe(self, event: AstrMessageEvent, product: str = "", extra: str = ""):
        """取消当前会话指定产品的订阅，省略产品表示全部。"""
        if self._closed:
            return
        try:
            products = products_for(product)
            if extra:
                raise ValueError("用法：/额度退订 [Codex|Gemini|全部]")
        except ValueError as exc:
            yield event.plain_result(str(exc))
            return
        umo = event.unified_msg_origin
        async with self._state_lock:
            if self._closed:
                return
            current = self._subscriptions.get(umo, {})
            removed = [p for p in products if p in current]
            rules = {p: s for p, s in current.items() if p not in removed}
            task = await self._save(umo, rules, []) if removed else None
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        if not self._closed:
            text = (
                "已退订 " + "、".join(removed) + "。"
                if removed
                else "当前会话未订阅 " + "、".join(products) + "。"
            )
            if rules:
                text += "\n仍订阅 " + self._summary(rules) + "。"
            yield event.plain_result(text)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("额度状态")
    async def status(self, event: AstrMessageEvent):
        """查看本会话各产品的订阅时间、通知模式与数据源状态。"""
        if self._closed:
            return
        umo = event.unified_msg_origin
        rules = self._subscriptions.get(umo, {})
        lines = []
        for product in PRODUCTS:
            rule = rules.get(product)
            if rule is None:
                lines.append(f"{product}：未订阅")
                continue
            lines.append(f"{product}：已订阅（{rule.mode}），{local_time(rule.since)}")
            if rule.watch_since is not None and rule.watch_since != rule.since:
                lines.append(f"预告自 {local_time(rule.watch_since)} 起接收")
            if error := self._delivery_errors.get((umo, product)):
                lines.append(f"{product} 投递：{error}")
        if rules:
            lines.append(self._schedule_text(rules))
        ai = self._translator
        lines.append("AI 翻译：" + (ai.error or ("已开启" if ai.enabled else "已关闭")))
        lines.extend(self._source_status(name) for p in rules or PRODUCTS for name in FEEDS[p])
        yield event.plain_result("\n".join(lines))
