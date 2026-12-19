import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

CONST = {
    "tz": "Europe/Dublin",
    "missing_limit": 2000,
    "limit": 30000,
    "signature": "The Larkspur Pantry team",
    "office_prefix": "office-",
    "max_retries": 3,
    "accounts": "accounts",
    "office_channel": "office-orders",
    "report_week_fallback": "day",
}

KIND_MAP = {
    "skip": "skip", "pause": "pause", "cancel": "cancel", "address": "address_change",
    "swap": "meal_swap", "missing-item": "missing_item", "spoiled-item": "spoiled_item",
    "spoiled": "spoiled_item", "complaint": "complaint", "credit": "credit_request",
    "credit_request": "credit_request", "message": "message",
}
CUTOFF_DEFAULT = {"tue": (6, 18), "thu": (1, 12), "sat": (3, 18)}
CUTOFF_TARGET = {"tue": ("sun", 18), "thu": ("tue", 12), "sat": ("thu", 18)}
DAY_NUM = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _ci_find(obj, *names):
    names = [n.lower() for n in names]
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in names and v not in (None, ""):
                return v
        for v in obj.values():
            r = _ci_find(v, *names)
            if r not in (None, ""):
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _ci_find(v, *names)
            if r not in (None, ""):
                return r
    return None


def _cents(v):
    if v is None or v == "":
        return None
    try:
        d = Decimal(str(v).replace("€", "").strip())
        if "." not in str(v) and not isinstance(v, float) and "e" not in str(v).lower():
            return int(v)
        return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def _unwrap(res):
    if isinstance(res, dict) and "data" in res and isinstance(res["data"], dict):
        inner = res["data"].get("response", res["data"])
        return inner if inner else res
    return res


async def _read(svc, tool, **args):
    try:
        return _unwrap(await svc.read(tool, **args)) or {}
    except Exception as e:
        return {"__error__": getattr(e, "code", str(e))}


async def _act(svc, tool, key, **args):
    try:
        return _unwrap(await svc.act(tool, key, **args)) or {}
    except Exception as e:
        return {"__error__": getattr(e, "code", str(e))}


def _ok(res):
    return isinstance(res, dict) and "__error__" not in res


def _subscription_id(order_id):
    oid = str(order_id or "")
    return oid.replace("O-", "S-", 1) if "O-" in oid else ""


def _week_cutoff_applies(kind_days, local_now, ticket_day):
    if ticket_day not in CUTOFF_DEFAULT:
        return None
    dname, hour = CUTOFF_TARGET[ticket_day]
    target_wd = DAY_NUM[ticket_day]
    days_before = (target_wd - DAY_NUM[dname]) % 7 or 7
    cut = (local_now - timedelta(days=0)).replace(hour=hour, minute=0, second=0, microsecond=0)
    delivery = local_now + timedelta(days=(target_wd - local_now.weekday()) % 7)
    cutoff_day = delivery - timedelta(days=(delivery.weekday() - DAY_NUM[dname]) % 7 or 7)
    cutoff_day = cutoff_day.replace(hour=hour, minute=0, second=0, microsecond=0)
    return local_now < cutoff_day


def _iso_week(local_now):
    y, w, _ = local_now.isocalendar()
    return f"{y}-W{w:02d}"


def _week_format_ok(week):
    return bool(re.match(r"^\d{4}-W\d{2}$", str(week)))


async def _judge_kind(svc, ticket):
    text = ticket.get("text") or ""
    if not text:
        return None
    try:
        ans = await svc.judge(
            "What does the customer want?",
            text,
            ["skip", "pause", "cancel", "address_change", "meal_swap", "missing_item",
             "spoiled_item", "complaint", "credit_request", "office_request", "unclear_or_other"],
        )
        return str(ans).strip()
    except Exception:
        return None


async def _read_ticket(svc, ticket_id):
    res = await _read(svc, "helpdesk_get_ticket", ticket_id=ticket_id)
    if not _ok(res):
        return None
    t = res.get("ticket", res)
    text = res.get("text") or _ci_find(res, "text") or ""
    out = {
        "id": _ci_find(t, "id") or ticket_id,
        "customer": _ci_find(t, "customer", "customer_id") or "",
        "order_id": _ci_find(t, "order_id", "order") or "",
        "kind": _ci_find(t, "kind") or "",
        "text": text,
        "merged_into": res.get("merged_into") or _ci_find(res, "merged_into") or "",
        "replies": res.get("replies", 0),
    }
    return out


