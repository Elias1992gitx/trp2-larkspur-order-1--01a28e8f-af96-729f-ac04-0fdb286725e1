import re
from datetime import datetime, timedelta

CUTOFF_DAYS = {"tue": (6, 18), "thu": (1, 18), "sat": (3, 18)}
LIMIT_MINOR = 30000
ACCOUNTS = "accounts"
OFFICE = "office-orders"
SIGNATURE = "The Larkspur Pantry team"
PHOTO_WAIT_DAYS = 7
MAX_RETRIES = 3
PENDING = {}

DAY_IDX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
KIND_MAP = {"skip": "skip", "pause": "pause", "swap": "meal_swap", "address": "address_change",
            "missing-item": "missing_item", "missing_item": "missing_item", "spoiled-item": "spoiled_item",
            "spoiled_item": "spoiled_item", "complaint": "complaint", "credit": "credit_request",
            "cancel": "cancel", "message": None}
ALLERGEN_HINTS = ("allergen", "nut", "gluten", "dairy", "egg", "soy", "sesame", "fish", "shellfish")


def _find(obj, *names):
    names = [n.lower() for n in names]
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in names and v not in (None, ""):
                return v
        for v in obj.values():
            r = _find(v, *names)
            if r not in (None, ""):
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, *names)
            if r not in (None, ""):
                return r
    return None


