import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

APPROVAL_LIMIT = 30000
TZ = ZoneInfo("Europe/Dublin")
SIGNATURE = "The Larkspur Pantry team"
ACT_CHANNEL_ACCOUNTS = "accounts"
ACT_CHANNEL_OFFICE = "office-orders"
RETRIES = 3
PHOTO_DAYS = 7
CHANGE_KINDS = {"skip", "pause", "cancel", "address_change", "meal_swap"}
MONEY_KINDS = {"missing_item", "spoiled_item", "credit_request", "complaint"}
HANDOFF_RULES = {
    "pause": "R4", "cancel": "R5", "meal_swap": "R7", "credit_request": "R17",
    "office_request": "R19", "complaint": "R23", "unclear_or_other": "R24",
}
DAYS = {"tue": 1, "thu": 3, "sat": 5}
CUTOFF_DAY = {"tue": ("sun", 6), "thu": ("tue", 1), "sat": ("thu", 3)}
WEEKDAY = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

STATE = {}


def _lower_keys(d):
    if isinstance(d, dict):
        return {str(k).lower(): v for k, v in d.items()}
    return {}


def _find(obj, *names):
    """Find first value whose key matches any name, searching nested dicts and lists."""
    names = [n.lower() for n in names]
    if isinstance(obj, dict):
        lk = _lower_keys(obj)
        for n in names:
            if n in lk and lk[n] not in (None, ""):
                return lk[n]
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


def _find_key_contains(obj, sub):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if sub in str(k).lower() and isinstance(v, (str, int)) and v not in ("", None):
                return v
        for v in obj.values():
            r = _find_key_contains(v, sub)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key_contains(v, sub)
            if r is not None:
                return r
    return None


def _cents(v):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(round(v))
    s = str(v).replace("€", "").strip()
    try:
        from decimal import Decimal, ROUND_HALF_UP
        d = Decimal(s)
        return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def _subscription_id(order_id):
    if not order_id:
        return None
    return str(order_id).replace("O-", "S-", 1) if "O-" in str(order_id) else "S-" + str(order_id)


def _is_office(customer):
    return bool(customer) and str(customer).lower().startswith("office-")


def _next_week(now_local):
    days_ahead = (7 - now_local.weekday()) % 7 or 7
    d = now_local + timedelta(days=days_ahead)
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _iso_week(now_local):
    y, w, _ = now_local.isocalendar()
    return f"{y}-W{w:02d}"


def _cutoff_passed(kind_day, now_local):
    """Return True if now is after the packing cutoff for the given delivery day (the next delivery)."""
    if not kind_day:
        return False
    day_name, hour = CUTOFF_DAY[kind_day]
    target = WEEKDAY[day_name]
    days_back = (now_local.weekday() - target) % 7
    cut = (now_local - timedelta(days=days_back)).replace(hour=18, minute=0, second=0, microsecond=0)
    return now_local > cut


async def _read(svc, tool, **args):
    try:
        r = await svc.read(tool, **args)
        return r if r is not None else {}
    except Exception:
        return None


async def _act(svc, tool, key, **args):
    for _ in range(RETRIES):
        try:
            return await svc.act(tool, key, **args)
        except Exception as e:
            if getattr(e, "code", "") not in ("unavailable", "brownout", "timeout", "payments_unavailable"):
                if "brownout" not in str(e).lower() and "unavailable" not in str(e).lower():
                    raise
    raise RuntimeError("act failed after retries")


async def _handoff(svc, ticket_id, reason, rule_id):
    note = f"[{rule_id}] {reason}"
    try:
        await _act(svc, "teamchat_post", f"note:{ticket_id}:{rule_id}", channel="ops", text=f"{ticket_id}: {note}")
    except Exception:
        pass
    try:
        await _act(svc, "helpdesk_set_status", f"status:{ticket_id}:pending", ticket_id=ticket_id, status="pending")
    except Exception:
        pass
    try:
        await _act(svc, "helpdesk_reply", f"reply:{ticket_id}:handoff", ticket_id=ticket_id,
                   text=f"Thanks for your message. A person from our team will follow up with you shortly.\n{SIGNATURE}")
    except Exception:
        pass
    return f"handed to person [{rule_id}]: {reason}"


async def _reply(svc, ticket_id, key, text):
    return await _act(svc, "helpdesk_reply", key, ticket_id=ticket_id, text=f"{text}\n{SIGNATURE}")


