"""Request validation (Problem Statement Sections 7 and 8.4)."""
import re
from datetime import date, datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}


class Invalid(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status


def parse_ts(s):
    """Timestamp -> epoch seconds, or None if malformed."""
    if not isinstance(s, str) or not TS_RE.match(s):
        return None
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return None


# Field checkers: each returns True if the (present, non-null) value is valid.
def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def STR(v): return isinstance(v, str)
def BOOL(v): return isinstance(v, bool)
def POS_INT(v): return is_int(v) and v > 0
def NONNEG_INT(v): return is_int(v) and v >= 0
def TS(v): return parse_ts(v) is not None
def enum(values): return lambda v: isinstance(v, str) and v in values


def DATE(v):
    if not isinstance(v, str) or not DATE_RE.match(v):
        return False
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


CUSTOMER = {
    "id": STR, "segment": enum(SEGMENTS), "age_band": enum(AGE_BANDS),
    "account_age_days": NONNEG_INT, "last_active_days": NONNEG_INT,
    "avg_monthly_out": NONNEG_INT, "home_geo": STR,
}
COUNTERPARTY = {"account_id": STR, "bank": STR, "name": STR}
BENEFICIARY = {"account_id": STR, "bank": STR, "name": STR}
MERCHANT = {"id": STR, "category": STR, "country": STR}

# Required fields per event type. A dict value means a nested object with its own fields.
SCHEMA = {
    "ANALYST_VERDICT": {"ref_seq": POS_INT, "verdict": enum(VERDICTS)},
    "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": BENEFICIARY},
    "BILL_PAY": {"customer": CUSTOMER, "account_id": STR, "amount": POS_INT, "biller_category": STR},
    "CARD_TXN": {"customer": CUSTOMER, "account_id": STR, "amount": POS_INT, "card_id": STR,
                 "merchant": MERCHANT, "entry_mode": enum(ENTRY_MODES)},
    "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": STR, "new_device_id": STR},
    "LOGIN": {"customer": CUSTOMER, "device_id": STR, "geo": STR, "success": BOOL},
    "MFS_CASHOUT": {"customer": CUSTOMER, "account_id": STR, "amount": POS_INT, "agent_id": STR, "geo": STR},
    "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": STR, "method": STR},
    "REMITTANCE_IN": {"customer": CUSTOMER, "account_id": STR, "amount": POS_INT, "source_country": STR},
    "RULES_UPDATE": {"rules": lambda v: isinstance(v, dict)},
    "SALARY_CREDIT": {"customer": CUSTOMER, "account_id": STR, "amount": POS_INT, "source": STR},
    "SESSION_END": {},
    "SESSION_START": {"config": lambda v: isinstance(v, dict)},
    "SIM_SWAP": {"customer": CUSTOMER},
    "TRANSFER": {"customer": CUSTOMER, "account_id": STR, "amount": POS_INT, "rail": enum(RAILS),
                 "device_id": STR, "geo": STR, "counterparty": COUNTERPARTY},
}


def _check_fields(obj, fields):
    """Two passes so a missing field is reported as MISSING_FIELD before any INVALID_FIELD."""
    for name in fields:
        if obj.get(name) is None:
            raise Invalid("MISSING_FIELD")
    for name, check in fields.items():
        v = obj[name]
        if isinstance(check, dict):
            if not isinstance(v, dict):
                raise Invalid("INVALID_FIELD")
            _check_fields(v, check)
        elif not check(v):
            raise Invalid("INVALID_FIELD")


def _check_config(cfg):
    req = {"night_start": TS, "night_end": TS, "hold_capacity_per_hour": NONNEG_INT,
           "gap_timeout_ms": NONNEG_INT, "accounts": lambda v: isinstance(v, list),
           "rules": lambda v: isinstance(v, dict)}
    _check_fields(cfg, req)
    for acc in cfg["accounts"]:
        if not isinstance(acc, dict):
            raise Invalid("INVALID_FIELD")
        _check_fields(acc, {"account_id": STR, "customer_id": STR, "balance": NONNEG_INT})


def validate_event(ev):
    """Shape checks that don't need the session. Raises Invalid."""
    if not isinstance(ev, dict):
        raise Invalid("MALFORMED_JSON")
    for name in ("session_id", "seq", "type", "ts", "received_at"):
        if ev.get(name) is None:
            raise Invalid("MISSING_FIELD")
    if not isinstance(ev["type"], str) or ev["type"] not in SCHEMA:
        raise Invalid("UNKNOWN_TYPE")
    fields = SCHEMA[ev["type"]]
    for name in fields:
        if ev.get(name) is None:
            raise Invalid("MISSING_FIELD")
    for name in ("customer", "counterparty", "merchant", "beneficiary", "config", "rules"):
        if name in fields and not isinstance(ev[name], dict):
            raise Invalid("INVALID_FIELD")  # e.g. a list or a number where an object belongs
    if ev["type"] == "TRANSFER" and "first_seen" not in ev["counterparty"]:
        raise Invalid("MISSING_FIELD")
    if ev["type"] == "SESSION_START":
        for name in ("night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms",
                     "accounts", "rules"):
            if ev["config"].get(name) is None:
                raise Invalid("MISSING_FIELD")

    if not isinstance(ev["session_id"], str) or not POS_INT(ev["seq"]):
        raise Invalid("INVALID_FIELD")
    if not TS(ev["ts"]) or not TS(ev["received_at"]):
        raise Invalid("INVALID_FIELD")
    _check_fields(ev, fields)
    if ev["type"] == "TRANSFER":
        fs = ev["counterparty"]["first_seen"]
        if fs is not None and not DATE(fs):
            raise Invalid("INVALID_FIELD")
    if ev["type"] in ("TRANSFER", "MFS_CASHOUT"):
        memo = ev.get("memo")
        if memo is not None and not isinstance(memo, str):
            raise Invalid("INVALID_FIELD")
    if ev["type"] == "SESSION_START":
        _check_config(ev["config"])
