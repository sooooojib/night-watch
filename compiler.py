"""Compiling a spoken ruleset into executable rules with an LLM (OpenAI-compatible chat API).

Configuration (environment variables):
  GEMINI_API_KEY (or LLM_API_KEY)  primary provider key
  LLM_BASE_URL  OpenAI-compatible base URL of the primary (default: Google Gemini's OpenAI endpoint)
  LLM_MODELS    comma-separated primary models, tried in order (each has its own rate-limit quota)
  GROQ_API_KEY  optional backup provider (Groq, OpenAI-compatible); GROQ_MODELS to choose its models
  COMPILE_MODE  parser_first (default) or llm_first
"""
import asyncio
import json
import os
import re
import time

import httpx

from keywords import DECISIONS, OPERATORS, REASONS
from prompt import SYSTEM_PROMPT
from rule_parser import parse_rule

BASE_URL = os.environ.get("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
API_KEY = os.environ.get("LLM_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
MODELS = [m.strip() for m in os.environ.get(
    "LLM_MODELS",
    "gemini-3.6-flash,gemini-3.5-flash,gemini-3-flash-preview,gemini-3.8-flash,gemini-3.7-flash,"
    "gemini-flash-latest,gemini-3.5-flash-lite,gemini-flash-lite-latest,gemini-3.1-flash-lite").split(",") if m.strip()]
GROQ_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_URL = "https://api.groq.com/openai/v1"
GROQ_MODELS = [m.strip() for m in os.environ.get(
    "GROQ_MODELS", "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b").split(",") if m.strip()]

# Every (base_url, key, model) we may ask, best first: all primary (Gemini) models, then the backup
# provider (Groq: slower, lower free quota, less accurate in our tests -> last resort before the parser).
_primary = [(BASE_URL, API_KEY, m) for m in MODELS] if API_KEY else []
_backup = [(GROQ_URL, GROQ_KEY, m) for m in GROQ_MODELS] if GROQ_KEY else []
TARGETS = _primary + _backup

# parser_first (default): hand-written parser first, LLM only for rules it is unsure about (saves quota).
# llm_first: LLM first, parser only as fallback.
COMPILE_MODE = os.environ.get("COMPILE_MODE", "parser_first")

COMPILE_BUDGET_S = float(os.environ.get("COMPILE_BUDGET_S", "6.5"))  # must stay under the 8 s limit

_cache = {}      # rule text -> compiled {"when", "then", "stop"}
_inflight = {}   # frozenset of texts -> Future (dedupes concurrent compiles of the same texts)
_client = None


class CompileError(Exception):
    pass


def _http():
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(10.0))
    return _client


# ---------------------------------------------------------------------------
# Checking the LLM's output
# ---------------------------------------------------------------------------
def _valid_fact(name):
    return isinstance(name, str) and (
        name.startswith("event.") or name.startswith("f.") or name.startswith("undefined.")
        or name.startswith("account.") or name.startswith("txn.") or name.startswith("counterparty."))


# Facts with a closed set of values: an LLM answer using any other value is rejected (and retried).
ENUM_FACTS = {
    "event.type": {"LOGIN", "DEVICE_CHANGE", "SIM_SWAP", "PASSWORD_RESET", "BENEFICIARY_ADD", "TRANSFER",
                   "MFS_CASHOUT", "CARD_TXN", "BILL_PAY", "SALARY_CREDIT", "REMITTANCE_IN", "ANALYST_VERDICT",
                   "RULES_UPDATE", "SESSION_START", "SESSION_END"},
    "event.rail": {"NPSB", "BEFTN", "RTGS", "INTERNAL"},
    "event.customer.segment": {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"},
    "event.customer.age_band": {"18-25", "26-35", "36-45", "46-59", "60+"},
    "event.entry_mode": {"ONLINE", "POS"},
    "event.verdict": {"FRAUD", "LEGIT"},
}


def _enum_ok(fact, op, v):
    allowed = ENUM_FACTS.get(fact)
    if allowed is None or op not in ("eq", "neq", "in", "not_in"):
        return True
    values = v if isinstance(v, list) else [v]
    # Only plain strings are checked; a typed value the text asked for ("the number 1") is kept as is.
    return all(x in allowed for x in values if isinstance(x, str))


def _check_condition(c, depth=0):
    if not isinstance(c, dict) or depth > 8:
        return False
    if "all" in c or "any" in c:
        kids = c.get("all", c.get("any"))
        return isinstance(kids, list) and all(_check_condition(k, depth + 1) for k in kids)
    if "not" in c:
        return _check_condition(c["not"], depth + 1)
    if not _valid_fact(c.get("fact")) or c.get("op") not in OPERATORS:
        return False
    op, v = c["op"], c.get("value")
    if op in ("in", "not_in", "contains_any") and not isinstance(v, list):
        return False
    return _enum_ok(c["fact"], op, v)


def _check_rule(r):
    then = r.get("then")
    return (isinstance(r, dict) and _check_condition(r.get("when"))
            and isinstance(then, dict) and then.get("decision") in DECISIONS
            and then.get("reason") in REASONS and isinstance(r.get("stop"), bool)
            and isinstance(then.get("freeze", False), bool))


def _parse_json(text):
    text = text.strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON")
    return json.loads(m.group(0))


# ---------------------------------------------------------------------------
# Calling the LLM
# ---------------------------------------------------------------------------
async def _ask_llm(rules, target, timeout):
    """rules: list of {"id", "text"}. Returns {id: compiled} or raises."""
    user = "Compile these rules. Return {\"rules\": [...]} with one entry per id.\n" + json.dumps(
        [{"id": r["id"], "text": r["text"]} for r in rules], ensure_ascii=False)
    base_url, key, model = target
    body = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
    }
    effort = os.environ.get("LLM_REASONING", "low")
    if effort and model.startswith("gemini") and "lite" not in model and "googleapis" in base_url:
        body["reasoning_effort"] = effort
    resp = await _http().post(f"{base_url}/chat/completions", json=body, timeout=timeout,
                              headers={"Authorization": f"Bearer {key}"})
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    out = _parse_json(content)
    compiled = {}
    for r in out.get("rules", []):
        if isinstance(r, dict) and _check_rule(r):
            compiled[r.get("id")] = {
                "when": r["when"],
                "then": {"decision": r["then"]["decision"], "reason": r["then"]["reason"],
                         "freeze": bool(r["then"].get("freeze", False))},
                "stop": r["stop"],
            }
    missing = [r["id"] for r in rules if r["id"] not in compiled]
    if missing:
        raise ValueError(f"LLM output missing/invalid for {missing}")
    return compiled


CHUNK = int(os.environ.get("COMPILE_CHUNK", "4"))  # rules per LLM request; chunks run in parallel


async def _compile_texts(rules):
    """Compile uncached rules: split into small chunks compiled in parallel (faster than one big request)."""
    deadline = time.monotonic() + COMPILE_BUDGET_S
    chunks = [rules[i:i + CHUNK] for i in range(0, len(rules), CHUNK)]
    await asyncio.gather(*(_compile_chunk(c, deadline, k) for k, c in enumerate(chunks)))


PER_CALL_S = float(os.environ.get("COMPILE_PER_CALL_S", "4.5"))  # one slow model must not eat the budget


def _try_parser(rules):
    """Fallback: the hand-written parser. Succeeds only if it understands every rule of the chunk."""
    parsed = {r["id"]: parse_rule(r["text"]) for r in rules}
    if all(parsed.values()):
        for r in rules:
            _cache[r["text"]] = parsed[r["id"]]
        print(f"[compile] parser fallback compiled {len(rules)} rule(s)", flush=True)
        return True
    return False


async def _compile_chunk(rules, deadline, offset):
    """Try models in order (best first). After one full round of failures use the parser;
    if the parser is unsure too, keep trying models until the budget runs out."""
    last_err = None
    attempt = 0
    parser_tried = not TARGETS
    if parser_tried and _try_parser(rules):
        return
    while time.monotonic() < deadline - 0.3:
        target = TARGETS[attempt % len(TARGETS)]
        model = target[2]
        attempt += 1
        try:
            remaining = deadline - time.monotonic()
            compiled = await _ask_llm(rules, target, timeout=max(0.5, min(PER_CALL_S, remaining)))
            for r in rules:
                _cache[r["text"]] = compiled[r["id"]]
            return
        except Exception as e:  # rate limit, busy, timeout, bad output -> next model
            last_err = e
            print(f"[compile] {model} failed: {type(e).__name__}: {str(e)[:120]}", flush=True)
        if attempt >= len(TARGETS) and not parser_tried:
            parser_tried = True
            if _try_parser(rules):
                return
        if attempt % len(TARGETS) == 0:
            await asyncio.sleep(0.2)  # every model refused: brief pause before another round
    if not parser_tried and _try_parser(rules):
        return
    raise CompileError(str(last_err))


async def compile_ruleset(ruleset):
    """Spoken ruleset -> {"default", "rules": [enabled compiled rules sorted], "facts": [names read]}."""
    enabled = [r for r in ruleset.get("rules", []) if r.get("enabled")]
    todo = [r for r in enabled if r["text"] not in _cache]
    if todo and COMPILE_MODE == "parser_first":
        # The free LLM quota is small: let the parser take every rule it is sure about,
        # and send only the rest to the LLM.
        for r in todo:
            parsed = parse_rule(r["text"])
            if parsed:
                _cache[r["text"]] = parsed
        todo = [r for r in todo if r["text"] not in _cache]
    if todo:
        key = frozenset(r["text"] for r in todo)
        fut = _inflight.get(key)
        if fut is None:
            fut = asyncio.ensure_future(_compile_texts(todo))
            _inflight[key] = fut
            fut.add_done_callback(lambda _f: _inflight.pop(key, None))
        await asyncio.shield(fut)

    compiled = []
    for r in sorted(enabled, key=lambda r: (r["priority"], r["id"])):
        c = _cache[r["text"]]
        compiled.append({"id": r["id"], "when": c["when"], "then": c["then"], "stop": c["stop"]})
    return {"default": ruleset["default"], "rules": compiled}
