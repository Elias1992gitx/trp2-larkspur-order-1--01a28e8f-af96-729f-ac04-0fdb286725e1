import json
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Dublin")
LIMIT_MINOR = 30000
ACCOUNTS_CHANNEL = "accounts"
OFFICE_CHANNEL = "office-orders"
OPS_CHANNEL = "ops"
OFFICE_PREFIX = "office-"
SIGNATURE = "The Larkspur Pantry team"
SIGNOFF = f"\n\n{SIGNATURE}"
MAX_RETRIES = 3
HANDOFF_REPLY = "Thanks for your message. A member of our team will follow up with you."

REPLY_SHORT = {
    "skip": "Thanks for letting us know. Your box is skipped and the change applies from the following week.",
    "address_change": "Thanks, we've updated the delivery address on your order.",
    "meal_swap": "Thanks, we've made your meal swap. The change applies from the following week.",
    "missing_item": "Sorry a meal was missing from your box. We've refunded it to your card.",
    "spoiled_item": "Sorry your meal arrived spoiled. We've added store credit for the meal.",
}

KINDS = {
    "skip", "pause", "cancel", "address_change", "meal_swap", "missing_item",
    "spoiled_item", "complaint", "credit_request", "office_request", "unclear_or_other",
}


# ---------- generic helpers ----------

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


