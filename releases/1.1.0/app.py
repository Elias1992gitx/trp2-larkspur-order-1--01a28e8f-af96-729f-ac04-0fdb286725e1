import json
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

SIGN = "The Larkspur Pantry team"
MISSING_LIMIT = 2000
REFUND_LIMIT = 30000
CUTOFF_TIME = {"tue": (18, 0), "thu": (12, 0), "sat": (18, 0)}
CUTOFF_WEEKDAY = {"tue": 6, "thu": 1, "sat": 3}   # weekday on which the cutoff falls (Mon=0)
DELIVERY_WEEKDAY = {"tue": 1, "thu": 3, "sat": 5}
CHANNEL_ACCOUNTS = "accounts"
CHANNEL_OFFICE = "office-orders"
MAX_RETRIES = 3
CHANGE_KINDS = {"skip", "pause", "cancel", "address_change", "meal_swap"}
MONEY_KINDS = {"missing_item", "spoiled_item"}
DELIVERY_TO_KIND = {"address": "address_change", "missing-item": "missing_item",
                    "pause": "pause", "skip": "skip", "swap": "meal_swap",
                    "missing_item": "missing_item", "spoiled_item": "spoiled_item",
                    "address_change": "address_change", "meal_swap": "meal_swap",
                    "meal-swap": "meal_swap", "spoiled-item": "spoiled_item",
                    "credit_request": "credit_request", "complaint": "complaint",
                    "cancel": "cancel"}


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


