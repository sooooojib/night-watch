"""Evaluating compiled rules (Rule Language Sections 1.2-1.4)."""
import unicodedata

SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


def json_type(v):
    """JSON type name. Booleans are not numbers."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


def _norm(s):
    return unicodedata.normalize("NFC", s).lower()


def eval_leaf(value, op, target):
    """One comparison. Missing/null or a type mismatch makes the leaf false (except is_missing)."""
    if op == "is_missing":
        return value is None
    if value is None:
        return False
    if op in ("eq", "neq"):
        if json_type(value) != json_type(target):
            return False
        return value == target if op == "eq" else value != target
    if op in ("gt", "gte", "lt", "lte"):
        if json_type(value) != "number" or json_type(target) != "number":
            return False
        return {"gt": value > target, "gte": value >= target,
                "lt": value < target, "lte": value <= target}[op]
    if op in ("in", "not_in"):
        if not isinstance(target, list):
            return False
        found = any(json_type(el) == json_type(value) and el == value for el in target)
        return found if op == "in" else not found
    if op == "contains_any":
        if json_type(value) != "string" or not isinstance(target, list):
            return False
        hay = _norm(value)
        return any(isinstance(el, str) and _norm(el) in hay for el in target)
    return False


def eval_condition(cond, get_fact):
    """Evaluate a condition tree. get_fact(name) returns the value or None if missing."""
    if "all" in cond:
        return all(eval_condition(c, get_fact) for c in cond["all"])
    if "any" in cond:
        return any(eval_condition(c, get_fact) for c in cond["any"])
    if "not" in cond:
        return not eval_condition(cond["not"], get_fact)
    return eval_leaf(get_fact(cond.get("fact")), cond.get("op"), cond.get("value"))


def facts_read(cond, out):
    """Collect every fact name a condition reads."""
    if "all" in cond:
        for c in cond["all"]:
            facts_read(c, out)
    elif "any" in cond:
        for c in cond["any"]:
            facts_read(c, out)
    elif "not" in cond:
        facts_read(cond["not"], out)
    elif "fact" in cond:
        out.append(cond["fact"])
    return out


def run_rules(ruleset, get_fact):
    """Evaluate enabled rules in priority order (ties by id).

    Returns (decision, reason_codes, matched_ids, freeze).
    Combination of several matches (organisers' clarification, 10 Dec): the strictest decision wins
    (DECLINE > HOLD > APPROVE), and reason_codes holds the reasons of only the matched rules whose decision
    is that winning decision, in evaluation order, without repeats.
    """
    matched = []
    for rule in ruleset["rules"]:  # already enabled-only and sorted
        if eval_condition(rule["when"], get_fact):
            matched.append(rule)
            if rule["stop"]:
                break

    if not matched:
        d = ruleset["default"]
        return d["decision"], [d["reason"]], [], False

    decision = max((r["then"]["decision"] for r in matched), key=lambda x: SEVERITY[x])
    reasons = []
    for r in matched:
        if r["then"]["decision"] != decision:
            continue
        code = r["then"]["reason"]
        if code not in reasons:
            reasons.append(code)
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")
    freeze = decision == "DECLINE" and any(
        r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched)
    return decision, reasons, [r["id"] for r in matched], freeze
