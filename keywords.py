"""Keyword table from the Night Watch Rule Language (Section 2), plus the event schema."""

OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}  # money-out events
IN_TYPES = {"SALARY_CREDIT", "REMITTANCE_IN"}  # money-in events
MONEY_TYPES = OUT_TYPES | IN_TYPES

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {
    "ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
    "CARD_TESTING", "DORMANT_REACTIVATION", "NONE",
}
OPERATORS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

BUILTIN_FACTS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

# ---------------------------------------------------------------------------
# Features. Each spec says what history events count and how.
#   kind:   count | sum | max | distinct | last | since
#   types:  event types that count
#   key:    account | customer | card | device | payee  (shared with the current event)
#   win:    window in minutes (None = whole night, for last/since)
#   inc:    the current event also counts if it qualifies
#   filter: extra condition on the past event
#   field:  the field read by sum/max/distinct/last
# ---------------------------------------------------------------------------
OUT4 = OUT_TYPES


def _f(kind, types, key, win=None, inc=False, filter=None, field=None):
    return dict(kind=kind, types=set(types), key=key, win=win, inc=inc, filter=filter, field=field)


def _failed(e):
    return e.get("success") is False


def _succeeded(e):
    return e.get("success") is True


FEATURES = {
    "f.agents_90m": _f("distinct", {"MFS_CASHOUT"}, "account", 90, inc=True, field="agent_id"),
    "f.bills_20m": _f("count", {"BILL_PAY"}, "account", 20),
    "f.card_30m": _f("count", {"CARD_TXN"}, "card", 30),
    "f.card_cnt_5m": _f("count", {"CARD_TXN"}, "card", 5),
    "f.card_count_10m": _f("count", {"CARD_TXN"}, "card", 10),
    "f.card_max_120m": _f("max", {"CARD_TXN"}, "card", 120, inc=True, field="amount"),
    "f.card_max_30m": _f("max", {"CARD_TXN"}, "card", 30, field="amount"),
    "f.card_txn_15m": _f("count", {"CARD_TXN"}, "card", 15),
    "f.cash_count_60m": _f("count", {"MFS_CASHOUT"}, "customer", 60),
    "f.cash_max_45m": _f("max", {"MFS_CASHOUT"}, "account", 45, field="amount"),
    "f.cashouts_10m": _f("count", {"MFS_CASHOUT"}, "account", 10),
    "f.cp_senders_30m": _f("distinct", {"TRANSFER"}, "payee", 30, inc=True, field="account_id"),
    "f.cust_amt_60m": _f("sum", {"TRANSFER", "LOGIN"}, "customer", 60, field="amount"),
    "f.dev_big_60m": _f("count", {"TRANSFER", "MFS_CASHOUT"}, "device", 60,
                        filter=lambda e: _is_int(e.get("amount")) and e["amount"] >= 10000),
    "f.dev_fail_30m": _f("count", {"LOGIN"}, "device", 30, filter=_failed),
    "f.dev_people_60m": _f("distinct", {"LOGIN", "TRANSFER"}, "device", 60, field="customer.id"),
    "f.devices_60m": _f("distinct", {"LOGIN"}, "customer", 60, field="device_id"),
    "f.failed_25m": _f("count", {"LOGIN"}, "customer", 25, filter=_failed),
    "f.last_memo": _f("last", {"TRANSFER"}, "account", field="memo"),
    "f.last_out_memo": _f("last", {"TRANSFER", "MFS_CASHOUT"}, "account", field="memo"),
    "f.last_reset_method": _f("last", {"PASSWORD_RESET"}, "customer", field="method"),
    "f.mins_since_device_change": _f("since", {"DEVICE_CHANGE"}, "customer"),
    "f.mins_since_fail": _f("since", {"LOGIN"}, "customer", filter=_failed),
    "f.mins_since_login": _f("since", {"LOGIN"}, "customer", filter=_succeeded),
    "f.mins_since_out": _f("since", OUT4, "account"),
    "f.mins_since_reset": _f("since", {"PASSWORD_RESET"}, "customer"),
    "f.mins_since_sim_swap": _f("since", {"SIM_SWAP"}, "customer"),
    "f.new_device": _f("last", {"DEVICE_CHANGE"}, "customer", field="new_device_id"),
    "f.out_cnt_60m": _f("count", OUT4, "account", 60),
    "f.out_new_sum_90m": _f("sum", {"TRANSFER"}, "account", 90, field="amount",
                            filter=lambda e: (e.get("counterparty") or {}).get("first_seen") is None),
    "f.out_sum_30m_inc": _f("sum", OUT4, "account", 30, inc=True, field="amount"),
    "f.payers_60m": _f("distinct", {"TRANSFER"}, "payee", 60, field="account_id"),
    "f.senders_15m": _f("distinct", {"TRANSFER"}, "payee", 15, inc=True, field="account_id"),
    "f.senders_to_cp_60m": _f("distinct", {"TRANSFER"}, "payee", 60, inc=True, field="account_id"),
    "f.small_card_10m": _f("count", {"CARD_TXN"}, "card", 10,
                           filter=lambda e: _is_int(e.get("amount")) and e["amount"] <= 100),
    "f.tr_max_60m": _f("max", {"TRANSFER"}, "account", 60, field="amount"),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = _f("count", {"LOGIN"}, "customer", _n, filter=_failed)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = _f("count", OUT4, "account", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = _f("sum", OUT4, "account", _n, field="amount")


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


# Event fields a rule may read (event.<path>). Any other event.* path is not in the keyword table -> missing.
EVENT_FIELDS = [
    "event.type", "event.amount", "event.account_id", "event.customer.id", "event.customer.segment",
    "event.customer.age_band", "event.customer.account_age_days", "event.customer.last_active_days",
    "event.customer.avg_monthly_out", "event.customer.home_geo", "event.geo", "event.device_id",
    "event.rail", "event.memo", "event.counterparty.account_id", "event.counterparty.bank",
    "event.counterparty.name", "event.counterparty.first_seen", "event.agent_id", "event.card_id",
    "event.merchant.id", "event.merchant.category", "event.merchant.country", "event.entry_mode",
    "event.biller_category", "event.source", "event.source_country", "event.success",
    "event.old_device_id", "event.new_device_id", "event.method", "event.beneficiary.account_id",
    "event.beneficiary.bank", "event.beneficiary.name", "event.ref_seq", "event.verdict",
]

# Facts that are echoed in the response "facts" object (event.* fields are never echoed).
ECHO_FACTS = BUILTIN_FACTS | set(FEATURES)