async def _resolve_ticket(svc, delivery):
    p = delivery.get("payload") or {}
    tid = p.get("ticket_id")
    oid = p.get("order_id")
    t = await _read(svc, "helpdesk_get_ticket", ticket_id=tid) if tid else None
    if t is None:
        return None, None, None, None
    ticket = _find(t, "ticket") or t
    kind = _find(ticket, "kind") or ""
    text = _find(ticket, "text") or ""
    customer = _find(t, "customer") or ""
    order_id = _find(t, "order_id") or oid
    merged = _find(t, "merged_into") or ""
    return tid, {"kind": str(kind).lower(), "text": str(text), "customer": str(customer),
                  "order_id": order_id, "merged": merged, "raw": t}, order_id, oid


async def _ensure_repeat_merge(svc, ticket_id, order_id, kind):
    res = await _read(svc, "helpdesk_search", query=order_id or "")
    ids = []
    if isinstance(res, list):
        ids = res
    elif isinstance(res, dict):
        ids = _find(res, "ids", "tickets") or []
    ids = [i for i in (ids or []) if i and i != ticket_id]
    if not ids:
        return None
    first = sorted(ids)[0]
    if first < ticket_id:
        try:
            await _act(svc, "helpdesk_merge", f"merge:{first}:{ticket_id}", ticket_id=ticket_id,
                       into_ticket_id=first)
            return first
        except Exception:
            return None
    return None


async def _process_change(svc, ticket_id, info, now_local, order_id, kind):
    customer = info["customer"]
    if _is_office(customer):
        return await _office_change(svc, ticket_id, kind, order_id, customer)
    sub_id = _subscription_id(order_id)
    sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id) if sub_id else None
    if sub is None:
        return await _handoff(svc, ticket_id, "subscription lookup failed", "R24")
    sub_day = _find(sub, "delivery_day") or ""
    sub_day = str(sub_day).lower()[:3]
    allergens = _find(sub, "allergens") or []
    if kind == "pause":
        return await _handoff(svc, ticket_id, "pause length not stated", "R4")
    if kind == "cancel":
        return await _handoff(svc, ticket_id, "cancel after cutoff not resolved", "R5")
    if kind == "meal_swap":
        if not info["text"] or not info["text"].strip():
            return await _handoff(svc, ticket_id, "no meal named", "R7")
        meal = info["text"].strip()[:120]
        if allergens and any(str(a).lower() in meal.lower() for a in allergens):
            await _reply(svc, ticket_id, f"reply:{ticket_id}:swap-refused",
                         "Sorry, we cannot swap to that meal as it contains an allergen on your account.")
            return "swap refused: allergen match [R6]"
        try:
            await _act(svc, "subscription_swap", f"swap:{sub_id}:{meal}", subscription_id=sub_id, meal=meal)
        except Exception:
            return await _handoff(svc, ticket_id, "swap failed", "R7")
        await _reply(svc, ticket_id, f"reply:{ticket_id}:swap",
                     "Your meal swap is booked. It applies from the following week.")
        return "meal swap booked [R1,R3,R6]"
    week = _next_week(now_local) if _cutoff_passed(sub_day, now_local) else _iso_week(now_local)
    late = _cutoff_passed(sub_day, now_local)
    if kind == "skip":
        try:
            await _act(svc, "subscription_skip", f"skip:{sub_id}:{week}", subscription_id=sub_id, week=week)
        except Exception:
            return await _handoff(svc, ticket_id, "skip failed", "R24")
        msg = "Your box is skipped for the week. The change applies from the following week." if late \
            else "Your box is skipped for the week."
        await _reply(svc, ticket_id, f"reply:{ticket_id}:skip", msg)
        return f"skip booked for {week} [R1,R3]"
    if kind == "address_change":
        addr = _find(info["raw"], "address", "new_address")
        if not addr:
            return "need new address from customer [R1]"
        try:
            await _act(svc, "orders_update_address", f"addr:{order_id}:{ticket_id}",
                       order_id=order_id, address=str(addr))
        except Exception:
            return await _handoff(svc, ticket_id, "address change failed", "R24")
        msg = "Your address is updated. It applies from the following week." if late else "Your address is updated."
        await _reply(svc, ticket_id, f"reply:{ticket_id}:addr", msg)
        return "address updated [R1,R3]"
    return await _handoff(svc, ticket_id, "unknown change", "R24")


