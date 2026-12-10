"""Hand-written fallback parser for spoken rules (used when the LLM is unavailable).

It follows the desk's published conventions (Rule Language Section 1.7). It is deliberately strict:
if any phrase is not understood it returns None instead of guessing, and the caller treats that as
a compile failure.
"""
import re

REASON_PHRASES = [
    ("account takeover", "ACCOUNT_TAKEOVER"), ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"), ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"), ("no fraud reason", "NONE"),
]
SEGMENT_WORDS = {"student": "STUDENT", "salaried": "SALARIED", "business": "BUSINESS", "elderly": "ELDERLY",
                 "expat": "EXPAT_FAMILY", "general": "GENERAL"}
TYPE_WORDS = [("mfs cash-out", "MFS_CASHOUT"), ("cash-out", "MFS_CASHOUT"), ("card payment", "CARD_TXN"),
              ("bill payment", "BILL_PAY"), ("transfer", "TRANSFER")]
NUM = r"-?\d+"


class Unsure(Exception):
    pass


# ---------------------------------------------------------------------------
# Outcome
# ---------------------------------------------------------------------------
def parse_outcome(low):
    decisions = set(re.findall(r"\b(approve|hold|decline)\s+it\b", low))
    if len(decisions) != 1:
        raise Unsure("decision")
    decision = decisions.pop().upper()
    reasons = {code for phrase, code in REASON_PHRASES if phrase in low}
    if len(reasons) != 1:
        raise Unsure("reason")
    freeze = "freeze the account" in low
    if re.search(r"(don'?t|do not) check any further rules", low):
        stop = True
    elif "keep checking the rest" in low:
        stop = False
    else:
        raise Unsure("stop")
    return {"decision": decision, "reason": reasons.pop(), "freeze": freeze}, stop


OUTCOME_PATTERNS = [
    r"once that matches,?",
    r"(?:,?\s*and)?\s*(?:don'?t|do not) check any further rules",
    r"(?:,?\s*and)?\s*keep checking the rest",
    r"(?:,?\s*and)?\s*freeze the account",
    r"(?:then\s+)?\b(?:approve|hold|decline) it(?: for the analysts)?",
    r"\bas (?:an? )?(?:account takeover|mule activity|social engineering scam|card testing|dormant reactivation)",
    r"\bwith no fraud reason",
]


def condition_text(low):
    s = low
    for p in OUTCOME_PATTERNS:
        s = re.sub(p, " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ,.;")
    s = re.sub(r"^(?:if|when)\s+", "", s)
    s = re.sub(r"\s+(?:,\s*)*(?:when|if)\s+", " WHEN ", s)
    if " WHEN " in s:  # outcome first: "<outcome> when <condition>"
        s = s.split(" WHEN ", 1)[1]
    s = re.sub(r"^(?:then|,|\s)+", "", s)
    return s.strip(" ,.;")


# ---------------------------------------------------------------------------
# Structure: all / any / not
# ---------------------------------------------------------------------------
def split_top(s, seps):
    """Split on separators that are not inside parentheses or brackets."""
    out, depth, cur, i = [], 0, "", 0
    while i < len(s):
        ch = s[i]
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if depth == 0:
            hit = next((sep for sep in seps if s.startswith(sep, i)), None)
            if hit:
                out.append(cur)
                cur = ""
                i += len(hit)
                continue
        cur += ch
        i += 1
    out.append(cur)
    return [x.strip(" ,.;:") for x in out if x.strip(" ,.;:")]


def parse_group(s, ctx):
    s = s.strip(" ,.;:")
    s = re.sub(r"^(?:and|also)\s+", "", s)
    if not s:
        raise Unsure("empty")
    if re.match(r"all of an empty list of conditions", s):
        return {"all": []}
    if re.match(r"any (?:one )?of an empty list of conditions", s):
        return {"any": []}
    m = re.match(r"it(?:'s| is) not the case that (.*)$", s)
    if m:
        return {"not": parse_group(m.group(1), ctx)}
    m = re.match(r"(?:all of these|(?:two|three|four|five|six) things(?: come together)?|the following)"
                 r"(?:\s+(?:are|is) true|\s+hold|\s+apply)?\s*:\s*(.*)$", s)
    if m:
        return {"all": [parse_group(p, ctx) for p in split_items(m.group(1))]}
    m = re.match(r"any (?:one )?of these(?:\s+(?:is|are) true|\s+holds?|\s+applies)?\s*:\s*(.*)$", s)
    if m:
        return {"any": [parse_group(p, ctx) for p in split_items(m.group(1))]}
    m = re.match(r"either (.*)$", s)
    if m and " or " in m.group(1):
        parts = split_top(m.group(1), [", or ", " or "])
        if len(parts) >= 2:
            return {"any": [parse_group(p, ctx) for p in parts]}
    m = re.match(r"both (.*)$", s)
    if m:
        parts = split_top(m.group(1), [", and ", " and "])
        if len(parts) >= 2:
            return {"all": [parse_group(p, ctx) for p in parts]}

    # "A, B and on top of (both of) those either C or D"
    s2 = re.sub(r",?\s*and on top of (?:both of |all of |either of )?(?:those|these|that)\s*,?\s*", " and ", s)
    parts = split_top(s2, [", and ", " and ", ", "])
    if len(parts) > 1:
        return {"all": [parse_group(p, ctx) for p in parts]}
    return parse_atom(s, ctx)