def _money(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    try:
        return int((Decimal(str(v)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def _is_office(customer):
    return str(customer or "").lower().startswith("office-")


def _kind_of(ticket):
    k = str(_find(ticket, "kind") or "").lower()
    if k in DELIVERY_TO_KIND:
        return DELIVERY_TO_KIND[k]
    return k or "message"


def _cutoff_for(local_now, delivery_day):
    """Most recent cutoff datetime for a delivery day, relative to local_now."""
    cut_wd = CUTOFF_WEEKDAY[delivery_day]
    h, m = CUTOFF_TIME[delivery_day]
    days_back = (local_now.weekday() - cut_wd) % 7
    cut = (local_now - timedelta(days=days_back)).replace(hour=h, minute=m, second=0, microsecond=0)
    if cut > local_now:
        cut -= timedelta(days=7)
    return cut


def _next_cutoff(local_now, delivery_day):
    """The next cutoff strictly after local_now (or exactly at it counts as passed)."""
    cut = _cutoff_for(local_now, delivery_day)
    if cut <= local_now:
        cut += timedelta(days=7)
    return cut


def _cutoff_passed(local_now, delivery_day):
    if delivery_day not in CUTOFF_TIME:
        return None
    return local_now >= _next_cutoff(local_now, delivery_day)


def _week_label(d):
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _target_week(local_now, delivery_day):
    """ISO week of the box a change applies to (R1)."""
    if delivery_day not in CUTOFF_TIME:
        return _week_label(local_now.date())
    cut = _next_cutoff(local_now, delivery_day)
    # the box is delivered on DELIVERY_WEEKDAY in the week of the cutoff's following delivery day
    box_day = cut.date() + timedelta(days=(DELIVERY_WEEKDAY[delivery_day] - CUTOFF_WEEKDAY[delivery_day]) % 7)
    return _week_label(box_day)


async def _read(svc, tool, **args):
    try:
        r = await svc.read(tool, **args)
        return r if isinstance(r, dict) else {"value": r}
    except Exception:
        return None


async def _act(svc, tool, key, **args):
    try:
        return await svc.act(tool, key, **args)
    except Exception:
        return None


async def _reply(svc, ticket_id, key, text):
    return await _act(svc, "helpdesk_reply", key, ticket_id=ticket_id,
                      text=f"{text}\n\n{SIGN}", idempotency_key=key)


async def _handoff(svc, ticket_id, key, note):
    await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=ticket_id,
               status="open", idempotency_key=f"status:{key}")
    await _act(svc, "teamchat_post", f"note:{key}", channel="ops",
               text=f"Ticket {ticket_id}: {note}", idempotency_key=f"note:{key}")


async def _ticket_summary(svc, ticket_id, key, msg, rules, reply=True):
    if reply:
        await _reply(svc, ticket_id, f"reply:{key}",
                     "Thanks for getting in touch. A person from our team will follow up with you shortly.")
    await _handoff(svc, ticket_id, key, msg)
    return {"status": "handled", "summary": f"Handed to person. Rules: {rules}. {msg}"[:2000]}


def _sub_id_for(order_id, order, ticket):
    sid = _find(order, "subscription_id", "subscription")
    if sid:
        return str(sid)
    sid = _find(ticket, "subscription_id", "subscription")
    if sid:
        return str(sid)
    return order_id


async def _run_change(svc, delivery, ticket, ticket_id, kind, order_id, local_now, key, text):
    order = await _read(svc, "orders_get", order_id=order_id) or {}
    customer = _find(order, "customer") or _find(ticket, "customer")
    sub_id = _sub_id_for(order_id, order, ticket)
    if _is_office(customer):
        await _act(svc, "teamchat_request_approval", f"appr:{key}", channel=CHANNEL_OFFICE,
                   subject=order_id, amount=0, reason=f"office {kind} on {ticket_id}",
                   idempotency_key=f"appr:{key}")
        return await _ticket_summary(svc, ticket_id, key,
                                     "office order change needs Tomás approval (R18)", "R18", reply=True)
    if kind == "pause":
        return await _ticket_summary(svc, ticket_id, key, "pause length not defined", "R4")
    if kind == "cancel":
        return await _ticket_summary(svc, ticket_id, key, "cancel after cutoff unresolved", "R5")
    if kind == "meal_swap":
        sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
        if not sub:
            return await _ticket_summary(svc, ticket_id, key, "subscription lookup failed", "R6")
        allergens = _find(sub, "allergens") or []
        if allergens:
            meal = await svc.extract("which meal does the customer want swapped to?", text)
            if meal:
                await _reply(svc, ticket_id, f"reply:{key}",
                             "We are unable to make that swap for your declared allergens.")
                return {"status": "handled", "summary": "Swap refused for declared allergen. Rules: R6, R22"}
        return await _ticket_summary(svc, ticket_id, key, "meal swap needs a person (R7)", "R6, R7")
    if kind == "address_change":
        addr = await svc.extract("new delivery address", text)
        if not addr:
            await _reply(svc, ticket_id, f"reply:{key}",
                         "Could you please send us the new delivery address?")
            return {"status": "handled", "summary": "Asked customer for address. Rules: R22"}
        await _act(svc, "orders_update_address", f"addr:{key}", order_id=order_id,
                   address=addr, idempotency_key=f"addr:{key}")
        await _reply(svc, ticket_id, f"reply:{key}", "Your delivery address has been updated.")
        await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=ticket_id,
                   status="solved", idempotency_key=f"status:{key}")
        return {"status": "handled", "summary": "Address changed. Rules: R1, R22"}
    if kind == "skip":
        sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
        if not sub:
            return await _ticket_summary(svc, ticket_id, key, "subscription not found", "R1")
        day = str(_find(sub, "delivery_day") or "").lower()[:3]
        if day not in CUTOFF_TIME:
            return await _ticket_summary(svc, ticket_id, key, "delivery day unknown", "R1")
        week = _target_week(local_now, day)
        r = await _act(svc, "subscription_skip", f"skip:{key}", subscription_id=sub_id,
                       week=week, idempotency_key=f"skip:{key}")
        if r is None:
            return await _ticket_summary(svc, ticket_id, key, "skip failed", "R1")
        if _cutoff_passed(local_now, day):
            msg = "Your box will be skipped from the following week."
        else:
            msg = "Your box will be skipped for this week."
        await _reply(svc, ticket_id, f"reply:{key}", msg)
        await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=ticket_id,
                   status="solved", idempotency_key=f"status:{key}")
        return {"status": "handled", "summary": "Skip applied. Rules: R1, R3, R22"}
    return await _ticket_summary(svc, ticket_id, key, "unsupported change", "R1")


async def _run_money(svc, delivery, ticket, ticket_id, kind, order_id, local_now, key, text):
    rules = ["R22"]
    order = await _read(svc, "orders_get", order_id=order_id) or {}
    if _find(order, "final_sale") is True or _find(order, "gift_card") is True:
        return await _ticket_summary(svc, ticket_id, key, "gift card or final sale (R25)", "R25")
    customer = _find(order, "customer") or _find(ticket, "customer")
    if _is_office(customer):
        return await _ticket_summary(svc, ticket_id, key,
                                     "office refund needs Tomás approval (R18, R19)", "R18, R19")
    if kind == "spoiled_item":
        photo = await svc.extract("does the customer attach a photo of the spoiled item? answer yes or no", text)
        if str(photo).strip().lower() not in ("yes", "y", "true"):
            await _reply(svc, ticket_id, f"reply:{key}",
                         "Could you send us a photo of the spoiled item so we can refund it?")
            return {"status": "handled", "summary": "Photo requested. Rules: R11, R12, R22"}
    amount = None
    for ln in _find(order, "lines") or []:
        if isinstance(ln, dict) and str(ln.get("kind", "meal")).lower() == "meal":
            p = _money(ln.get("price"))
            if p is not None and (amount is None or p > amount):
                amount = p
    if amount is None:
        return await _ticket_summary(svc, ticket_id, key, "meal price unknown", "R8")
    pay = await _read(svc, "payments_get", order_id=order_id) or {}
    remaining = _money(_find(pay, "remaining"))
    if remaining is not None and amount > remaining:
        return await _ticket_summary(svc, ticket_id, key, "refund exceeds remaining amount", "R27")
    need_approval = (kind == "missing_item" and amount > MISSING_LIMIT) or amount >= REFUND_LIMIT
    if need_approval:
        rules.append("R13")
        await _act(svc, "teamchat_request_approval", f"appr:{key}", channel=CHANNEL_ACCOUNTS,
                   subject=order_id, amount=amount, reason=f"{kind} refund on {ticket_id}",
                   idempotency_key=f"appr:{key}")
        svc.remember(f"pending:{key}", json.dumps({"ticket": ticket_id, "order": order_id,
                                                   "amount": amount, "kind": kind}))
        svc.remember(f"pending_for:{order_id}", key)
        return {"status": "deferred", "summary": f"Approval requested for {amount} cents. Rules: " + ", ".join(rules)}
    rules.append("R8" if kind == "missing_item" else "R11")
    r = None
    for _ in range(MAX_RETRIES):
        r = await _act(svc, "payments_refund", f"refund:{key}", order_id=order_id, amount=amount,
                       reason=kind, idempotency_key=f"refund:{key}")
        if r is not None:
            break
    if r is None:
        return await _ticket_summary(svc, ticket_id, key, "payments failing after retries (R29)", "R29")
    await _reply(svc, ticket_id, f"reply:{key}", "We have refunded the meal to your card.")
    await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=ticket_id,
               status="pending", idempotency_key=f"status:{key}")
    return {"status": "handled", "summary": "Refund requested. Rules: " + ", ".join(rules)}