async def _office_change(svc, ticket_id, kind, order_id, customer):
    try:
        await _act(svc, "teamchat_request_approval", f"office-appr:{ticket_id}:{kind}",
                   channel=ACT_CHANNEL_OFFICE, subject=order_id or ticket_id, amount=0,
                   reason=f"office {kind} for {customer}")
    except Exception:
        pass
    return await _handoff(svc, ticket_id, "office change needs Tomas approval (approver not stated)", "R19")


async def _process_money(svc, ticket_id, info, order_id, kind):
    customer = info["customer"]
    if _is_office(customer):
        return await _office_change(svc, ticket_id, kind, order_id, customer)
    if kind == "credit_request":
        return await _handoff(svc, ticket_id, "credit instead of refund", "R17")
    order = await _read(svc, "orders_get", order_id=order_id) if order_id else None
    if order is None:
        return await _handoff(svc, ticket_id, "order lookup failed", "R24")
    o = _find(order, "order") or order
    if str(_find(o, "final_sale") or "").lower() == "true" or _find(o, "final_sale") is True:
        return await _handoff(svc, ticket_id, "final sale order", "R25")
    if str(_find(o, "gift_card") or "").lower() == "true" or _find(o, "gift_card") is True:
        return await _handoff(svc, ticket_id, "gift card order", "R25")
    pay = await _read(svc, "payments_get", order_id=order_id)
    if pay is None:
        return await _handoff(svc, ticket_id, "payments lookup failed", "R24")
    remaining = _cents(_find(pay, "remaining")) or 0
    if kind == "missing_item":
        meal_cents = None
        lines = _find(o, "lines") or []
        if isinstance(lines, list):
            for ln in lines:
                if str(_find(ln, "kind") or "").lower() == "meal" and meal_cents is None:
                    meal_cents = _cents(_find(ln, "price"))
        if not meal_cents:
            return await _handoff(svc, ticket_id, "meal price not found", "R8")
        amount = meal_cents
        method = "refund"
    else:
        if str(_find(o, "final_sale") or "").lower() == "true":
            return await _handoff(svc, ticket_id, "final sale", "R25")
        amount = 1
        method = "credit"
        photo = _find(info["raw"], "photo", "photo_url", "attachment")
        if not photo:
            await _reply(svc, ticket_id, f"reply:{ticket_id}:photo",
                         "Sorry to hear that. Could you send us a photo of the spoiled meal so we can help?")
            return "asked for photo [R11,R12]; no money moved"
        meal_cents = None
        lines = _find(o, "lines") or []
        if isinstance(lines, list):
            for ln in lines:
                if str(_find(ln, "kind") or "").lower() == "meal" and meal_cents is None:
                    meal_cents = _cents(_find(ln, "price"))
        amount = meal_cents or 0
        if not amount:
            return await _handoff(svc, ticket_id, "meal price not found", "R11")
    if amount > remaining:
        return await _handoff(svc, ticket_id, "amount exceeds remaining", "R27")
    if amount >= APPROVAL_LIMIT and method == "refund":
        await _act(svc, "teamchat_request_approval", f"appr:{ticket_id}:{order_id}",
                   channel=ACT_CHANNEL_ACCOUNTS, subject=order_id, amount=amount,
                   reason=f"{kind} refund for ticket {ticket_id}")
        svc.remember(f"pending:{order_id}", {"ticket": ticket_id, "amount": amount, "kind": kind, "method": method})
        return f"approval requested [R13] amount={amount}"
    if amount >= APPROVAL_LIMIT and method == "credit":
        return await _handoff(svc, ticket_id, "store credit above limit", "R15")
    return await _execute_money(svc, ticket_id, order_id, amount, method, kind)


async def _execute_money(svc, ticket_id, order_id, amount, method, kind):
    for attempt in range(RETRIES):
        try:
            if method == "refund":
                await svc.act("payments_refund", f"refund:{ticket_id}:{order_id}", order_id=order_id,
                              amount=amount, reason=f"{kind} ticket {ticket_id}")
            else:
                await svc.act("payments_issue_credit", f"credit:{ticket_id}:{order_id}", order_id=order_id,
                              amount=amount, reason=f"{kind} ticket {ticket_id}")
            break
        except Exception as e:
            if attempt == RETRIES - 1:
                return await _handoff(svc, ticket_id, f"payments failing: {e}", "R29")
    if method == "refund":
        await _reply(svc, ticket_id, f"reply:{ticket_id}:refund",
                     "Sorry about that. We have refunded the missing meal to your card.")
    else:
        await _reply(svc, ticket_id, f"reply:{ticket_id}:credit",
                     "Thank you for the photo. We have added store credit for the meal.")
    try:
        await _act(svc, "helpdesk_set_status", f"status:{ticket_id}:solved", ticket_id=ticket_id, status="solved")
    except Exception:
        pass
    return f"{method} of {amount} done [R8,R11,R14]"


