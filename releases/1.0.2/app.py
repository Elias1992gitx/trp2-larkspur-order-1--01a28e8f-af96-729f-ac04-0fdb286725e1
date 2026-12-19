import re
import json
from decimal import Decimal, ROUND_HALF_UP

LIMIT = 30000
CUR = "EUR"
ACCOUNTS = "accounts"
OFFICE_CH = "office-orders"
SIG = "The Larkspur Pantry team"
MAX_RETRY = 3
REPORT_KIND = "schedule.packing_report"
KIND_MAP = {
    "address": "address_change",
    "address_change": "address_change",
    "missing-item": "missing_item",
    "missing_item": "missing_item",
    "pause": "pause",
    "skip": "skip",
    "swap": "meal_swap",
    "meal_swap": "meal_swap",
    "cancel": "cancel",
    "spoiled": "spoiled_item",
    "spoiled_item": "spoiled_item",
    "complaint": "complaint",
    "credit_request": "credit_request",
    "office_request": "office_request",
    "gift_card": "unclear_or_other",
    "final_sale": "unclear_or_other",
    "delivery_day": "unclear_or_other",
}
JUDGE_OPTS = ["missing item", "spoiled item", "skip", "pause", "cancel", "swap",
              "address change", "complaint", "credit request", "other"]
JUDGE_MAP = {
    "missing item": "missing_item", "spoiled item": "spoiled_item", "skip": "skip",
    "pause": "pause", "cancel": "cancel", "swap": "meal_swap",
    "address change": "address_change", "complaint": "complaint",
    "credit request": "credit_request", "other": "unclear_or_other",
}
SHIFT_RULES = {"skip", "pause", "cancel", "address_change", "meal_swap"}
MONEY_RULES = {"missing_item", "spoiled_item"}


def _ci(d, *names):
    if isinstance(d, dict):
        low = {str(k).lower(): v for k, v in d.items()}
        for n in names:
            if n.lower() in low and low[n.lower()] is not None:
                return low[n.lower()]
        for v in d.values():
            r = _ci(v, *names)
            if r is not None:
                return r
    elif isinstance(d, list):
        for v in d:
            r = _ci(v, *names)
            if r is not None:
                return r
    return None