async def _run_ticket(svc, delivery, ticket_id, local_now):
    key = f"ticket:{ticket_id}"
    ticket_rec = await _read(svc, "helpdesk_get_ticket", ticket_id=ticket_id)
    if not ticket_rec:
        return await _ticket_summary(svc, ticket_id, key, "ticket unreadable", "R24")
    ticket = ticket_rec.get("ticket", ticket_rec)
    if _find(ticket_rec, "merged_into", "into_ticket_id"):
        return {"status": "handled", "summary": "Ticket already merged; no reply sent. Rules: R20"}
    payload = delivery.get("payload") or {}
    order_id = _find(ticket, "order_id") or payload.get("order_id")
    text = str(_find(ticket, "text", "body", "message") or "")
    kind = _kind_of(ticket)
    if kind not in CHANGE_KINDS | MONEY_KINDS | {"complaint", "credit_request", "unclear_or_other"}:
        kind = await svc.judge("What does the customer want?", text,
                               ["skip", "pause", "cancel", "address_change", "meal_swap",
                                "missing_item", "spoiled_item", "complaint", "credit_request", "other"])
        kind = str(kind).strip().lower()
        if kind == "other":
            kind = "unclear_or_other"
    if kind in ("complaint", "credit_request", "unclear_or_other"):
        return await _ticket_summary(svc, ticket_id, key, f"{kind} needs person (R17, R23, R24)", "R17, R23, R24")
    if kind in CHANGE_KINDS:
        return await _run_change(svc, delivery, ticket, ticket_id, kind, order_id, local_now, key, text)
    if kind in MONEY_KINDS:
        return await _run_money(svc, delivery, ticket, ticket_id, kind, order_id, local_now, key, text)
    return await _ticket_summary(svc, ticket_id, key, f"unsupported kind {kind}", "R24")