def split_items(s):
    return split_top(s, [", and ", ", or ", "; ", ", ", " and "])


# ---------------------------------------------------------------------------
# Atoms
# ---------------------------------------------------------------------------
def parse_value(v, ctx):
    v = v.strip(" ,.;")
    m = re.fullmatch(r"(?:the number )?(" + NUM + r")(?: taka| minutes?| days?| percent)?", v)
    if m:
        return int(m.group(1))
    m = re.fullmatch(r"(?:the string )?q(\d+)", v)
    if m:
        return ctx["quotes"][int(m.group(1))]
    if v in ("true", "false"):
        return v == "true"
    if v == "null":
        return None
    raise Unsure(f"value {v!r}")


def parse_list(v, ctx):
    items = split_top(v, [", and ", ", or ", ", ", " and ", " or "])
    return [parse_value(x, ctx) for x in items]


def extract_op(a, ctx):
    """Find the comparison in an atom. Returns (op, value, rest_of_text)."""
    U = r"(?: taka| minutes?| days?| times?| percent)?(?: ago)?"
    pats = [
        (r"IS_MISSING", "is_missing", None),
        (r"(?:is )?one of an empty list of values", "in", "EMPTY"),
        (r"(?:is )?none of an empty list of values", "not_in", "EMPTY"),
        (r"CONTAINS_ANY\s*\[(.*?)\]", "contains_any", "LIST"),
        (r"is none of(?: these)?:?\s*\[(.*?)\]", "not_in", "LIST"),
        (r"is one of(?: these)?:?\s*\[(.*?)\]", "in", "LIST"),
        (r"(?:is not equal to|is something other than)\s+(" + VAL + r")", "neq", "VAL"),
        (r"(" + NUM + r")" + U + r" ORMORE", "gte", "NUM"),
        (r"at least (" + NUM + r")", "gte", "NUM"),
        (r"(" + NUM + r")" + U + r" ORLESS", "lte", "NUM"),
        (r"no more than (" + NUM + r")", "lte", "NUM"),
        (r"more than (" + NUM + r")", "gt", "NUM"),
        (r"less than (" + NUM + r")", "lt", "NUM"),
        (r"(?:is equal to|equals|is|was|were)\s+(" + VAL + r")(?![\w-])", "eq", "VAL"),
        (r"\b(?:by|via|through|to)\s+(q\d+)", "eq", "VAL"),
    ]
    for pat, op, kind in pats:
        m = re.search(pat, a)
        if not m:
            continue
        rest = (a[:m.start()] + " " + a[m.end():]).strip()
        if kind is None:
            return op, None, rest
        if kind == "EMPTY":
            return op, [], rest
        if kind == "LIST":
            return op, parse_list(m.group(1), ctx), rest
        if kind == "NUM":
            return op, int(m.group(1)), rest
        return op, parse_value(m.group(1), ctx), rest
    raise Unsure(f"no comparison in {a!r}")


def window(a):
    m = re.search(r"(\d+) (?:minutes?|mins?) (?:before|preceding|prior to|leading up to|ahead of|up to)", a)
    return int(m.group(1)) if m else None


def includes_current(a):
    return "INCLUDING_CURRENT" in a


