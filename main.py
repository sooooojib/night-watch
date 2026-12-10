"""Night Watch HTTP service: GET /health and POST /decide.

Each night (session_id) processes its events strictly in seq order. Events that arrive early wait in a
buffer; a missing seq is given up after config.gap_timeout_ms. Everything runs on one asyncio event loop,
so a night's state is only ever touched by one event at a time.
"""
import asyncio
import json
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from compiler import COMPILE_BUDGET_S
from keywords import MONEY_TYPES, OUT_TYPES
from night import Night
from validation import SCHEMA, Invalid, validate_event

app = FastAPI(title="Night Watch")
nights = {}  # session_id -> Night
_tasks = set()  # strong references: asyncio only keeps weak ones, and a collected task would hang a request


def spawn(coro):
    task = asyncio.ensure_future(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


@app.get("/health")
def health():
    return {"status": "ok"}


def error(code, status=400):
    return JSONResponse({"error": code}, status_code=status)


def payload_key(ev):
    """What makes two deliveries 'the same event': the documented fields of its type. received_at is
    network noise and undocumented fields must be ignored (Problem Statement 7.2), so neither counts."""
    out = {k: ev.get(k) for k in ("session_id", "seq", "type", "ts")}
    for name, check in SCHEMA[ev["type"]].items():
        v = ev.get(name)
        if isinstance(check, dict) and isinstance(v, dict):
            keep = set(check) | ({"first_seen"} if name == "counterparty" else set())
            v = {k: v.get(k) for k in sorted(keep)}
        out[name] = v
    if ev["type"] in ("TRANSFER", "MFS_CASHOUT"):
        out["memo"] = ev.get("memo")
    if ev["type"] == "SESSION_START":
        out["config"] = _doc_config(ev["config"])
    if ev["type"] == "RULES_UPDATE":
        out["rules"] = _doc_ruleset(ev["rules"])
    return json.dumps(out, sort_keys=True, ensure_ascii=False)


def documented(ev):
    """The event with only the top-level fields the spec lists for its type. Undocumented fields "may appear on
    any event. Ignore them." (Problem Statement 7.2) - so they must not feed features or facts either."""
    keep = {"session_id", "seq", "type", "ts", "received_at"} | set(SCHEMA[ev["type"]])
    if ev["type"] in ("TRANSFER", "MFS_CASHOUT"):
        keep.add("memo")
    return {k: v for k, v in ev.items() if k in keep}


def _pick(obj, keys):
    return {k: obj.get(k) for k in keys} if isinstance(obj, dict) else obj


def _doc_ruleset(rs):
    if not isinstance(rs, dict):
        return rs
    rules = rs.get("rules")
    if isinstance(rules, list):
        rules = [_pick(r, ("id", "priority", "enabled", "text")) for r in rules]
    return {"version": rs.get("version"), "default": _pick(rs.get("default"), ("decision", "reason")),
            "rules": rules}


def _doc_config(cfg):
    out = _pick(cfg, ("night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms"))
    accounts = cfg.get("accounts")
    if isinstance(accounts, list):
        accounts = [_pick(a, ("account_id", "customer_id", "balance")) for a in accounts]
    out["accounts"] = accounts
    out["rules"] = _doc_ruleset(cfg.get("rules"))
    return out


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
    night.pending[seq] = (documented(ev), key, fut, time.monotonic())
    # The pump runs on its own, so this request is answered as soon as ITS event is done,
    # not after every later event the pump goes on to process.
    spawn(pump(night))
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
            ev, key, fut, arrived = night.pending[seq]
            await wait_for_rules(night, ev, arrived)
            try:
                budget = COMPILE_BUDGET_S - (time.monotonic() - arrived)  # time spent queued counts too
                status, body = await night.process(ev, budget)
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


REPLY_BY_S = 6.0  # answer well inside the grader's 8 s (leaves 2 s for the network)


async def wait_for_rules(night, ev, arrived):
    """If part of the live ruleset is still compiling in the background, a money-out event waits for it
    (only as long as its own 8 s allow), so it is decided by the complete ruleset when at all possible."""
    bg = night._bg
    if ev["type"] in OUT_TYPES and bg is not None and not bg.done():
        wait = REPLY_BY_S - (time.monotonic() - arrived)
        if wait > 0:
            try:
                await asyncio.wait_for(asyncio.shield(bg), timeout=wait)
            except Exception:  # timed out or failed: decide with the rules we have
                pass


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
    night.timer = loop.call_later(night.gap_ms / 1000, lambda: spawn(on_gap(night)))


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
