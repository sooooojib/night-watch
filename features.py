"""Computing built-in facts and features (Rule Language Sections 1.5-1.6)."""
from datetime import date

from keywords import FEATURES, OUT_TYPES

KEY_PATHS = {
    "account": "account_id",
    "customer": "customer.id",
    "card": "card_id",
    "device": "device_id",
    "payee": "counterparty.account_id",
}


def get_path(event, path):
    """Read a dotted path from an event. Missing or null -> None."""
    cur = event
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _same(a, b):
    """Key equality: values of different JSON types never match (True != 1)."""
    return type(a) is type(b) and a == b


def compute_feature(name, event, t, history):
    """history: list of (ts_epoch, event) in seq order, all earlier than the current event."""
    spec = FEATURES[name]
    key_path = KEY_PATHS[spec["key"]]
    key = get_path(event, key_path)
    if key is None:
        return None

    def qualifies(e, te):
        if e.get("type") not in spec["types"]:
            return False
        k = get_path(e, key_path)
        if k is None or not _same(k, key):
            return False
        if spec["win"] is not None and not (t - spec["win"] * 60 <= te <= t):
            return False
        if spec["filter"] and not spec["filter"](e):
            return False
        return True

    kind = spec["kind"]

    if kind in ("last", "since"):
        for te, e in reversed(history):
            if qualifies(e, te):
                if kind == "since":
                    return (t - te) // 60
                return get_path(e, spec["field"])
        return None

    items = [(te, e) for te, e in history if qualifies(e, te)]
    if spec["inc"] and qualifies(event, t):
        items.append((t, event))

    if kind == "count":
        return len(items)
    if kind == "sum":
        total = 0
        for _, e in items:
            v = get_path(e, spec["field"])
            if isinstance(v, int) and not isinstance(v, bool):
                total += v
        return total
    if kind == "max":
        vals = [get_path(e, spec["field"]) for _, e in items]
        vals = [v for v in vals if isinstance(v, int) and not isinstance(v, bool)]
        return max(vals) if vals else None
    if kind == "distinct":
        seen = set()
        for _, e in items:
            v = get_path(e, spec["field"])
            if v is not None:
                seen.add((type(v).__name__, v))
        return len(seen)
    return None


def compute_builtin(name, event, t, night):
    """Built-in facts. Only money-out events reach the rule engine."""
    etype = event["type"]
    if etype not in OUT_TYPES:
        return None
    if name == "account.balance":
        return night.balances.get(event["account_id"])
    if name == "txn.hour":
        return int(event["ts"][11:13])
    if name == "txn.geo_is_home":
        geo = event.get("geo")
        if geo is None:
            return None
        return geo == event["customer"]["home_geo"]
    if name == "txn.amount_pct_of_monthly_avg":
        avg = event["customer"]["avg_monthly_out"]
        return event["amount"] * 100 // max(1, avg)
    if etype != "TRANSFER":
        return None  # counterparty.* facts are for transfers only
    cp = event["counterparty"]
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return None
        return (date.fromisoformat(event["ts"][:10]) - date.fromisoformat(fs)).days
    if name == "counterparty.confirmed_fraud":
        return cp["account_id"] in night.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        cust = event["customer"]["id"]
        for te, e in reversed(night.history):
            if (e.get("type") == "BENEFICIARY_ADD"
                    and get_path(e, "customer.id") == cust
                    and get_path(e, "beneficiary.account_id") == cp["account_id"]):
                return (t - te) // 60
        return None
    return None