def identify_fact(a):
    """Map the remaining words of an atom to one keyword (or undefined.*)."""
    w = window(a)
    since = bool(re.search(r"minutes? ago|minutes? since|since the", a))
    same_device = bool(re.search(r"\b(?:same|this|that) device\b", a))
    if re.search(r"risk score|score", a):
        return "undefined.score"
    if "sim" in a and ("swap" in a or "replaced" in a):
        return "f.mins_since_sim_swap"
    if "password" in a and "reset" in a:
        if re.search(r"reset.*\b(by|method|via|through|using)\b", a) and not since:
            return "f.last_reset_method"
        return "f.mins_since_reset"
    if re.search(r"fail(ed)? (to log in|login|log-in)|failed log|login fail", a):
        if since and w is None:
            return "f.mins_since_fail"
        if same_device:
            return "f.dev_fail_30m" if w == 30 else "undefined.dev_fail"
        if "device" in a:
            raise Unsure("failed logins and a device, but not clearly 'the same device'")
        if w == 25:
            return "f.failed_25m"
        if w in (20, 30, 45, 60):
            return f"f.failed_logins_{w}m"
        return "undefined.failed_logins"
    if re.search(r"(logged in successfully|successful(ly)? log)", a) and since:
        return "f.mins_since_login"
    if "different devices" in a:
        return "f.devices_60m" if w == 60 else "undefined.devices"
    if "different customers" in a or "different people" in a:
        return "f.dev_people_60m" if w == 60 else "undefined.dev_people"
    if "different" in a and "agent" in a:
        return "f.agents_90m" if w == 90 else "undefined.agents"
    if "different" in a and ("account" in a or "sender" in a) and ("payee" in a or "this account" not in a):
        inc = includes_current(a)
        table = {(15, True): "f.senders_15m", (30, True): "f.cp_senders_30m",
                 (60, True): "f.senders_to_cp_60m", (60, False): "f.payers_60m"}
        return table.get((w, inc), "undefined.senders")
    if "device" in a and ("change" in a or "moved" in a or "switched" in a):
        if since:
            return "f.mins_since_device_change"
        return "f.new_device"
    big = bool(re.search(r"largest|biggest|highest|maximum|max", a))
    total = bool(re.search(r"\bsum\b|\btotal\b|added up|adds? up|combined", a))
    out = "outgoing payment" in a or "OUTPAY" in a
    if big:
        if "card" in a:
            return {30: "f.card_max_30m", 120: "f.card_max_120m"}.get(w, "undefined.card_max")
        if "cash-out" in a:
            return "f.cash_max_45m" if w == 45 else "undefined.cash_max"
        if "transfer" in a:
            return "f.tr_max_60m" if w == 60 else "undefined.tr_max"
    if total:
        if "never paid" in a or "new payee" in a:
            return "f.out_new_sum_90m" if w == 90 else "undefined.out_new_sum"
        if "login" in a:
            return "f.cust_amt_60m" if w == 60 else "undefined.cust_amt"
        if out:
            if includes_current(a):
                return "f.out_sum_30m_inc" if w == 30 else "undefined.out_sum_inc"
            return f"f.out_sum_{w}m" if w in (15, 30, 60, 90) else "undefined.out_sum"
    if out:
        if since and w is None:
            return "f.mins_since_out"
        if w == 60:
            return "f.out_cnt_60m"
        return f"f.out_count_{w}m" if w in (10, 15, 20, 25, 30) else "undefined.out_count"
    if "card payment" in a:
        if "SMALL" in a:
            return "f.small_card_10m" if w == 10 else "undefined.small_card"
        return {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}.get(
            w, "undefined.card_count")
    if "cash-out" in a and w is not None:
        if "customer" in a and "account" not in a:
            return "f.cash_count_60m" if w == 60 else "undefined.cash_count"
        return "f.cashouts_10m" if w == 10 else "undefined.cashouts"
    if ("bill payment" in a or re.search(r"\bpaid (?:ORMORE|\d+|at least)?.*\bbills\b", a)) and w is not None:
        return "f.bills_20m" if w == 20 else "undefined.bills"
    if "BIGDEV" in a:
        return "f.dev_big_60m" if w == 60 else "undefined.dev_big"
    if "memo" in a and re.search(r"last|latest|previous|most recent|earlier", a):
        return "f.last_out_memo" if re.search(r"cash-?outs?|cashouts", a) else "f.last_memo"
    # built-in facts
    if "payee" in a and re.search(r"\bis new\b|\bnew payee|never paid", a):
        return "counterparty.is_new"
    if "beneficiary" in a:
        return "counterparty.mins_since_beneficiary_add"
    if "confirmed" in a and "fraud" in a:
        return "counterparty.confirmed_fraud"
    if "first paid" in a and "days" in a:
        return "counterparty.first_seen_days"
    if ("percent" in a or "percentage" in a):
        if "average monthly" in a or "monthly average" in a:
            return "txn.amount_pct_of_monthly_avg"
        raise Unsure("percent of something other than the monthly average")
    if "balance" in a or "could still spend" in a:
        return "account.balance"
    if "hour" in a:
        return "txn.hour"
    if re.search(r"usual (city|district|place)|home (city|district|area)", a) and re.search(r"place|where|geo|made", a):
        return "txn.geo_is_home"
    # event fields
    if "memo" in a:
        return "event.memo"
    if "last active" in a or re.search(r"\binactive for\b", a):
        return "event.customer.last_active_days"
    if "account" in a and ("opened" in a or "age" in a and "account age" in a):
        return "event.customer.account_age_days"
    if "average monthly" in a:
        return "event.customer.avg_monthly_out"
    if "merchant" in a and "country" in a:
        return "event.merchant.country"
    if "merchant" in a and ("category" in a or "sells" in a):
        return "event.merchant.category"
    if "biller" in a or "kind of bill" in a or "bill is for" in a:
        return "event.biller_category"
    if "agent" in a:
        return "event.agent_id"
    if "rail" in a:
        return "event.rail"
    if "segment" in a:
        return "event.customer.segment"
    if "age band" in a:
        return "event.customer.age_band"
    if "payee" in a and "bank" in a:
        return "event.counterparty.bank"
    if "payee" in a and "name" in a:
        return "event.counterparty.name"
    if re.search(r"\bamount\b", a):
        return "event.amount"
    raise Unsure(f"unknown fact in {a!r}")