async def handle(delivery, svc):
    try:
        kind = str(delivery.get("kind", ""))
        payload = delivery.get("payload") or {}
        local_now = svc.local_now
        if kind == "ticket.created":
            tid = payload.get("ticket_id")
            if not tid:
                return {"status": "rejected", "summary": "missing ticket_id"}
            return await _run_ticket(svc, delivery, tid, local_now)
        if kind.startswith("schedule.packing_report"):
            week = _week_label(local_now.date())
            await _act(svc, "kitchen_file_packing_report", f"packing:{week}", week=week,
                       summary="Weekly packing report; changes moved by cutoffs noted (R1, R31)",
                       idempotency_key=f"packing:{week}")
            return {"status": "handled", "summary": "Packing report filed. Rules: R31"}
        return {"status": "rejected", "summary": f"unsupported delivery kind {kind}"}
    except Exception as e:
        try:
            tid = (delivery.get("payload") or {}).get("ticket_id", "unknown")
            return await _ticket_summary(svc, tid, f"fallback:{tid}",
                                         f"error: {type(e).__name__}", "R24")
        except Exception:
            return {"status": "rejected", "summary": "internal error"}


async def on_webhook(event_type, data, svc):
    try:
        if event_type == "approval.decided":
            aid = data.get("approval_id")
            if not aid or svc.recall(f"seen:{aid}"):
                return
            svc.remember(f"seen:{aid}", True)
            key = svc.recall(f"pending_for:{data.get('subject')}")
            if not key:
                return
            pending = svc.recall(f"pending:{key}")
            if not pending:
                return
            info = json.loads(pending)
            if data.get("decision") != "approved":
                await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=info["ticket"],
                           status="open", idempotency_key=f"status:{key}")
                await _act(svc, "teamchat_post", f"note:{key}", channel="ops",
                           text=f"Refund for {info['ticket']} rejected by approver",
                           idempotency_key=f"note:{key}")
                return
            r = None
            for _ in range(MAX_RETRIES):
                r = await _act(svc, "payments_refund", f"refund:{key}", order_id=info["order"],
                               amount=info["amount"], reason=info["kind"],
                               idempotency_key=f"refund:{key}")
                if r is not None:
                    break
            if r is None:
                await _handoff(svc, info["ticket"], key, "refund failed after approval (R29)")
                return
            await _reply(svc, info["ticket"], f"reply:{key}", "We have refunded the meal to your card.")
            await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=info["ticket"],
                       status="pending", idempotency_key=f"status:{key}")
        elif event_type == "refund.settled":
            rid = data.get("refund_id")
            if rid and not svc.recall(f"settled:{rid}"):
                svc.remember(f"settled:{rid}", True)
    except Exception:
        return