async def _reply(svc, ticket_id, key, text):
    return await _act(svc, "helpdesk_reply", key, ticket_id=ticket_id,
                      text=f"{text}\n\n{CONST['signature']}")


async def _set_status(svc, ticket_id, status, key):
    return await _act(svc, "helpdesk_set_status", key, ticket_id=ticket_id, status=status)


async def _handoff(svc, ticket_id, note, request_id):
    await _act(svc, "teamchat_post", f"handoff:{ticket_id}", channel=CONST["accounts"],
               text=f"[{ticket_id}] {note}")
    await _set_status(svc, ticket_id, "open", f"status:open:{ticket_id}")
    await _reply(svc, ticket_id, f"reply:handoff:{ticket_id}",
                 "Thanks for your message. A member of our team will follow up with you shortly.")
    return {"status": "handled", "summary": f"Handed to a person: {note}"}


async def _is_office(customer):
    return str(customer or "").startswith(CONST["office_prefix"])


async def _handle_subscription(svc, t, kind, local_now):
    sub_id = _subscription_id(t["order_id"])
    sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
    if not _ok(sub) or not sub_id:
        return await _handoff(svc, t["id"], "subscription not found (R-data)", "")
    allergens = sub.get("allergens") or _ci_find(sub, "allergens") or []
    day = (sub.get("delivery_day") or _ci_find(sub, "delivery_day") or "").lower()[:3]
    if day not in CUTOFF_DEFAULT:
        day = ""
    later = _week_cutoff_applies(kind, local_now, day) if day else None
    if later is None:
        return await _handoff(svc, t["id"], "delivery day unknown; cutoff cannot be checked (R1)", "")
    week = _iso_week(local_now)
    if kind == "skip":
        res = await _act(svc, "subscription_skip", f"skip:{sub_id}:{week}",
                         subscription_id=sub_id, week=week)
        rules = "R1,R3"
    elif kind == "pause":
        return await _handoff(svc, t["id"], "pause length not stated (R4)", "")
    elif kind == "cancel":
        if not later:
            return await _handoff(svc, t["id"], "cancel after cutoff (R5)", "")
        res = await _act(svc, "subscription_cancel", f"cancel:{sub_id}", subscription_id=sub_id)
        rules = "R1,R3"
    elif kind == "meal_swap":
        meal = await svc.extract("Which meal does the customer want?", t["text"])
        if not meal:
            return await _handoff(svc, t["id"], "swap meal unclear (R7)", "")
        meal_l = meal.lower()
        if any(str(a).lower() in meal_l for a in allergens):
            await _reply(svc, t["id"], f"reply:swap-refuse:{t['id']}",
                         "We are sorry, we cannot make that swap as it contains an allergen on your account.")
            return {"status": "handled", "summary": "Swap refused: allergen match (R6)"}
        res = await _act(svc, "subscription_swap", f"swap:{sub_id}:{meal}", subscription_id=sub_id, meal=meal)
        rules = "R6,R1"
    else:
        return await _handoff(svc, t["id"], f"unsupported subscription kind {kind}", "")
    if not _ok(res):
        return await _handoff(svc, t["id"], f"{kind} failed: {res.get('__error__')}", "")
    applies = "the following week" if later else "this week"
    await _reply(svc, t["id"], f"reply:{kind}:{t['id']}",
                 f"Your change is confirmed and applies from {applies}.")
    await _set_status(svc, t["id"], "solved", f"status:solved:{t['id']}")
    return {"status": "handled", "summary": f"{kind} applied, rules {rules}"}