# An explicit comparison ("equals the number 1", "is false") means the whole-phrase shortcuts below
# (which assume "is true") must not be used.
EXPLICIT = r"\b(?:the number|the string|equals|equal to|true|false|null)\b|IS_MISSING"


def parse_atom(a, ctx):
    a = a.strip(" ,.;:")
    bare = re.sub(r"(?:of these)?:?\s*\[.*?\]", " ", a)  # value lists are fine
    if re.search(r"[:;]|\bof these\b", bare):
        raise Unsure(f"unparsed group structure in {a!r}")
    if re.search(EXPLICIT, a):
        return _generic_atom(a, ctx)
    # Special whole-phrase facts
    if re.search(r"(a |to a )?payee (they|this customer|the customer) (has |have )?never paid before|new payee", a) \
            and window(a) is None and not re.search(r"\bsum\b|\btotal\b|added up|combined|amount", a):
        neg = "not the case" in a
        return {"fact": "counterparty.is_new", "op": "eq", "value": not neg}
    m = re.search(r"\bsent by (npsb|beftn|rtgs|internal)\b|\bover (npsb|beftn|rtgs)\b", a)
    if m:
        return {"fact": "event.rail", "op": "eq", "value": (m.group(1) or m.group(2)).upper()}
    for word, seg in SEGMENT_WORDS.items():
        if re.fullmatch(rf"(?:the )?customer is (?:an? )?{word}(?: customer)?", a):
            return {"fact": "event.customer.segment", "op": "eq", "value": seg}
    m = re.fullmatch(r"(?:the customer is |the customer's |it's |it is )?aged (\d+) (?:or more|ORMORE)", a)
    if m and m.group(1) == "60":
        return {"fact": "event.customer.age_band", "op": "eq", "value": "60+"}
    m = re.fullmatch(r"(?:it'?s|it is|this is) an? (.+)", a)
    if m:
        for word, t in TYPE_WORDS:
            if m.group(1).startswith(word):
                return {"fact": "event.type", "op": "eq", "value": t}
    if re.search(r"(analysts? (have |has )?confirmed|confirmed by the analysts).*(fraud|fraudster)", a) and "not" not in a:
        return {"fact": "counterparty.confirmed_fraud", "op": "eq", "value": True}
    if re.search(r"(made|used|paid) online|online (card )?payment", a):
        return {"fact": "event.entry_mode", "op": "eq", "value": "ONLINE"}
    if re.search(r"point[ -]of[ -]sale|in person at a", a):
        return {"fact": "event.entry_mode", "op": "eq", "value": "POS"}
    if re.search(r"(place|city|district|where).*something other than the customer's usual", a):
        return {"fact": "txn.geo_is_home", "op": "eq", "value": False}

    return _generic_atom(a, ctx)


