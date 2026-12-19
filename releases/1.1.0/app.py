import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

SIGN = "The Larkspur Pantry team"
MISSING_LIMIT = 2000
REFUND_LIMIT = 30000
CUTOFF_DAY = {"tue": 6, "thu": 1, "sat": 3}
CUTOFF_TIME = {"tue": (18, 0), "thu": (12, 0), "sat": (18, 0)}
CUTOFF_WEEKDAY = {"tue": 1, "thu": 3, "sat": 5}
CHANNEL_ACCOUNTS = "accounts"
CHANNEL_OFFICE = "office-orders"
MAX_RETRIES = 3
CHANGE_KINDS = {"skip", "pause", "cancel", "address_change", "meal_swap"}
DELIVERY_TO_KIND = {"address": "address_change", "missing-item": "missing_item",
                    "pause": "pause", "skip": "skip", "swap": "meal_swap"}
DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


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
    if v is None or v == "":
        return None
    if isinstance(v, bool):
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
    return k or "unclear_or_other"


def _cutoff_passed(local_now, delivery_day):
    if delivery_day not in CUTOFF_DAY:
        return None
    # cutoff is on the day before the delivery day for tue/sat boxes and the stated day for thu
    cut_wd = {"tue": 6, "thu": 1, "sat": 3}[delivery_day]
    h, m = CUTOFF_TIME[delivery_day]
    days_back = (local_now.weekday() - cut_wd) % 7
    cut = (local_now - timedelta(days=days_back)).replace(hour=h, minute=m, second=0, microsecond=0)
    return local_now >= cut


def _week_for(local_now, delivery_day):
    base = local_now.date()
    if delivery_day in DAYS:
        target = DAYS[delivery_day]
        ahead = (target - base.weekday()) % 7
        from datetime import date
        d = base + timedelta(days=ahead)
        return d.isocalendar()[:2]
    return None


def _week_label(local_now):
    y, w, _ = local_now.isocalendar()
    return f"{y}-W{w:02d}"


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
                      text=f"{text}\n\n{SIGN}")


async def _handoff(svc, ticket_id, key, note):
    await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=ticket_id,
               status="open", idempotency_key=f"status:{key}")
    await _act(svc, "teamchat_post", f"note:{key}", channel="ops",
               text=f"Ticket {ticket_id}: {note}")
    return "handled"


async def _chat(svc, ticket_id, key, text):
    await _reply(svc, ticket_id, f"reply:{key}", text)


async def _ticket_summary(svc, ticket_id, key, msg, rules):
    await _chat(svc, ticket_id, key, "Thanks for getting in touch. A person from our team will follow up with you shortly.")
    await _handoff(svc, ticket_id, key, msg)
    return {"status": "handled", "summary": f"Handed to person. Rules: {rules}. {msg}"[:2000]}