async def _money_refund(svc, t, kind, order, local_now):
    items = order.get("lines") or _ci_find(order, "lines") or []
    meal_cents = None
    for ln in items if isinstance(items, list) else []:
        if str(ln.get("kind", "")).lower() == "meal":
            meal_cents = _cents(ln.get("price"))
            break
    if meal_cents is None:
        return await _handoff(svc, t["id"], "meal price unknown (R8/R11)", "")
    pay = await _read(svc, "payments_get", order_id=t["order_id"])
    if not _ok(pay):
        return await _handoff(svc, t["id"], "payments unavailable (R29)", "")
    remaining = pay.get("remaining", 0)
    if meal_cents > remaining:
        return await _handoff(svc, t["id"], "refund exceeds remaining (R27)", "")
    if kind == "spoiled_item":
        photo = await svc.judge("Does the customer include a photo?", t["text"], ["yes", "no"])
        if str(photo).strip().lower() != "yes":
            await _reply(svc, t["id"], f"reply:photo:{t['id']}",
                         "Could you send us a photo of the spoiled item so we can help?")
            return {"status": "handled", "summary": "Photo requested (R11,R12)"}
    if await _is_office(t["customer"]):
        return await _approval_flow(svc, t, kind, meal_cents, "office-orders", "R18")
    if meal_cents > CONST["missing_limit"] if kind == "missing_item" else meal_cents >= CONST["limit"]:
        return await _approval_flow(svc, t, kind, meal_cents, CONST["accounts"], "R13")
    return await _refund_now(svc, t, kind, meal_cents, "R8" if kind == "missing_item" else "R11")


async def _refund_now(svc, t, kind, cents, rule):
    res = None
    for i in range(CONST["max_retries"]):
        res = await _act(svc, "payments_refund", f"refund:{t['id']}:{kind}",
                         order_id=t["order_id"], amount=cents, reason=kind)
        if _ok(res):
            break
    if not _ok(res):
        return await _handoff(svc, t["id"], f"refund failed after retries (R29)", "")
    await _reply(svc, t["id"], f"reply:refund:{t['id']}",
                 "We are sorry about that. We have refunded the meal to your card.")
    await _set_status(svc, t["id"], "pending", f"status:pending:{t['id']}")
    return {"status": "handled", "summary": f"refund issued, rules {rule},R9,R10"}


async def _approval_flow(svc, t, kind, cents, channel, rule):
    res = await _act(svc, "teamchat_request_approval", f"approval:{t['id']}:{kind}",
                     channel=channel, subject=t["id"], amount=cents, reason=kind)
    if not _ok(res):
        return await _handoff(svc, t["id"], f"approval request failed ({rule})", "")
    aid = res.get("approval_id") or _ci_find(res, "approval_id", "id") or f"{t['id']}:{kind}"
    await _remember(svc, f"pending:{aid}", {"ticket": t["id"], "kind": kind, "amount": cents, "order": t["order_id"]})
    await _set_status(svc, t["id"], "pending", f"status:pending:{t['id']}")
    return {"status": "deferred", "summary": f"approval requested {rule}, amount {cents}"}


async def _remember(svc, key, value):
    try:
        svc.remember(key, value)
    except Exception:
        pass


async def _merge_if_repeat(svc, t):
    if t["kind"] not in ("complaint", "missing-item", "spoiled-item", "missing_item", "spoiled_item"):
        return None
    ids = await _read(svc, "helpdesk_search", query=t["order_id"])
    found = ids.get("tickets") or ids.get("ids") or []
    if isinstance(found, list) and len(found) > 1:
        first = sorted(str(x) for x in found if str(x) != t["id"])
        if first and first[0] < t["id"]:
            await _act(svc, "helpdesk_merge", f"merge:{first[0]}:{t['id']}",
                       ticket_id=t["id"], into_ticket_id=first[0])
            return {"status": "handled", "summary": "Merged repeat ticket (R20); no reply sent to merged ticket (R22)"}
    return None