def _generic_atom(a, ctx):
    op, value, rest = extract_op(a, ctx)
    fact = identify_fact(rest + " " + a)
    if fact in ("f.card_max_120m", "f.out_sum_30m_inc") and not includes_current(a):
        # these keywords count the current payment; a clause that doesn't say so has no keyword -> let the AI decide
        raise Unsure("keyword includes this payment, the clause does not say so")
    if re.search(r"\b(?:same|this|that) device\b", a) and "dev" not in fact and not fact.startswith("undefined."):
        raise Unsure("a device-level count, but this keyword counts the whole account")
    if fact == "txn.geo_is_home" and op not in ("is_missing",) and not isinstance(value, bool):
        raise Unsure("usual city compared with a value, not a yes/no")
    if fact.startswith("undefined.") and window(a) is None and re.search(r"\b\d+ ?(?:minutes?|mins?)\b", a):
        raise Unsure("a window we could not read")  # let the LLM decide instead of guessing 'undefined'
    if fact in ("counterparty.mins_since_beneficiary_add", "f.mins_since_sim_swap", "f.mins_since_reset",
                "f.mins_since_device_change", "f.mins_since_fail", "f.mins_since_login", "f.mins_since_out") \
            and op not in ("gt", "gte", "lt", "lte", "is_missing", "eq", "neq", "in", "not_in"):
        raise Unsure("op")
    return {"fact": fact, "op": op, "value": value}


VAL = r"(?:the number -?\d+|the string q\d+|q\d+|-?\d+|true|false|null)"
LIST_SEP = r"(?:,\s*and\s+|,\s*or\s+|,\s*|\s+and\s+|\s+or\s+)"


def protect(cond):
    """Rewrite fixed phrases so commas/'or'/'and' inside them are not mistaken for structure."""
    c = cond
    c = re.sub(r",?\s*which is (?:never|always) true", "", c)
    cur = r"(?:this one|this event|this \w+|the current (?:one|event|\w+))"
    c = re.sub(r",?\s*\b(?:not counting|excluding|without counting|not including|leaving out) " + cur + ",?",
               " EXCLUDING_CURRENT ", c)
    c = re.sub(r",?\s*\b(?:including|counting|plus) " + cur + ",?", " INCLUDING_CURRENT ", c)
    c = re.sub(r",?\s*\bthis (?:one|event|transfer|payment|card payment|cash-out|bill payment) (?:included|counts too|too),?",
               " INCLUDING_CURRENT ", c)
    c = c.replace("is missing or null", "IS_MISSING")
    c = re.sub(r"contains any of these,?\s*ignoring case:?", "CONTAINS_ANY", c)
    c = re.sub(r"\bor more\b", "ORMORE", c)
    c = re.sub(r"\bor less\b", "ORLESS", c)

    def bracket(m):
        return f"{m.group(1)} [{m.group(2)}]"
    c = re.sub(r"(CONTAINS_ANY|is one of(?: these)?:?|is none of(?: these)?:?)\s*(" + VAL + r"(?:" + LIST_SEP + VAL + r")*)",
               bracket, c)
    return re.sub(r"\s+", " ", c).strip()


# ---------------------------------------------------------------------------
def parse_rule(text):
    """English rule -> {"when", "then", "stop"} or None if not fully understood."""
    try:
        quotes = []

        def keep_quote(m):
            quotes.append(m.group(1) if m.group(1) is not None else m.group(2))
            return f"q{len(quotes) - 1}"

        # Take quoted values out first, exactly as written (a curly apostrophe inside a name must stay).
        t = re.sub(r'"([^"]*)"|“([^”]*)”', lambda m: keep_quote(m), text)
        t = t.replace("’", "'")
        low = t.lower()
        then, stop = parse_outcome(low)
        cond = condition_text(low)
        # Protect phrases whose inner words look like separators or comparisons.
        cond = re.sub(r"\(\s*(?:an? )?transfers?,? (?:an? )?mfs cash-outs?,? (?:an? )?card payments? or (?:an? )?bill payments?\s*\)",
                      " OUTPAY ", cond)
        cond = re.sub(r"transfers?, mfs cash-outs?, card payments? or bill payments?", " OUTPAY ", cond)
        cond = re.sub(r"(?:of|for|worth) (?:at most |no more than )?100 taka(?: or less)?|of 100 or less", " SMALL ", cond)
        cond = re.sub(r"(?:of|for|worth) (?:at least )?10000 taka(?: or more)?|of 10000 or more", " BIGDEV ", cond)
        cond = re.sub(r"transfers? or (?:mfs )?cash-outs?", "transfers-cashouts", cond)
        cond = re.sub(r"logins? or transfers?|transfers? or logins?", "logins-transfers login", cond)
        cond = protect(cond)
        when = parse_group(cond, {"quotes": quotes})
        return {"when": when, "then": then, "stop": stop}
    except (Unsure, ValueError, IndexError):
        return None
