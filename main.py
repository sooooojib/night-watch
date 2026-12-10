"""Night Watch HTTP service: GET /health and POST /decide.

Each night (session_id) processes its events strictly in seq order. Events that arrive early wait in a
buffer; a missing seq is given up after config.gap_timeout_ms. Everything runs on one asyncio event loop,
so a night's state is only ever touched by one event at a time.
"""
import asyncio
import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from keywords import MONEY_TYPES
from night import Night
from validation import Invalid, validate_event

app = FastAPI(title="Night Watch")
nights = {}  # session_id -> Night


@app.get("/health")
def health():
    return {"status": "ok"}


def error(code, status=400):
    return JSONResponse({"error": code}, status_code=status)


def payload_key(ev):
    """What makes two deliveries 'the same event'. received_at is network noise, so it is ignored."""
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True, ensure_ascii=False)


@app.post("/decide")
async def decide(request: Request):
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return error("MALFORMED_JSON")
    if not isinstance(ev, dict):
        return error("MALFORMED_JSON")

    try:
        validate_event(ev)
    except Invalid as e:
        return error(e.code, e.status)

    sid, seq, etype = ev["session_id"], ev["seq"], ev["type"]
    key = payload_key(ev)
    night = nights.get(sid)

    if etype == "SESSION_START" and night is None:
        night = Night(sid, ev["config"])
        nights[sid] = night
    if night is None:
        return error("UNKNOWN_SESSION")

    # Unknown accounts (checked against this night's accounts)
    if etype in MONEY_TYPES and ev["account_id"] not in night.balances:
        return error("UNKNOWN_ACCOUNT")
    if etype == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in night.balances:
        return error("UNKNOWN_ACCOUNT")

    # Duplicates and stale events
    if seq in night.done:
        first_key, status, body = night.done[seq]
        if first_key != key:
            return error("PAYLOAD_MISMATCH", 409)
        return JSONResponse(body, status_code=status)
    if seq in night.pending:
        first_key, fut = night.pending[seq][1], night.pending[seq][2]
        if first_key != key:
            return error("PAYLOAD_MISMATCH", 409)
        status, body = await asyncio.shield(fut)
        return JSONResponse(body, status_code=status)
    if seq < night.next_seq:
        return error("STALE_SEQ", 409)  # the night already moved past this seq without it

    fut = asyncio.get_running_loop().create_future()
    night.pending[seq] = (ev, key, fut)
    await pump(night)
    status, body = await asyncio.shield(fut)
    return JSONResponse(body, status_code=status)


async def pump(night):
    """Process every buffered event whose turn has come, then arm the gap timer if something is missing."""
    if night.busy:
        return  # the running pump will pick new events up
    night.busy = True
    try:
        while night.next_seq in night.pending:
            seq = night.next_seq
            ev, key, fut = night.pending[seq]
            try:
                status, body = await night.process(ev)
            except Exception as e:  # never leave a request hanging
                print(f"[{night.session_id}] seq {seq} crashed: {e!r}", flush=True)
                status, body = 500, {"error": "INTERNAL"}
            night.done[seq] = (key, status, body)
            del night.pending[seq]
            night.next_seq += 1
            if not fut.done():
                fut.set_result((status, body))
    finally:
        night.busy = False
    arm_gap_timer(night)


def arm_gap_timer(night):
    """If later events are waiting for a missing seq, give that seq up after gap_timeout_ms."""
    if not night.pending:
        if night.timer:
            night.timer.cancel()
        night.timer = night.timer_seq = None
        return
    if night.timer and night.timer_seq == night.next_seq:
        return  # already waiting for this seq
    if night.timer:
        night.timer.cancel()
    night.timer_seq = night.next_seq
    loop = asyncio.get_running_loop()
    night.timer = loop.call_later(night.gap_ms / 1000, lambda: asyncio.ensure_future(on_gap(night)))


async def on_gap(night):
    night.timer = None
    if night.busy or not night.pending or night.next_seq in night.pending:
        night.timer_seq = None
        if not night.busy:
            await pump(night)
        return
    # Give up every missing seq below the lowest waiting one.
    night.next_seq = min(night.pending)
    night.timer_seq = None
    await pump(night)