def _cents(price):
    try:
        return int((Decimal(str(price)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def _week_fmt(now):
    return now.strftime("%G-W%V")


async def _read(svc, tool, **a):
    try:
        return await svc.read(tool, **a)
    except Exception:
        return None


async def _act(svc, tool, key, **a):
    try:
        return await svc.act(tool, key, **a)
    except Exception:
        return None


async def _act_retry(svc, tool, key, **a):
    for _ in range(MAX_RETRY):
        r = await _act(svc, tool, key, **a)
        if r is not None:
            return r
    return None


async def _hand(svc, tid, key_base, note, rules):
    await _act(svc, "helpdesk_set_status", f"status:{key_base}", ticket_id=tid, status="open")
    await _act(svc, "teamchat_post", f"note:{key_base}", channel="ops",
               text=f"Ticket {tid}: {note}. Rules: {rules}")
    await _reply(svc, tid, key_base, "A member of our team will follow up with you shortly.")
    return {"status": "handled", "summary": f"handed to person; rules {rules}"}


async def _reply(svc, tid, key_base, text):
    return await _act(svc, "helpdesk_reply", f"reply:{key_base}", ticket_id=tid,
                      text=f"{text} {SIG}")


async def _classify(svc, kind, text):
    if kind and kind != "message":
        return KIND_MAP.get(kind.lower(), "unclear_or_other")
    try:
        ans = await svc.judge("Classify this customer request.", text or "", JUDGE_OPTS)
    except Exception:
        return "unclear_or_other"
    return JUDGE_MAP.get(str(ans).strip().lower(), "unclear_or_other")


def _subscription_id(order_id):
    if not order_id:
        return ""
    return re.sub(r"^O-", "S-", order_id) if order_id.startswith("O-") else order_id


async def _order_info(svc, order_id):
    o = await _read(svc, "orders_get", order_id=order_id)
    return o or {}


def _is_office(customer):
    return bool(customer) and str(customer).lower().startswith("office-")


def _meal_price(lines, item):
    for ln in lines or []:
        if not isinstance(ln, dict):
            continue
        if str(ln.get("kind", "meal")).lower() != "meal":
            continue
        name = str(ln.get("item", ln.get("name", "")))
        if not item or item.lower() in name.lower():
            return _cents(ln.get("price"))
    return None


async def handle(delivery, svc):
    try:
        return await _handle(delivery, svc)
    except Exception as e:
        return {"status": "rejected", "summary": f"error, not handled: {type(e).__name__}"}


async def _handle(delivery, svc):
    kind = delivery.get("kind", "")
    if kind == REPORT_KIND:
        return await _packing_report(svc)
    if kind != "ticket.created":
        return {"status": "rejected", "summary": f"unknown delivery kind {kind}"}
    payload = delivery.get("payload") or {}
    tid = payload.get("ticket_id")
    if not tid:
        return {"status": "rejected", "summary": "missing ticket_id"}

    t = await _read(svc, "helpdesk_get_ticket", ticket_id=tid)
    if not t:
        return await _hand_only(svc, tid, "ticket unreadable")
    if _ci(t, "merged_into"):
        return {"status": "handled", "summary": "ticket already merged; no reply"}
    text = _ci(t, "text") or ""
    order_id = payload.get("order_id") or _ci(t, "order_id")
    customer = _ci(t, "customer")
    rk = await _classify(svc, _ci(t, "kind") or "", text)

    if rk == "unclear_or_other":
        return await _hand(svc, tid, tid, "unclassified request", "R24")

    if rk == "complaint":
        return await _complaint(svc, tid, order_id, customer, text)

    if order_id and not customer:
        o = await _order_info(svc, order_id)
        customer = _ci(o, "customer")
    if rk == "credit_request":
        return await _hand(svc, tid, tid, "credit instead of refund requested", "R17")
    office = _is_office(customer)
    if office and (rk in SHIFT_RULES | MONEY_RULES or rk == "office_request"):
        r = await _act(svc, "teamchat_request_approval", f"appr:office:{tid}", channel=OFFICE_CH,
                       subject=str(order_id or tid), amount=0,
                       reason=f"office change {rk} on {tid} (R18)")
        if r is None:
            return await _hand(svc, tid, tid, "office approval request failed", "R18")
        svc.remember(f"pending:{tid}", json.dumps({"rk": rk, "order": order_id, "office": True}))
        return {"status": "deferred", "summary": f"R18 office approval requested for {tid}"}
    if rk == "office_request":
        return await _hand(svc, tid, tid, "office request, approver unknown", "R19")

    if rk in SHIFT_RULES:
        return await _shift(svc, tid, rk, order_id, text)
    if rk in MONEY_RULES:
        return await _money(svc, tid, rk, order_id, customer, text)
    return await _hand(svc, tid, tid, f"{rk} not covered", "R30")


async def _hand_only(svc, tid, note):
    await _act(svc, "teamchat_post", f"note:{tid}", channel="ops", text=f"Ticket {tid}: {note}")
    return {"status": "handled", "summary": f"handed to person: {note}"}


async def _shift(svc, tid, rk, order_id, text):
    now = svc.now
    cut = await _read(svc, "kitchen_get_cutoffs")
    if cut is None:
        return await _hand(svc, tid, tid, "cutoffs unreadable", "R1")
    if rk == "pause":
        return await _hand(svc, tid, tid, "pause length unknown", "R4")
    if rk == "cancel":
        return await _hand(svc, tid, tid, "cancel after cutoff unresolved", "R5")
    if rk == "meal_swap":
        return await _hand(svc, tid, tid, "swap substitute rule unknown", "R6 R7")
    if rk == "address_change":
        addr = await svc.extract("New delivery address?", text)
        if not addr:
            return await _hand(svc, tid, tid, "no address found", "R22")
        r = await _act(svc, "orders_update_address", f"addr:{tid}", order_id=order_id, address=addr)
        if r is None:
            return await _hand(svc, tid, tid, "address update failed", "R1")
        await _reply(svc, tid, tid, "Your delivery address is updated from the following week.")
        return await _solved(svc, tid, "address updated; R1 R3")
    sub = _subscription_id(order_id or "")
    s = await _read(svc, "orders_get_subscription", subscription_id=sub)
    if s is None:
        return await _hand(svc, tid, tid, "subscription unknown", "R1")
    r = await _act(svc, "subscription_skip", f"skip:{tid}", subscription_id=sub,
                   week=_week_fmt(now))
    if r is None:
        return await _hand(svc, tid, tid, "skip failed", "R1")
    await _reply(svc, tid, tid, "Your box is skipped; the change applies from the following week.")
    return await _solved(svc, tid, "skip applied; R1 R3")


async def _money(svc, tid, rk, order_id, customer, text):
    o = await _order_info(svc, order_id)
    if not o:
        return await _hand(svc, tid, tid, "order unreadable", "R27")
    if _ci(o, "final_sale") or _ci(o, "gift_card"):
        return await _hand(svc, tid, tid, "gift card or final sale", "R25")
    lines = _ci(o, "lines") or []
    if rk == "missing_item":
        item = await svc.extract("Which meal was missing?", text)
        price = _meal_price(lines, item)
        if price is None:
            return await _hand(svc, tid, tid, "meal price not found", "R10")
        pay = await _read(svc, "payments_get", order_id=order_id)
        if pay is None:
            return await _hand(svc, tid, tid, "payments unreadable", "R27")
        remaining = _cents(_ci(pay, "remaining")) or 0
        if price > remaining:
            return await _hand(svc, tid, tid, "above remaining amount", "R27")
        if price >= LIMIT:
            return await _approve(svc, tid, order_id, price, "missing_item")
        return await _refund(svc, tid, order_id, price, "missing item refund", "R8 R9 R14")
    photo = await svc.extract("Has the customer sent a photo? Reply yes or no.", text)
    if str(photo).strip().lower() != "yes":
        await _reply(svc, tid, tid, "Could you send us a photo of the spoiled meal?")
        await _act(svc, "helpdesk_set_status", f"pend:{tid}", ticket_id=tid, status="pending")
        return {"status": "handled", "summary": "photo requested; R11 R12"}
    item = await svc.extract("Which meal was spoiled?", text)
    price = _meal_price(lines, item)
    if price is None or price >= LIMIT:
        return await _hand(svc, tid, tid, "credit above limit or price unknown", "R11 R15")
    pay = await _read(svc, "payments_get", order_id=order_id)
    if pay is None:
        return await _hand(svc, tid, tid, "payments unreadable", "R27")
    remaining = _cents(_ci(pay, "remaining")) or 0
    if price > remaining:
        return await _hand(svc, tid, tid, "above remaining amount", "R27")
    r = await _act_retry(svc, "payments_issue_credit", f"credit:{tid}", order_id=order_id,
                         amount=price, reason="spoiled meal R11")
    if r is None:
        return await _hand(svc, tid, tid, "credit failed", "R29")
    await _reply(svc, tid, tid, "We have added store credit for the meal.")
    return await _solved(svc, tid, "credit issued; R11")


async def _approve(svc, tid, order_id, amount, rk):
    r = await _act(svc, "teamchat_request_approval", f"appr:{tid}", channel=ACCOUNTS,
                   subject=str(order_id), amount=amount, reason=f"{rk} refund {tid} R13")
    if r is None:
        return await _hand(svc, tid, tid, "approval request failed", "R13")
    svc.remember(f"pending:{tid}", json.dumps({"rk": rk, "order": order_id, "amount": amount}))
    return {"status": "deferred", "summary": f"R13 approval requested for {tid}"}


async def _refund(svc, tid, order_id, amount, reason, rules):
    r = await _act_retry(svc, "payments_refund", f"refund:{tid}", order_id=order_id,
                         amount=amount, reason=reason)
    if r is None:
        return await _hand(svc, tid, tid, "refund failed", "R29")
    await _reply(svc, tid, tid, "Your refund has been sent to your card.")
    return await _solved(svc, tid, f"refund sent; {rules}")


async def _complaint(svc, tid, order_id, customer, text):
    if order_id:
        ids = await _read(svc, "helpdesk_search", query=order_id)
        found = []
        if isinstance(ids, dict):
            found = _ci(ids, "tickets", "ids") or []
        elif isinstance(ids, list):
            found = ids
        others = [str(i) for i in found if str(i) != tid]
        if others:
            first = sorted(others)[0]
            await _act(svc, "helpdesk_merge", f"merge:{tid}", ticket_id=tid, into_ticket_id=first)
            return {"status": "handled", "summary": "merged repeat complaint; R20"}
    return await _hand(svc, tid, tid, "angry or general complaint", "R23 R21")


async def _solved(svc, tid, note):
    await _act(svc, "helpdesk_set_status", f"status:{tid}", ticket_id=tid, status="solved")
    return {"status": "handled", "summary": note}


async def _packing_report(svc):
    now = svc.now
    week = _week_fmt(now)
    r = await _act(svc, "kitchen_file_packing_report", f"report:{week}",
                   week=week, summary="weekly packing report")
    return {"status": "handled" if r is not None else "rejected",
            "summary": "packing report filed; R31"}


async def on_webhook(event_type, data, svc):
    try:
        await _on_webhook(event_type, data, svc)
    except Exception:
        return None


async def _on_webhook(event_type, data, svc):
    if event_type == "approval.decided":
        aid = data.get("approval_id")
        if aid is None or svc.recall(f"done:{aid}"):
            return
        svc.remember(f"done:{aid}", True)
        if data.get("decision") != "approved":
            return
        subj = str(data.get("subject", ""))
        tid = subj if subj else None
        if tid is None:
            return
        raw = svc.recall(f"pending:{tid}")
        if not raw:
            return
        info = json.loads(raw)
        if info.get("office"):
            return
        amount = int(_cents(data.get("amount")) or info.get("amount") or 0)
        await _act_retry(svc, "payments_refund", f"refund:{tid}", order_id=info["order"],
                         amount=amount, reason="approved refund R13")
        await _act(svc, "helpdesk_set_status", f"status:{tid}", ticket_id=tid, status="solved")
        await _act(svc, "helpdesk_reply", f"reply:{tid}", ticket_id=tid,
                   text=f"Your refund has been sent to your card. {SIG}")
        return
    if event_type == "refund.settled":
        if data.get("refund_id"):
            svc.remember(f"settled:{data.get('refund_id')}", True)
        return