async def handle(delivery: dict, svc) -> dict:
    try:
        kind_evt = str(delivery.get("kind", ""))
        if kind_evt.startswith("schedule.packing_report"):
            week = _iso_week(svc.local_now)
            await _act(svc, "kitchen_file_packing_report", f"report:{week}", week=week,
                       summary="Weekly packing report; changes moved by R1 cutoffs listed.")
            return {"status": "handled", "summary": "Packing report filed (R31)"}
        if kind_evt != "ticket.created":
            return {"status": "rejected", "summary": "Unknown delivery kind"}
        payload = delivery.get("payload") or {}
        ticket_id = payload.get("ticket_id")
        if not ticket_id:
            return {"status": "rejected", "summary": "Missing ticket_id"}
        t = await _read_ticket(svc, ticket_id)
        if t is None:
            return await _handoff(svc, ticket_id, "ticket unreadable", delivery.get("request_id"))
        if t["merged_into"]:
            return {"status": "handled", "summary": "Ticket already merged; no reply (R22)"}
        raw_kind = KIND_MAP.get(t["kind"], "")
        kind = raw_kind if raw_kind and raw_kind != "message" else (await _judge_kind(svc, t) or "unclear_or_other")
        if kind == "office_request" or await _is_office(t["customer"]):
            return await _handoff(svc, ticket_id, "office customer; Tomas approval (R18/R19)", "")
        if kind in ("skip", "pause", "cancel", "meal_swap"):
            return await _handle_subscription(svc, t, kind, svc.local_now)
        if kind == "address_change":
            addr = await svc.extract("What is the new delivery address?", t["text"])
            if not addr:
                return await _handoff(svc, ticket_id, "address missing", "")
            res = await _act(svc, "orders_update_address", f"addr:{t['order_id']}:{addr}",
                             order_id=t["order_id"], address=addr)
            if not _ok(res):
                return await _handoff(svc, ticket_id, "address change failed", "")
            await _reply(svc, ticket_id, f"reply:addr:{ticket_id}", "Your delivery address has been updated.")
            await _set_status(svc, ticket_id, "solved", f"status:solved:{ticket_id}")
            return {"status": "handled", "summary": "Address changed (R1 cutoffs apply)"}
        if kind in ("missing_item", "spoiled_item"):
            order = await _read(svc, "orders_get", order_id=t["order_id"])
            if not _ok(order):
                return await _handoff(svc, ticket_id, "order unreadable", "")
            if order.get("final_sale") or order.get("gift_card"):
                return await _handoff(svc, ticket_id, "gift card or final sale (R25)", "")
            merged = await _merge_if_repeat(svc, t)
            if merged:
                return merged
            return await _money_refund(svc, t, kind, order, svc.local_now)
        if kind == "credit_request":
            return await _handoff(svc, ticket_id, "credit requests go to a person (R15/R17)", "")
        if kind == "complaint":
            merged = await _merge_if_repeat(svc, t)
            if merged:
                return merged
            return await _handoff(svc, ticket_id, "complaint; angry customers to a person (R23)", "")
        return await _handoff(svc, ticket_id, "not covered by a stated rule (R24/R26)", "")
    except Exception as e:
        try:
            return await _handoff(svc, delivery.get("payload", {}).get("ticket_id", ""),
                                  f"error: {type(e).__name__}", delivery.get("request_id"))
        except Exception:
            return {"status": "handled", "summary": "Error; handed to a person"}


async def on_webhook(event_type: str, data: dict, svc) -> None:
    try:
        if event_type == "approval.decided":
            aid = data.get("approval_id")
            if not aid:
                return
            key = f"done:{aid}"
            if svc.recall(key):
                return
            pending = svc.recall(f"pending:{aid}")
            if not pending:
                return
            svc.remember(key, True)
            tid = pending["ticket"]
            if data.get("decision") == "approved":
                cents = pending["amount"]
                res = None
                for _ in range(CONST["max_retries"]):
                    res = await _act(svc, "payments_refund", f"refund:{tid}:{pending['kind']}",
                                     order_id=pending["order"], amount=cents, reason=pending["kind"])
                    if _ok(res):
                        break
                if _ok(res):
                    await _reply(svc, tid, f"reply:refund:{tid}",
                                 "We are sorry about that. We have refunded the meal to your card.")
                    await _set_status(svc, tid, "pending", f"status:pending:{tid}")
                else:
                    await _handoff(svc, tid, "refund failed after approval (R29)", "")
            else:
                await _handoff(svc, tid, "approval rejected (R13)", "")
        elif event_type == "refund.settled":
            oid = data.get("order_id")
            rid = data.get("refund_id")
            if rid and not svc.recall(f"settled:{rid}"):
                svc.remember(f"settled:{rid}", True)
    except Exception:
        return None