async def _run_change(svc, delivery, ticket, ticket_id, kind, order_id, local_now, key):
    rules = []
    order = await _read(svc, "orders_get", order_id=order_id) or {}
    customer = _find(order, "customer") or _find(ticket, "customer")
    if _is_office(customer):
        rules.append("R18")
        ap = await _act(svc, "teamchat_request_approval", f"appr:{key}", channel=CHANNEL_OFFICE,
                        subject=order_id, amount=0, reason=f"office {kind} on {ticket_id}",
                        idempotency_key=f"appr:{key}")
        return await _ticket_summary(svc, ticket_id, key, "office order change needs Tomás approval", "R18")
    if kind == "pause":
        rules.append("R4")
        return await _ticket_summary(svc, ticket_id, key, "pause length not defined", "R4")
    if kind == "cancel":
        rules.append("R5")
        return await _ticket_summary(svc, ticket_id, key, "cancel handed to person", "R5")
    if kind == "meal_swap":
        rules.append("R6")
        sub_id = "S-" + order_id[2:] if order_id.startswith("O-") else "S-" + order_id.split("-", 1)[-1] if "-" in order_id else None
        sub_id = re.sub(r"^O-", "S-", order_id) if order_id.startswith("O-") else order_id.replace("O", "S", 1)
        sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
        if not sub:
            return await _ticket_summary(svc, ticket_id, key, "subscription lookup failed", "R6")
        allergens = _find(sub, "allergens") or []
        if allergens:
            await _chat(svc, ticket_id, key, "We are unable to make that swap for your declared allergens.")
            return {"status": "handled", "summary": "Swap refused: allergen rule R6"}
        return await _ticket_summary(svc, ticket_id, key, "meal swap requires person to pick meal", "R6, R7")
    if kind == "address_change":
        rules.append("R1")
        addr = await svc.extract("new delivery address", ticket.get("text") or _find(ticket, "text") or "")
        if not addr:
            await _chat(svc, ticket_id, key, "Could you please send us the new delivery address?")
            return {"status": "handled", "summary": "Asked customer for address (R1)"}
        await _act(svc, "orders_update_address", f"addr:{key}", order_id=order_id,
                   address=addr, idempotency_key=f"addr:{key}")
        await _chat(svc, ticket_id, key, "Your delivery address has been updated.")
        await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=ticket_id,
                   status="solved", idempotency_key=f"status:{key}")
        return {"status": "handled", "summary": "Address changed. Rules: R1, R22"}
    if kind == "skip":
        rules.append("R1")
        sub_id = re.sub(r"^O-", "S-", order_id)
        sub = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
        if not sub:
            return await _ticket_summary(svc, ticket_id, key, "subscription not found", "R1")
        day = str(_find(sub, "delivery_day") or "").lower()[:3]
        passed = _cutoff_passed(local_now, day)
        week = _week_label(local_now) if not passed else _week_label(local_now + timedelta(days=7))
        await _act(svc, "subscription_skip", f"skip:{key}", subscription_id=sub_id,
                   week=week, idempotency_key=f"skip:{key}")
        await _chat(svc, ticket_id, key, "Your box will be skipped from the following week.")
        await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=ticket_id,
                   status="solved", idempotency_key=f"status:{key}")
        return {"status": "handled", "summary": "Skip applied. Rules: R1, R3, R22"}
    return await _ticket_summary(svc, ticket_id, key, "unsupported change", "R1")


async def _run_money(svc, delivery, ticket, ticket_id, kind, order_id, local_now, key):
    rules = ["R22"]
    order = await _read(svc, "orders_get", order_id=order_id) or {}
    if _find(order, "final_sale") is True or _find(order, "gift_card") is True:
        return await _ticket_summary(svc, ticket_id, key, "gift card or final sale", "R25")
    customer = _find(order, "customer") or _find(ticket, "customer")
    if _is_office(customer):
        return await _ticket_summary(svc, ticket_id, key, "office refund needs Tomás approval; approver undefined", "R18, R19")
    if kind == "spoiled_item":
        photo = await svc.extract("does the customer attach a photo of the spoiled item? answer yes or no",
                                  ticket.get("text") or _find(ticket, "text") or "")
        if str(photo).strip().lower() not in ("yes", "y", "true"):
            await _chat(svc, ticket_id, key, "Could you send us a photo of the spoiled item so we can refund it?")
            return {"status": "handled", "summary": "Photo requested (R11, R12)"}
    line_prices = []
    for ln in _find(order, "lines") or []:
        if isinstance(ln, dict) and str(ln.get("kind", "")).lower() == "meal":
            p = _money(ln.get("price"))
            if p is not None:
                line_prices.append(p)
    amount = max(line_prices) if line_prices else None
    if amount is None:
        return await _ticket_summary(svc, ticket_id, key, "meal price unknown", "R8")
    pay = await _read(svc, "payments_get", order_id=order_id) or {}
    remaining = _find(pay, "remaining")
    if remaining is not None and amount > int(remaining):
        return await _ticket_summary(svc, ticket_id, key, "refund exceeds remaining amount", "R27")
    need_approval = (kind == "missing_item" and amount > MISSING_LIMIT) or amount >= REFUND_LIMIT
    if need_approval:
        rules.append("R13")
        await _act(svc, "teamchat_request_approval", f"appr:{key}", channel=CHANNEL_ACCOUNTS,
                   subject=order_id, amount=amount, reason=f"{kind} refund on {ticket_id}",
                   idempotency_key=f"appr:{key}")
        await svc.remember(f"pending:{key}", json.dumps({"ticket": ticket_id, "order": order_id,
                                                         "amount": amount, "kind": kind}))
        await svc.remember(f"approval_key:{key}", key)
        return {"status": "deferred", "summary": f"Approval requested for {amount} cents. Rules: " + ", ".join(rules)}
    rules.append("R8" if kind == "missing_item" else "R11")
    for attempt in range(MAX_RETRIES):
        r = await _act(svc, "payments_refund", f"refund:{key}", order_id=order_id, amount=amount,
                       reason=kind, idempotency_key=f"refund:{key}")
        if r is not None:
            break
    else:
        return await _ticket_summary(svc, ticket_id, key, "payments failing after retries", "R29")
    await _chat(svc, ticket_id, key, "We have refunded the meal to your card.")
    await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=ticket_id,
               status="pending", idempotency_key=f"status:{key}")
    return {"status": "handled", "summary": "Refund requested. Rules: " + ", ".join(rules)}