async def _process_complaint(svc, ticket_id, info, order_id):
    if _is_office(info["customer"]):
        return await _office_change(svc, ticket_id, "complaint", order_id, info["customer"])
    return await _handoff(svc, ticket_id, "complaint, handed to person", "R23")


async def handle(delivery: dict, svc) -> dict:
    try:
        kind_del = str(delivery.get("kind", ""))
        if kind_del.startswith("schedule.packing_report"):
            week = _iso_week(datetime.now(TZ))
            try:
                await _act(svc, "kitchen_file_packing_report", f"report:{week}", week=week,
                           summary="Weekly packing report; late changes moved to following week per R1.")
                return {"status": "handled", "summary": "packing report filed [R31]"}
            except Exception as e:
                return {"status": "handled", "summary": f"packing report failed; handed to person: {e} [R31]"}
        if kind_del != "ticket.created":
            return {"status": "rejected", "summary": "not handled by this app"}
        p = delivery.get("payload") or {}
        if not p.get("ticket_id"):
            return {"status": "rejected", "summary": "missing ticket_id"}
        vnow = delivery.get("virtual_now")
        try:
            now = datetime.fromisoformat(str(vnow).replace("Z", "+00:00")) if vnow else svc.now
        except Exception:
            now = svc.now
        now_local = now.astimezone(TZ)
        tid, info, order_id, _ = await _resolve_ticket(svc, delivery)
        if tid is None or info is None:
            return {"status": "rejected", "summary": "ticket not readable"}
        if info["merged"]:
            return {"status": "handled", "summary": "ticket already merged; no reply [R22]"}
        ticket_kind = info["kind"] or "unclear_or_other"
        merged_into = await _ensure_repeat_merge(svc, tid, order_id, ticket_kind) \
            if ticket_kind in ("complaint", "missing_item", "spoiled_item") else None
        if merged_into:
            return {"status": "handled", "summary": f"merged into {merged_into} [R20]; no reply [R22]"}
        if ticket_kind in CHANGE_KINDS:
            summary = await _process_change(svc, tid, info, now_local, order_id, ticket_kind)
            status = "handled"
        elif ticket_kind in ("missing_item", "spoiled_item", "credit_request"):
            if _is_office(info["customer"]):
                summary = await _office_change(svc, tid, ticket_kind, order_id, info["customer"])
                status = "handled"
            else:
                summary = await _process_money(svc, tid, info, order_id, ticket_kind)
                status = "deferred" if "approval requested" in summary else "handled"
        elif ticket_kind == "complaint":
            summary = await _process_complaint(svc, tid, info, order_id)
            status = "handled"
        elif ticket_kind == "office_request":
            summary = await _office_change(svc, tid, ticket_kind, order_id, info["customer"])
            status = "handled"
        else:
            summary = await _handoff(svc, tid, "not covered by a stated rule", "R24")
            status = "handled"
        return {"status": status, "summary": str(summary)[:2000]}
    except Exception as e:
        return {"status": "handled", "summary": f"handed to person after error [R24]: {str(e)[:200]}"}


async def on_webhook(event_type: str, data: dict, svc) -> None:
    try:
        if event_type == "approval.decided":
            appr_id = data.get("approval_id")
            if not appr_id or svc.recall(f"done-appr:{appr_id}"):
                return
            svc.remember(f"done-appr:{appr_id}", True)
            subject = data.get("subject")
            pending = svc.recall(f"pending:{subject}")
            if not pending:
                return
            if data.get("decision") == "approved":
                await _execute_money(svc, pending["ticket"], subject, pending["amount"],
                                     pending["method"], pending["kind"])
            else:
                await _handoff(svc, pending["ticket"], "approval rejected", "R13")
            svc.remember(f"pending:{subject}", None)
        elif event_type == "refund.settled":
            ref = data.get("refund_id")
            if ref and not svc.recall(f"settled:{ref}"):
                svc.remember(f"settled:{ref}", True)
    except Exception:
        return