def _to_cents(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(Decimal(str(v)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    s = str(v).replace("€", "").strip()
    try:
        d = Decimal(s)
    except Exception:
        return None
    if "." in s:
        return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return int(d)


def _truthy(v):
    return v is True or str(v).strip().lower() in ("true", "yes", "1")


def _is_office(customer):
    return isinstance(customer, str) and customer.lower().startswith(OFFICE_PREFIX)


def _result(status, text):
    return {"status": status, "summary": str(text)[:2000]}


async def _safe_read(svc, tool, **args):
    try:
        return await svc.read(tool, **args), None
    except Exception as e:
        return None, getattr(e, "code", None) or str(e)


async def _safe_act(svc, tool, key, **args):
    last = None
    for _ in range(MAX_RETRIES):
        try:
            return await svc.act(tool, key, **args), None
        except Exception as e:
            last = getattr(e, "code", None) or str(e)
            low = str(last).lower()
            if "brownout" not in low and "unavailable" not in low:
                break
    return None, last


async def _reply(svc, ticket_id, key, text):
    _, e = await _safe_act(svc, "helpdesk_reply", f"reply:{key}",
                           ticket_id=ticket_id, text=text + SIGNOFF)
    return e


async def _set_status(svc, ticket_id, key, status):
    return await _safe_act(svc, "helpdesk_set_status", f"status:{key}:{status}",
                           ticket_id=ticket_id, status=status)


async def _handoff(svc, ticket_id, key, note, rules="", reply=True):
    if reply:
        await _reply(svc, ticket_id, f"{key}:handoff", HANDOFF_REPLY)
    await _set_status(svc, ticket_id, key, "open")
    await _safe_act(svc, "teamchat_post", f"note:{key}", channel=OPS_CHANNEL,
                    text=f"Ticket {ticket_id}: {note} {rules}".strip())
    return f"handed to person {rules}".strip()


def _week_strings(svc):
    local = svc.local_now
    return local.strftime("%G-W%V"), local.strftime("%Y-%m-%d")


# ---------- ticket loading ----------

async def _load_ticket(svc, ticket_id):
    t, e = await _safe_read(svc, "helpdesk_get_ticket", ticket_id=ticket_id)
    if e or t is None:
        return None, e
    kind = str(_find(t, "kind") or "").lower()
    if kind not in KINDS:
        kind = "unclear_or_other"
    return {
        "kind": kind,
        "customer": _find(t, "customer"),
        "order_id": _find(t, "order_id"),
        "text": str(_find(t, "text") or ""),
        "merged": _find(t, "merged_into"),
        "subscription": _find(t, "subscription_id", "subscription"),
    }, None


async def _subscription_id(svc, info):
    if info.get("subscription"):
        return str(info["subscription"]), None
    if info.get("order_id"):
        o, e = await _safe_read(svc, "orders_get", order_id=info["order_id"])
        if not e and o is not None:
            sid = _find(o, "subscription_id", "subscription")
            if sid:
                return str(sid), None
    return None, "no subscription id"


# ---------- handlers ----------

async def _do_skip(svc, ticket_id, info, key):
    sub, err = await _subscription_id(svc, info)
    if not sub:
        await _handoff(svc, ticket_id, key, f"skip: {err}", rules="R1")
        return _result("handled", f"ticket {ticket_id} skip: no subscription; handed to person (R1)")
    week_iso, week_date = _week_strings(svc)
    _, e = await _safe_act(svc, "subscription_skip", f"skip:{sub}:{week_iso}",
                           subscription_id=sub, week=week_iso)
    if e:
        _, e = await _safe_act(svc, "subscription_skip", f"skip:{sub}:{week_date}",
                               subscription_id=sub, week=week_date)
    if e:
        await _handoff(svc, ticket_id, key, f"skip failed: {e}", rules="R1")
        return _result("handled", f"ticket {ticket_id} skip failed; handed to person (R1)")
    await _reply(svc, ticket_id, f"{key}:skip", REPLY_SHORT["skip"])
    await _set_status(svc, ticket_id, key, "solved")
    return _result("handled", f"ticket {ticket_id} skip applied (R1 R3 R22)")


async def _do_address(svc, ticket_id, info, key):
    addr = await svc.extract("new delivery address", info["text"])
    if not addr:
        await _reply(svc, ticket_id, f"{key}:ask", "Could you send us the new delivery address?")
        await _set_status(svc, ticket_id, key, "pending")
        return _result("handled", f"ticket {ticket_id} address: asked customer (R22)")
    _, e = await _safe_act(svc, "orders_update_address", f"addr:{info['order_id']}:{addr}",
                           order_id=info["order_id"], address=addr)
    if e:
        await _handoff(svc, ticket_id, key, f"address change failed: {e}", rules="R1")
        return _result("handled", f"ticket {ticket_id} address failed; handed to person (R1)")
    await _reply(svc, ticket_id, f"{key}:addr", REPLY_SHORT["address_change"])
    await _set_status(svc, ticket_id, key, "solved")
    return _result("handled", f"ticket {ticket_id} address updated (R1 R3 R22)")


async def _do_swap(svc, ticket_id, info, key):
    sub, err = await _subscription_id(svc, info)
    if not sub:
        await _handoff(svc, ticket_id, key, f"swap: {err}", rules="R6")
        return _result("handled", f"ticket {ticket_id} swap: no subscription; handed to person (R6)")
    s, e = await _safe_read(svc, "orders_get_subscription", subscription_id=sub)
    if e or s is None:
        await _handoff(svc, ticket_id, key, "swap: subscription lookup failed", rules="R6")
        return _result("handled", f"ticket {ticket_id} swap: lookup failed; handed to person (R6)")
    meal = await svc.extract("meal name the customer wants", info["text"])
    if not meal:
        await _handoff(svc, ticket_id, key, "swap: no meal named", rules="R6 R7")
        return _result("handled", f"ticket {ticket_id} swap: no meal; handed to person (R6)")
    allergens = [str(a).lower() for a in (_find(s, "allergens") or []) if a]
    meal_low = str(meal).lower()
    if any(a and (a in meal_low or meal_low in a) for a in allergens):
        await _reply(svc, ticket_id, f"{key}:allergen",
                     "Sorry, we can't swap in that meal as it contains an allergen on your account.")
        await _set_status(svc, ticket_id, key, "pending")
        return _result("handled", f"ticket {ticket_id} swap refused for allergen (R6)")
    _, e = await _safe_act(svc, "subscription_swap", f"swap:{sub}:{meal_low}",
                           subscription_id=sub, meal=meal)
    if e:
        await _handoff(svc, ticket_id, key, f"swap failed: {e}", rules="R6 R7")
        return _result("handled", f"ticket {ticket_id} swap failed; handed to person (R7)")
    await _reply(svc, ticket_id, f"{key}:swap", REPLY_SHORT["meal_swap"])
    await _set_status(svc, ticket_id, key, "solved")
    return _result("handled", f"ticket {ticket_id} swap applied (R6 R3 R22)")


def _meal_price(order):
    lines = _find(order, "lines") or []
    prices = []
    if isinstance(lines, list):
        for line in lines:
            if isinstance(line, dict) and str(_find(line, "kind") or "").lower() == "meal":
                p = _to_cents(_find(line, "price", "amount"))
                if p:
                    prices.append(p)
    if not prices:
        return None
    return prices[0] if len(set(prices)) == 1 else None


async def _do_money(svc, ticket_id, info, key, kind):
    order_id = info["order_id"]
    if not order_id:
        await _handoff(svc, ticket_id, key, "no order id", rules="R27")
        return _result("handled", f"ticket {ticket_id} money: no order id; handed to person")
    o, e = await _safe_read(svc, "orders_get", order_id=order_id)
    if e or o is None:
        await _handoff(svc, ticket_id, key, "order lookup failed", rules="R27")
        return _result("handled", f"ticket {ticket_id} money: order lookup failed (R27)")
    if _truthy(_find(o, "final_sale")) or _truthy(_find(o, "gift_card")):
        await _handoff(svc, ticket_id, key, "gift card or final sale", rules="R25")
        return _result("handled", f"ticket {ticket_id} gift/final sale: handed to person (R25)")
    pay, e = await _safe_read(svc, "payments_get", order_id=order_id)
    if e or pay is None:
        await _handoff(svc, ticket_id, key, "payments lookup failed", rules="R27")
        return _result("handled", f"ticket {ticket_id} payments lookup failed (R27)")
    remaining = _to_cents(_find(pay, "remaining")) or 0

    if kind == "spoiled_item":
        photo = await svc.extract("is a photo of the spoiled item attached (yes or empty)", info["text"])
        if not _truthy(photo):
            await _reply(svc, ticket_id, f"{key}:photo",
                         "Sorry about that. Could you send us a photo of the spoiled meal?")
            await _set_status(svc, ticket_id, key, "pending")
            return _result("handled", f"ticket {ticket_id} spoiled: asked for photo (R11 R12)")

    amount = _meal_price(o)
    if amount is None:
        await _handoff(svc, ticket_id, key, f"{kind}: meal price unknown", rules="R8 R9 R10")
        return _result("handled", f"ticket {ticket_id} {kind}: meal price unknown; handed to person (R8)")
    if amount > remaining:
        await _handoff(svc, ticket_id, key, "amount above remaining", rules="R27")
        return _result("handled", f"ticket {ticket_id} {kind}: above remaining; handed to person (R27)")
    if amount >= LIMIT_MINOR:
        return await _request_approval(svc, ticket_id, key, order_id, amount, kind)
    if kind == "spoiled_item":
        return await _credit(svc, ticket_id, key, order_id, amount)
    return await _refund(svc, ticket_id, key, order_id, amount, "missing item", kind)


async def _credit(svc, ticket_id, key, order_id, amount):
    _, e = await _safe_act(svc, "payments_issue_credit", f"credit:{order_id}:{ticket_id}",
                           order_id=order_id, amount=amount, reason="spoiled meal")
    if e:
        await _handoff(svc, ticket_id, key, f"credit failed: {e}", rules="R11 R29")
        return _result("handled", f"ticket {ticket_id} credit failed; handed to person (R29)")
    await _reply(svc, ticket_id, f"{key}:credit", REPLY_SHORT["spoiled_item"])
    await _set_status(svc, ticket_id, key, "solved")
    return _result("handled", f"ticket {ticket_id} store credit {amount}c issued (R11 R22)")


async def _refund(svc, ticket_id, key, order_id, amount, reason, kind):
    _, e = await _safe_act(svc, "payments_refund", f"refund:{order_id}:{ticket_id}",
                           order_id=order_id, amount=amount, reason=reason)
    if e:
        await _handoff(svc, ticket_id, key, f"refund failed: {e}", rules="R29")
        return _result("handled", f"ticket {ticket_id} refund failed; handed to person (R29)")
    await _reply(svc, ticket_id, f"{key}:refund", REPLY_SHORT.get(kind, REPLY_SHORT["missing_item"]))
    await _set_status(svc, ticket_id, key, "pending")
    return _result("deferred", f"ticket {ticket_id} refund {amount}c sent (R8 R14 R22); settles by webhook")


async def _request_approval(svc, ticket_id, key, order_id, amount, kind):
    channel = ACCOUNTS_CHANNEL
    _, e = await _safe_act(svc, "teamchat_request_approval", f"approve:{ticket_id}",
                           channel=channel, subject=ticket_id, amount=amount,
                           reason=f"{kind} refund for {order_id}")
    if e:
        await _handoff(svc, ticket_id, key, f"approval request failed: {e}", rules="R13")
        return _result("handled", f"ticket {ticket_id} approval failed; handed to person (R13)")
    svc.remember(f"pending:{ticket_id}", json.dumps(
        {"order_id": order_id, "amount": amount, "kind": kind, "ticket_id": ticket_id}))
    await _set_status(svc, ticket_id, key, "pending")
    return _result("deferred", f"ticket {ticket_id} refund {amount}c needs approval (R13); deferred")


async def _handle_ticket(delivery, svc):
    p = delivery.get("payload") or {}
    ticket_id = p.get("ticket_id")
    if not ticket_id:
        return _result("rejected", "missing ticket_id")
    info, err = await _load_ticket(svc, ticket_id)
    if err or info is None:
        await _handoff(svc, ticket_id, f"{ticket_id}:load", "could not read ticket")
        return _result("handled", f"ticket {ticket_id} read failed; handed to person")
    if info["merged"]:
        return _result("handled", f"ticket {ticket_id} already merged; no reply (R22)")
    key = str(ticket_id)
    kind = info["kind"]

    if _is_office(info["customer"]):
        await _handoff(svc, ticket_id, key, "office customer; route to Tomas", rules="R18")
        return _result("handled", f"ticket {ticket_id} office customer (R18): handed to person")

    if kind == "skip":
        return await _do_skip(svc, ticket_id, info, key)
    if kind == "address_change":
        return await _do_address(svc, ticket_id, info, key)
    if kind == "meal_swap":
        return await _do_swap(svc, ticket_id, info, key)
    if kind in ("missing_item", "spoiled_item"):
        return await _do_money(svc, ticket_id, info, key, kind)
    if kind == "pause":
        await _handoff(svc, ticket_id, key, "pause length needs person", rules="R4")
        return _result("handled", f"ticket {ticket_id} pause: handed to person (R4)")
    if kind == "cancel":
        await _handoff(svc, ticket_id, key, "cancel needs person", rules="R5")
        return _result("handled", f"ticket {ticket_id} cancel: handed to person (R5)")
    if kind == "credit_request":
        await _handoff(svc, ticket_id, key, "credit instead of refund", rules="R17 R16")
        return _result("handled", f"ticket {ticket_id} credit request: handed to person (R17)")
    if kind == "complaint":
        await _handoff(svc, ticket_id, key, "complaint", rules="R23")
        return _result("handled", f"ticket {ticket_id} complaint: handed to person (R23)")
    if kind == "office_request":
        await _handoff(svc, ticket_id, key, "office request", rules="R18 R19")
        return _result("handled", f"ticket {ticket_id} office request: handed to person (R18 R19)")
    await _handoff(svc, ticket_id, key, "uncovered request", rules="R24")
    return _result("handled", f"ticket {ticket_id} uncovered: handed to person (R24)")


# ---------- entry points ----------

async def handle(delivery: dict, svc) -> dict:
    kind = str(delivery.get("kind") or "")
    try:
        if kind == "ticket.created":
            return await _handle_ticket(delivery, svc)
        if kind == "schedule.packing_report":
            return await _packing_report(svc)
        return _result("rejected", f"unsupported delivery kind {kind}")
    except Exception as e:
        try:
            tid = (delivery.get("payload") or {}).get("ticket_id")
            if tid:
                await _handoff(svc, tid, f"{tid}:fail", f"app error: {type(e).__name__}")
        except Exception:
            pass
        return _result("handled", "app error; ticket handed to person")


async def _packing_report(svc):
    week_iso, _ = _week_strings(svc)
    summary = "Weekly packing report: changes applied and moved to the following week by cutoffs (R1, R31)."
    _, e = await _safe_act(svc, "kitchen_file_packing_report", f"packing:{week_iso}",
                           week=week_iso, summary=summary)
    if e:
        return _result("handled", f"packing report failed: {e}")
    return _result("handled", f"packing report filed for {week_iso} (R31)")


async def on_webhook(event_type: str, data: dict, svc) -> None:
    try:
        if event_type == "approval.decided":
            await _on_decision(data, svc)
    except Exception:
        return


async def _on_decision(data, svc):
    aid = data.get("approval_id")
    subject = data.get("subject")
    if not aid or not subject:
        return
    if svc.recall(f"decided:{aid}"):
        return
    raw = svc.recall(f"pending:{subject}")
    if not raw:
        return
    svc.remember(f"decided:{aid}", True)
    pend = json.loads(raw)
    ticket_id = pend["ticket_id"]
    key = str(ticket_id)
    if str(data.get("decision")).lower() == "approved":
        if pend["kind"] == "spoiled_item":
            await _credit(svc, ticket_id, key, pend["order_id"], pend["amount"])
        else:
            await _refund(svc, ticket_id, key, pend["order_id"], pend["amount"],
                          "approved missing item", pend["kind"])
    else:
        await _handoff(svc, ticket_id, key, "approval rejected", rules="R13")