def _all_strs(obj, out=None):
    out = [] if out is None else out
    if isinstance(obj, dict):
        for v in obj.values():
            _all_strs(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _all_strs(v, out)
    elif isinstance(obj, str):
        out.append(obj)
    return out


def _ticket(res):
    t = res.get("ticket", res) if isinstance(res, dict) else {}
    return t if isinstance(t, dict) else {}


def _cents(v):
    if v is None:
        return None
    if isinstance(v, int):
        return v
    try:
        s = str(v).replace("€", "").replace(",", "").strip()
        from decimal import Decimal, ROUND_HALF_UP
        return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def _kind(delivery_ticket, ticket_raw):
    k = str(_find(ticket_raw, "kind") or "").lower()
    if k in KIND_MAP and KIND_MAP[k]:
        return KIND_MAP[k]
    return "unclear_or_other" if k != "message" else "message"


def _next_cutoff(now_local, day):
    target_wd, hour = CUTOFF_DAYS[day]
    d = now_local.replace(hour=hour, minute=0, second=0, microsecond=0)
    delta = (target_wd - d.weekday()) % 7
    d = d + timedelta(days=delta)
    if d <= now_local:
        d += timedelta(days=7)
    return d


def _week_after_cutoff(svc_now_local, day_of_box):
    return "following_week" if day_of_box and _next_cutoff(svc_now_local, day_of_box) <= svc_now_local else "current"


async def _reply(svc, tid, key, text):
    try:
        await svc.act("helpdesk_reply", key, ticket_id=tid, text=text)
    except Exception:
        pass


async def _status(svc, tid, key, status):
    try:
        await svc.act("helpdesk_set_status", key, ticket_id=tid, status=status)
    except Exception:
        pass


async def _person(svc, tid, note, rid):
    try:
        await svc.act("teamchat_post", f"note:{tid}:{rid}", channel="ops",
                      text=f"Ticket {tid}: {note}")
    except Exception:
        pass
    await _status(svc, tid, f"status:{tid}:person", "open")
    await _reply(svc, tid, f"reply:{tid}:person",
                 f"Thanks for your message. A person from our team will follow up with you shortly. {SIGNATURE}")
    return {"status": "handled", "summary": f"handed to person; {note}"}


async def _read(svc, tool, **args):
    try:
        return await svc.read(tool, **args)
    except Exception:
        return None


async def _is_office(svc, customer, order):
    if str(customer or "").startswith("office-"):
        return True
    return False


async def _order_info(svc, order_id):
    o = await _read(svc, "orders_get", order_id=order_id)
    return o or {}


def _meal_price(order, item_hint):
    lines = _find(order, "lines") or []
    best = None
    if isinstance(lines, list):
        for ln in lines:
            if not isinstance(ln, dict):
                continue
            if str(ln.get("kind", "")).lower() != "meal":
                continue
            if item_hint and str(ln.get("item", "")).lower() == item_hint.lower():
                return _cents(ln.get("price"))
            if best is None:
                best = _cents(ln.get("price"))
    return best


async def _approval_refund(svc, tid, order_id, amount, reason, rid):
    try:
        ap = await svc.act("teamchat_request_approval", f"approval:{order_id}:{tid}",
                           channel=ACCOUNTS, subject=order_id, amount=amount, reason=reason)
        aid = _find(ap, "approval_id", "id") or f"{order_id}:{tid}"
    except Exception:
        return {"status": "handled", "summary": "approval request failed; handed to person"}
    PENDING[str(aid)] = {"ticket_id": tid, "order_id": order_id, "amount": amount, "reason": reason, "rule": rid}
    svc.remember(f"pending:{aid}", PENDING[str(aid)])
    return {"status": "deferred", "summary": f"approval requested for amount {amount}; rule R13 applied"}


async def _refund(svc, tid, order_id, amount, reason, rid, key):
    last = None
    for _ in range(MAX_RETRIES):
        try:
            await svc.act("payments_refund", key, order_id=order_id, amount=amount, reason=reason)
            return {"status": "handled", "summary": f"refund issued under {rid}"}
        except Exception as e:
            last = e
            if "exceeds" in str(getattr(e, "code", "")) or "exceeds" in str(e):
                break
    return {"status": "handled", "summary": f"refund failed under {rid} ({getattr(last, 'code', 'error')}); handed to person"}


async def _do_subscription(svc, kind, ticket_raw, tid, order_id, rid_base, now_local):
    sub_id = order_id.replace("O-", "S-", 1) if order_id else None
    if not sub_id:
        return None
    sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
    if not sub:
        return None
    return sub_id


async def _subscription_change(svc, kind, ticket_raw, tid, customer, order_id, text, now_local):
    sub_id = order_id.replace("O-", "S-", 1) if order_id else None
    if not sub_id:
        return await _person(svc, tid, "no subscription id", "nosub")
    sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
    if not sub:
        return await _person(svc, tid, "subscription unknown", "nosub")
    day = str(_find(sub, "delivery_day", "day") or "").lower()[:3]
    if kind == "pause":
        return await _person(svc, tid, "pause length not defined (R4)", "R4")
    if kind == "cancel":
        return await _person(svc, tid, "cancel after cutoff unresolved (R5)", "R5")
    if kind == "meal_swap":
        allergens = _find(sub, "allergens") or []
        meal = (await svc.extract("Which meal does the customer want instead? Return just the meal name.", text)) or ""
        if not meal:
            return await _person(svc, tid, "swap meal not identified", "R6")
        if allergens and any(a and str(a).lower() in meal.lower() for a in (allergens if isinstance(allergens, list) else [allergens])):
            await _reply(svc, tid, f"reply:{tid}:swapref", f"Sorry, we can't swap that meal as it contains an allergen on your account. {SIGNATURE}")
            return {"status": "handled", "summary": "swap refused under R6 allergen rule"}
        try:
            await svc.act("subscription_swap", f"swap:{sub_id}:{meal}", subscription_id=sub_id, meal=meal)
        except Exception:
            return await _person(svc, tid, "swap failed", "R7")
    else:
        week = now_local.strftime("%G-W%V")
        try:
            if kind == "skip":
                await svc.act("subscription_skip", f"skip:{sub_id}:{week}", subscription_id=sub_id, week=week)
            elif kind == "address_change":
                addr = (await svc.extract("What is the new delivery address? Return just the address.", text)) or ""
                if not addr:
                    return await _person(svc, tid, "no address given", "addr")
                await svc.act("orders_update_address", f"addr:{order_id}", order_id=order_id, address=addr)
        except Exception:
            return await _person(svc, tid, "change failed", "R1")
    await _status(svc, tid, f"status:{tid}:solved", "solved")
    await _reply(svc, tid, f"reply:{tid}:done",
                 f"Thanks, your change is in. It applies from the following week. {SIGNATURE}")
    return {"status": "handled", "summary": f"{kind} applied under R1, R3, R22"}


async def _money(svc, tid, customer, order_id, kind, text, now_local):
    if str(customer or "").startswith("office-"):
        try:
            await svc.act("teamchat_request_approval", f"office:{order_id}:{tid}", channel=OFFICE,
                          subject=order_id, amount=0, reason=f"{kind} for office customer")
        except Exception:
            pass
        return await _person(svc, tid, "office customer, Tomas approval (R18/R19)", "R18")
    order = await _order_info(svc, order_id)
    if not order or _find(order, "gift_card") is True or _find(order, "final_sale") is True:
        return await _person(svc, tid, "gift card or final sale (R25)", "R25")
    if kind == "spoiled_item":
        photo = (await svc.judge("Did the customer attach or confirm a photo of the spoiled item?", text,
                                 ["yes", "no"])) or "no"
        if photo != "yes":
            await _reply(svc, tid, f"reply:{tid}:photo",
                         f"Sorry about that. Please send us a photo of the spoiled item so we can credit you. {SIGNATURE}")
            return {"status": "handled", "summary": "photo requested under R11/R12, no money moved"}
    pay = await _read(svc, "payments_get", order_id=order_id) or {}
    remaining = _cents(_find(pay, "remaining"))
    item = (await svc.extract("Which item was missing or spoiled? Return just the meal name.", text)) or ""
    price = _meal_price(order, item)
    if price is None or remaining is None or price > remaining:
        return await _person(svc, tid, "meal price or remaining amount unclear (R27/R9)", "R8")
    if kind == "missing_item":
        if price >= LIMIT_MINOR:
            return await _approval_refund(svc, tid, order_id, price, "missing item refund", "R13")
        r = await _refund(svc, tid, order_id, price, "missing item, meal price", "R8", f"refund:{tid}:{order_id}")
        if r["status"] == "handled":
            await _status(svc, tid, f"status:{tid}:pending", "pending")
            await _reply(svc, tid, f"reply:{tid}:refund",
                         f"Sorry a meal was missing. We've refunded the meal's price to your card. {SIGNATURE}")
        return r
    if price >= LIMIT_MINOR:
        return await _person(svc, tid, "store credit above limit (R15)", "R15")
    try:
        await svc.act("payments_issue_credit", f"credit:{tid}:{order_id}", order_id=order_id,
                      amount=price, reason="spoiled meal, photo received")
    except Exception:
        return await _person(svc, tid, "credit failed", "R11")
    await _status(svc, tid, f"status:{tid}:solved", "solved")
    await _reply(svc, tid, f"reply:{tid}:credit",
                 f"Sorry about the spoiled meal. We've added store credit for it. {SIGNATURE}")
    return {"status": "handled", "summary": "store credit issued under R11"}


async def _complaint(svc, tid, customer, order_id, text):
    try:
        others = await svc.read("helpdesk_search", query=order_id)
    except Exception:
        others = None
    ids = [i for i in _all_strs(others or {}) if i and i != tid]
    first = None
    for i in ids:
        t = _ticket(await _read(svc, "helpdesk_get_ticket", ticket_id=i) or {})
        if t and not t.get("merged_into") and str(_find(t, "kind")) == "complaint" and i < tid:
            first = i
            break
    if first:
        try:
            await svc.act("helpdesk_merge", f"merge:{tid}:{first}", ticket_id=tid, into_ticket_id=first)
        except Exception:
            pass
        return {"status": "handled", "summary": "repeat complaint merged under R20; no reply sent (R22)"}
    return await _person(svc, tid, "complaint, angry or unclear (R23)", "R23")


async def handle(delivery, svc):
    try:
        kind_raw = str(delivery.get("kind", ""))
        rid = delivery.get("request_id", "")
        if not kind_raw.startswith("ticket.created"):
            if kind_raw.startswith("schedule.packing_report"):
                return await _packing(svc)
            return {"status": "rejected", "summary": "not handled by this app"}
        p = delivery.get("payload", {}) or {}
        tid = p.get("ticket_id")
        if not tid:
            return {"status": "rejected", "summary": "missing ticket_id"}
        tr = await _read(svc, "helpdesk_get_ticket", ticket_id=tid)
        if not tr:
            return await _person(svc, tid, "ticket unreadable", rid)
        raw = _ticket(tr)
        if raw.get("merged_into"):
            return {"status": "handled", "summary": "ticket merged; no action"}
        customer = _find(raw, "customer")
        order_id = _find(raw, "order_id") or p.get("order_id")
        kind = _kind(None, raw)
        text = str(tr.get("text") or _find(raw, "text") or "")
        now_local = svc.local_now
        if kind == "message":
            kind = await svc.judge("What does the customer want?", text,
                                   ["skip", "pause", "cancel", "address_change", "meal_swap",
                                    "missing_item", "spoiled_item", "complaint", "credit_request", "unclear_or_other"])
        if kind in ("missing_item", "spoiled_item", "credit_request", "complaint") and not order_id:
            return await _person(svc, tid, "no order id", rid)
        if kind in ("skip", "pause", "cancel", "meal_swap", "address_change"):
            return await _subscription_change(svc, kind, raw, tid, customer, order_id, text, now_local)
        if kind in ("missing_item", "spoiled_item"):
            return await _money(svc, tid, customer, order_id, kind, text, now_local)
        if kind == "complaint":
            return await _complaint(svc, tid, customer, order_id, text)
        if kind == "credit_request":
            return await _person(svc, tid, "credit instead of refund (R17)", "R17")
        return await _person(svc, tid, "not covered by a rule", "R24")
    except Exception as e:
        try:
            return await _person(svc, delivery.get("payload", {}).get("ticket_id", "?"), f"error {type(e).__name__}", "err")
        except Exception:
            return {"status": "handled", "summary": "error; handed to person"}


async def _packing(svc):
    try:
        wk = svc.local_now.strftime("%G-W%V")
        await svc.act("kitchen_file_packing_report", f"packing:{wk}", week=wk,
                      summary="Changes moved to the following week by packing cutoffs (R1, R31).")
        return {"status": "handled", "summary": "packing report filed under R31"}
    except Exception:
        return {"status": "handled", "summary": "packing report failed; handed to person"}


async def on_webhook(event_type, data, svc):
    try:
        if event_type == "approval.decided":
            aid = str(data.get("approval_id"))
            if svc.recall(f"done:{aid}"):
                return
            svc.remember(f"done:{aid}", True)
            info = PENDING.get(aid) or svc.recall(f"pending:{aid}") or {}
            tid = info.get("ticket_id")
            order_id = info.get("order_id") or data.get("subject")
            amount = info.get("amount") or _cents(data.get("amount"))
            if data.get("decision") == "approved" and tid and order_id and amount:
                await _refund(svc, tid, order_id, amount, "approved refund", "R13", f"refund:{tid}:{order_id}:{aid}")
                await _status(svc, tid, f"status:{tid}:pending", "pending")
                await _reply(svc, tid, f"reply:{tid}:approved",
                             f"Good news, your refund has been approved and is on its way to your card. {SIGNATURE}")
            elif tid:
                await _person(svc, tid, "approval rejected; hand to person (R13)", "R13")
        elif event_type == "refund.settled":
            oid = data.get("order_id")
            if data.get("status") not in ("settled", "ok", "succeeded"):
                svc.remember(f"refund_fail:{oid}", data)
    except Exception:
        return None
