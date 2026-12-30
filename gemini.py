"""只合并有共同原帖或明确关联的事件。确认状态只取 NextReset。"""

from dataclasses import dataclass, replace

from .models import DAY, GEMINI, NEXT, Notice, timestamp


@dataclass(frozen=True)
class Record:
    ids: frozenset[str]
    notice: Notice | None  # 终态也保留原帖编号，防止另一站再次发出预告。
    priority: int
    withdrawal: Notice | None = None


def _string(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("缺少事件标识或范围")
    return value.strip()


def _link(value) -> str:
    if not _string(value).startswith("https://"):
        raise ValueError("公告链接无效")
    return value


def _list(value) -> list:
    if not isinstance(value, list):
        raise ValueError("记录列表无效")
    return value


def _objects(value) -> list[dict]:
    if not all(isinstance(row, dict) for row in _list(value)):
        raise ValueError("记录格式无效")
    return value


def _next_record(row: dict, now: float) -> Record:
    event = "next:" + _string(row.get("eventId"))
    evidence = _objects(row.get("evidence"))
    ids = frozenset([event, *row["_posts"]])
    terminal = Record(ids, None, 3)
    state = row.get("lifecycle")
    reason = ""
    if row["modelScope"].get("gemini") is False:
        reason = "来源更新了适用范围，这次重置不再包括 Gemini。"
    elif row.get("verificationStatus") == "retracted" or state in (
        "cancelled",
        "retracted",
        "withdrawn",
    ):
        reason = "来源已撤回或取消这次重置。"
    elif state == "corrected":
        reason = "来源已更正这条记录，原公告不再有效。"
    if reason:
        withdrawal = Notice(
            "withdrawal", event, row["_changed_at"], "", row["_url"], source=NEXT, scope=reason
        )
        return Record(ids, None, 3, withdrawal)
    if row["modelScope"].get("gemini") is not True:
        return terminal
    if state not in ("announced", "scheduled", "rolling_out", "confirmed") or row.get(
        "verificationStatus"
    ) in ("retracted", "unverified"):
        return terminal
    confirmed = state == "confirmed"
    at = timestamp(row.get("confirmedAt" if confirmed else "announcementAt"))
    end = None
    if not confirmed:
        deadline = row.get("expiresAt")
        expected = row.get("expectedAt")
        end = timestamp(deadline) if deadline else at + DAY
        if state == "scheduled" and expected:
            end = min(end, timestamp(expected))
        if end <= now:
            return terminal
    if not evidence:
        raise ValueError("无原始公告")
    source = next(
        (e for e in evidence if timestamp(e.get("publishedAt")) == at),
        evidence[-1] if confirmed else evidence[0],
    )
    scope = row["modelScope"]
    models = (
        "全部模型"
        if scope.get("kind") == "all_models"
        else "、".join(_string(m) for m in _list(scope.get("models")))
    )
    plans = "、".join(_string(p) for p in _list(row.get("affectedPlans")))
    audience = {"all_users": "所有用户", "paid_users": "付费用户", "free_users": "免费用户"}.get(
        row.get("affectedUsers"), "用户范围未注明"
    )
    summary = f"适用范围：{models or 'Gemini'} · {plans or audience}"
    if row["revision"] > 1:
        summary += f"（记录修订 {row['revision']}）"
    notice = Notice(
        "reset" if confirmed else "watch",
        event,
        at,
        source.get("text") if isinstance(source.get("text"), str) else "",
        _link(source.get("sourceUrl")),
        end,
        source=NEXT,
        scope=summary,
        pending="on_its_way" if state == "rolling_out" else None,
        expected_at=timestamp(row["expectedAt"])
        if state == "scheduled" and row.get("expectedAt")
        else None,
    )
    return Record(ids, notice, 4 if confirmed else 2)


def link_previous(data: dict, previous: dict | None) -> dict:
    """将上一份快照的事件索引附在本轮响应上，随快照一同持久化。"""
    return {**data, "_history": _next_rows(previous) if previous else []}


def _next_rows(data: dict) -> list[dict]:
    """按事件取最新修订。保留曾覆盖 Gemini 的原帖关联，不复活缺席的公告。"""
    if (
        not isinstance(data, dict)
        or data.get("productId") != "antigravity"
        or data.get("schemaVersion") != "1.0"
    ):
        raise ValueError("NextReset 数据格式不符")
    updated = timestamp(data.get("dataAsOf"))
    latest = {}
    for row in data.get("_history", []):
        if row["_seen_at"] + DAY > updated:
            latest[row["eventId"]] = {**row, "_absent": True}
    for row in _objects(data.get("events")):
        if row.get("eventType") != "extra_public_reset":
            continue
        key = _string(row.get("eventId"))
        revision = row.get("revision")
        if type(revision) is not int or revision < 1 or not isinstance(row.get("modelScope"), dict):
            raise ValueError("事件修订或模型范围无效")
        old = latest.get(key)
        evidence = _objects(row.get("evidence"))
        posts = {"post:" + _string(e.get("postId")) for e in evidence}
        url = next(
            (
                e["sourceUrl"]
                for e in evidence
                if isinstance(e.get("sourceUrl"), str) and e["sourceUrl"].startswith("https://")
            ),
            None,
        )
        covered = row["modelScope"].get("gemini") is True
        if old:
            posts.update(old["_posts"])
            covered = covered or old["_covered"]
            if old["revision"] > revision:
                # 较低修订不能使已撤回的记录重新生效。
                latest[key] = {
                    **old,
                    "_posts": sorted(posts),
                    "_covered": covered,
                    "_url": old["_url"] or url,
                }
                continue
        same_state = old and all(
            old.get(k) == row.get(k)
            for k in ("revision", "modelScope", "lifecycle", "verificationStatus")
        )
        latest[key] = {
            **row,
            "_posts": sorted(posts),
            "_url": url or (old["_url"] if old else None),
            "_covered": covered,
            "_seen_at": updated,
            "_changed_at": old["_changed_at"] if same_state else updated,
            "_absent": False,
        }
    return list(latest.values())


def parse_next(data: dict, now: float) -> list[Record]:
    rows = _next_rows(data)
    records = []
    for row in rows:
        if not row["_covered"]:
            continue
        record = _next_record(row, now)
        if row["_absent"]:
            # 来源不再列出不等于撤回。只保留已知终态以及原帖间的关联。
            record = Record(record.ids, None, record.priority if record.priority >= 3 else 0)
        records.append(record)
    return records


def parse_gemini(data: dict, now: float) -> list[Record]:
    if not isinstance(data, dict):
        raise ValueError("GeminiReset 数据格式不符")
    timestamp(data.get("generated_at"))
    records = []
    for row in _objects(data.get("data")):
        if row.get("kind") not in ("reset", "promise"):
            continue
        models = [_string(m) for m in _list(row.get("models"))]
        if not any(m.lower().startswith(("gemini", "all models")) for m in models):
            continue
        source = row.get("source")
        if not isinstance(source, dict):
            raise ValueError("缺少 Gemini 公告来源")
        event = "gemini:" + _string(row.get("id"))
        ids = {event, "post:" + _string(source.get("id"))}
        for post in _objects(row.get("related", [])):
            ids.add("post:" + _string(post.get("id")))
        for field in ("fulfills", "fulfilled_by"):
            if row.get(field):
                ids.add("gemini:" + _string(row[field]))
        at = timestamp(row.get("posted_at"))
        notice = None
        if not row.get("fulfilled_by") and at + DAY > now:
            plans = {"Everyone": "所有用户", "Not specified": "用户范围未注明"}.get(
                row.get("plans"), row.get("plans")
            )
            labels = {
                "All models": "全部模型",
                "All models (weekly quotas)": "全部模型（周额度）",
                "then all models": "随后扩展至全部模型",
            }
            summary = f"适用范围：{'、'.join(labels.get(model, model) for model in models)} · {plans or '用户范围未注明'}"
            if row.get("review") == "auto":
                summary += "（网站自动收录，待复核）"
            original = source.get("text")
            notice = Notice(
                "watch",
                event,
                at,
                original if isinstance(original, str) else "",
                _link(source.get("url")),
                source=GEMINI,
                scope=summary,
            )
        records.append(Record(frozenset(ids), notice, 1))
    return records


def merge_records(records: list[Record], *, include_withdrawals: bool = False) -> list[Notice]:
    # 关联可以跨多个原帖传递。保留全部别名，切换来源时仍能查到同一阶段的回执。
    groups: list[tuple[set[str], list[Record]]] = []
    for item in records:
        ids, members = set(item.ids), [item]
        for group in groups.copy():
            if not ids.isdisjoint(group[0]):
                ids.update(group[0])
                members.extend(group[1])
                groups.remove(group)
        groups.append((ids, members))
    notices = []
    for ids, members in groups:
        best = max(members, key=lambda r: (r.priority, r.notice.at if r.notice else -1))
        notice = best.notice or (best.withdrawal if include_withdrawals else None)
        if notice:
            aliases = tuple(sorted(ids - {notice.id}))
            notices.append(replace(notice, aliases=aliases))
    return notices