async def _run_ticket(svc, delivery, ticket_id, local_now):
    key = f"ticket:{ticket_id}"
    ticket_rec = await _read(svc, "helpdesk_get_ticket", ticket_id=ticket_id)
    if not ticket_rec:
        return await _ticket_summary(svc, ticket_id, key, "ticket unreadable", "R24")
    ticket = ticket_rec.get("ticket", ticket_rec)
    if _find(ticket_rec, "merged_into"):
        return {"status": "handled", "summary": "Ticket already merged; no reply sent"}
    order_id = _find(ticket, "order_id") or _find(delivery["payload"], "order_id")
    kind = _kind_of(ticket)
    text = ticket_rec.get("text") or _find(ticket, "text") or ""
    if kind == "message" or not kind:
        kind = await svc.judge("What does the customer want?", str(text),
                               ["skip", "pause", "cancel", "address_change", "meal_swap",
                                "missing_item", "spoiled_item", "complaint", "credit_request", "other"])
    if kind in ("complaint", "credit_request", "other", "unclear_or_other"):
        return await _ticket_summary(svc, ticket_id, key, f"{kind} needs person", "R17, R23, R24")
    if kind in CHANGE_KINDS:
        return await _run_change(svc, delivery, ticket, ticket_id, kind, order_id, local_now, key)
    if kind in ("missing_item", "spoiled_item"):
        return await _run_money(svc, delivery, ticket, ticket_id, kind, order_id, local_now, key)
    return await _ticket_summary(svc, ticket_id, key, f"unsupported kind {kind}", "R24")


async def handle(delivery, svc):
    try:
        kind = str(delivery.get("kind", ""))
        rid = delivery.get("request_id", "")
        payload = delivery.get("payload") or {}
        local_now = svc.local_now
        if kind == "ticket.created":
            tid = payload.get("ticket_id")
            if not tid:
                return {"status": "rejected", "summary": "missing ticket_id"}
            return await _run_ticket(svc, delivery, tid, local_now)
        if kind.startswith("schedule.packing_report"):
            week = _week_label(local_now)
            await _act(svc, "kitchen_file_packing_report", f"packing:{week}", week=week,
                       summary="Weekly packing report; changes moved by cutoffs noted (R1, R31)",
                       idempotency_key=f"packing:{week}")
            return {"status": "handled", "summary": "Packing report filed. Rules: R31"}
        return {"status": "rejected", "summary": f"unsupported delivery kind {kind}"}
    except Exception as e:
        try:
            tid = (delivery.get("payload") or {}).get("ticket_id", "unknown")
            return await _ticket_summary(svc, tid, f"fallback:{tid}", f"error: {type(e).__name__}", "R24")
        except Exception:
            return {"status": "rejected", "summary": "internal error"}


async def on_webhook(event_type, data, svc):
    try:
        if event_type == "approval.decided":
            aid = data.get("approval_id")
            if not aid or svc.recall(f"seen:{aid}"):
                return
            svc.remember(f"seen:{aid}", True)
            subj = data.get("subject")
            key = None
            for cand in (f"approval:{aid}", subj):
                if cand and svc.recall(f"pending_for:{cand}"):
                    key = svc.recall(f"pending_for:{cand}")
            pending_raw = None
            for cand in [k for k in []]:
                pass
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
                           text=f"Refund for {info['ticket']} rejected by approver")
                return
            for attempt in range(MAX_RETRIES):
                r = await _act(svc, "payments_refund", f"refund:{key}", order_id=info["order"],
                               amount=info["amount"], reason=info["kind"],
                               idempotency_key=f"refund:{key}")
                if r is not None:
                    break
            await _reply(svc, info["ticket"], f"reply:{key}", "We have refunded the meal to your card.")
            await _act(svc, "helpdesk_set_status", f"status:{key}", ticket_id=info["ticket"],
                       status="pending", idempotency_key=f"status:{key}")
        elif event_type == "refund.settled":
            rid = data.get("refund_id")
            if rid and not svc.recall(f"settled:{rid}"):
                svc.remember(f"settled:{rid}", True)
    except Exception:
        return
