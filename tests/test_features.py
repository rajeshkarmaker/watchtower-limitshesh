"""Exhaustive tests for all 8 built-in facts and all 49 features."""
from __future__ import annotations

from dataclasses import dataclass, field

from app.constants import BUILTIN_FACTS, FEATURE_SPECS
from app.features import compute_builtin, compute_feature, lookup, parse_ts
from app.validation import sanitize
from tests.conftest import (
    make_bill,
    make_card,
    make_cashout,
    make_customer,
    make_login,
    make_transfer,
    ts_at,
)


@dataclass
class DummySession:
    accounts: dict[str, int] = field(default_factory=lambda: {"A-1": 50000, "A-2": 40000})
    history: list = field(default_factory=list)
    fraud_payees: set = field(default_factory=set)

    def add(self, ev: dict) -> None:
        s = sanitize(ev)
        self.history.append((parse_ts(s["ts"]), s))


def test_all_8_builtin_facts():
    sess = DummySession()
    sess.fraud_payees.add("X-BAD")
    # Beneficiary add at t=10:00
    sess.add({
        "session_id": "S-1", "seq": 2, "type": "BENEFICIARY_ADD",
        "ts": ts_at(10, 0), "received_at": ts_at(10, 0),
        "customer": make_customer("C-1", avg_monthly_out=30000, home_geo="Dhaka"),
        "beneficiary": {"account_id": "X-BAD", "bank": "EB", "name": "Bad"},
    })
    # Transfer at t=25:59 (15m 59s after beneficiary add -> 15 whole minutes)
    tr = sanitize(make_transfer(
        seq=3, ts=ts_at(25, 59), account_id="A-1", amount=10000,
        geo="Chittagong", cp_account="X-BAD", first_seen="2026-12-01",
        customer=make_customer("C-1", avg_monthly_out=30000, home_geo="Dhaka"),
    ))
    t = parse_ts(tr["ts"])
    assert compute_builtin("account.balance", sess, tr, t) == 50000
    assert compute_builtin("txn.hour", sess, tr, t) == 22
    assert compute_builtin("txn.geo_is_home", sess, tr, t) is False
    assert compute_builtin("txn.amount_pct_of_monthly_avg", sess, tr, t) == (10000 * 100) // 30000
    assert compute_builtin("counterparty.is_new", sess, tr, t) is False
    assert compute_builtin("counterparty.first_seen_days", sess, tr, t) == 9
    assert compute_builtin("counterparty.confirmed_fraud", sess, tr, t) is True
    assert compute_builtin("counterparty.mins_since_beneficiary_add", sess, tr, t) == 15

    # Transfer with first_seen=None, avg_monthly_out=0, geo==home_geo, never added beneficiary
    tr2 = sanitize(make_transfer(
        seq=4, ts=ts_at(30, 0), account_id="A-1", amount=500,
        geo="Dhaka", cp_account="X-NEW", first_seen=None,
        customer=make_customer("C-1", avg_monthly_out=0, home_geo="Dhaka"),
    ))
    t2 = parse_ts(tr2["ts"])
    assert compute_builtin("txn.geo_is_home", sess, tr2, t2) is True
    assert compute_builtin("txn.amount_pct_of_monthly_avg", sess, tr2, t2) == 50000
    assert compute_builtin("counterparty.is_new", sess, tr2, t2) is True
    assert compute_builtin("counterparty.first_seen_days", sess, tr2, t2) is None
    assert compute_builtin("counterparty.confirmed_fraud", sess, tr2, t2) is False
    assert compute_builtin("counterparty.mins_since_beneficiary_add", sess, tr2, t2) is None

    # CARD_TXN: txn.geo_is_home and all counterparty.* MUST be missing (None)
    card = sanitize(make_card(seq=5, ts=ts_at(35)))
    t3 = parse_ts(card["ts"])
    assert compute_builtin("account.balance", sess, card, t3) == 50000
    assert compute_builtin("txn.hour", sess, card, t3) == 22
    assert compute_builtin("txn.geo_is_home", sess, card, t3) is None
    for b in BUILTIN_FACTS:
        if b.startswith("counterparty."):
            assert compute_builtin(b, sess, card, t3) is None

    # BILL_PAY: txn.geo_is_home missing
    bill = sanitize(make_bill(seq=6, ts=ts_at(36)))
    assert compute_builtin("txn.geo_is_home", sess, bill, parse_ts(bill["ts"])) is None

    # MFS_CASHOUT: txn.geo_is_home present, counterparty.* missing
    mfs = sanitize(make_cashout(seq=7, ts=ts_at(37), geo="Dhaka"))
    assert compute_builtin("txn.geo_is_home", sess, mfs, parse_ts(mfs["ts"])) is True
    assert compute_builtin("counterparty.is_new", sess, mfs, parse_ts(mfs["ts"])) is None


def test_event_field_whitelist_ignores_extra_and_envelope_fields():
    sess = DummySession()
    raw = make_transfer(seq=2, ts=ts_at(5), amount=1000)
    raw["extra_secret"] = 999
    ev = sanitize(raw)
    t = parse_ts(ev["ts"])
    cache = {}
    assert lookup("event.amount", sess, ev, t, cache) == 1000
    assert lookup("event.ts", sess, ev, t, cache) is None
    assert lookup("event.seq", sess, ev, t, cache) is None
    assert lookup("event.extra_secret", sess, ev, t, cache) is None
    assert lookup("f.unknown_risk_score", sess, ev, t, cache) is None


def test_every_single_49_features_and_edges():
    """Exercise all 49 features directly, verifying exact window edges and semantics."""
    tested = set()
    now_m = 200  # t = +200 min
    t_now = parse_ts(ts_at(now_m, 0))

    def check(name: str, hist_events: list[dict], cur_ev: dict, expected):
        tested.add(name)
        hist = [(parse_ts(e["ts"]), sanitize(e)) for e in hist_events]
        got = compute_feature(name, hist, sanitize(cur_ev), parse_ts(cur_ev["ts"]))
        assert got == expected, f"{name}: got {got!r} != expected {expected!r}"

    # 1. f.agents_90m (distinct agent_id, MFS_CASHOUT, account_id, 90m, inc=TRUE)
    check(
        "f.agents_90m",
        [
            make_cashout(seq=2, ts=ts_at(now_m - 90, -1), agent_id="AG-OUT"),   # excluded (t-90m-1s)
            make_cashout(seq=3, ts=ts_at(now_m - 90, 0), agent_id="AG-1"),      # included (t-90m exact)
            make_cashout(seq=4, ts=ts_at(now_m - 10, 0), agent_id="AG-1"),      # dup agent
        ],
        make_cashout(seq=5, ts=ts_at(now_m, 0), agent_id="AG-2"),               # inc=True adds AG-2
        2,
    )
    # Current event TRANSFER does NOT add itself to f.agents_90m (doesn't qualify)
    check(
        "f.agents_90m",
        [make_cashout(seq=3, ts=ts_at(now_m - 10, 0), agent_id="AG-1")],
        make_transfer(seq=5, ts=ts_at(now_m, 0)),
        1,
    )

    # 2. f.bills_20m (count, BILL_PAY, account_id, 20m, inc=FALSE)
    check(
        "f.bills_20m",
        [
            make_bill(seq=2, ts=ts_at(now_m - 20, -1)),  # excluded
            make_bill(seq=3, ts=ts_at(now_m - 20, 0)),   # included
            make_bill(seq=4, ts=ts_at(now_m - 5, 0)),    # included
        ],
        make_bill(seq=5, ts=ts_at(now_m, 0)),            # inc=False
        2,
    )

    # 3-5, 8. Card counts: f.card_cnt_5m, f.card_count_10m, f.card_txn_15m, f.card_30m
    for fname, w in [("f.card_cnt_5m", 5), ("f.card_count_10m", 10),
                     ("f.card_txn_15m", 15), ("f.card_30m", 30)]:
        check(
            fname,
            [
                make_card(seq=2, ts=ts_at(now_m - w, -1), card_id="CARD-1"),
                make_card(seq=3, ts=ts_at(now_m - w, 0), card_id="CARD-1"),
                make_card(seq=4, ts=ts_at(now_m - 1, 0), card_id="CARD-2"),  # different card
            ],
            make_card(seq=5, ts=ts_at(now_m, 0), card_id="CARD-1"),
            1,
        )
        # Missing card_id on TRANSFER -> None
        check(fname, [make_card(seq=3, ts=ts_at(now_m - 1, 0))], make_transfer(seq=5, ts=ts_at(now_m, 0)), None)

    # 6. f.card_max_120m (inc=TRUE, empty=None) & 7. f.card_max_30m (inc=FALSE, empty=None)
    check(
        "f.card_max_120m",
        [make_card(seq=2, ts=ts_at(now_m - 120, 0), amount=300)],
        make_card(seq=3, ts=ts_at(now_m, 0), amount=900),
        900,
    )
    check(
        "f.card_max_120m",
        [],
        make_card(seq=3, ts=ts_at(now_m, 0), amount=750),
        750,
    )
    check(
        "f.card_max_30m",
        [
            make_card(seq=2, ts=ts_at(now_m - 30, -1), amount=9999),
            make_card(seq=3, ts=ts_at(now_m - 30, 0), amount=400),
        ],
        make_card(seq=4, ts=ts_at(now_m, 0), amount=8000),
        400,
    )
    check("f.card_max_30m", [], make_card(seq=4, ts=ts_at(now_m, 0), amount=8000), None)

    # 9. f.cash_count_60m (customer.id) vs 11. f.cashouts_10m (account_id)
    check(
        "f.cash_count_60m",
        [
            make_cashout(seq=2, ts=ts_at(now_m - 60, -1), account_id="A-1"),
            make_cashout(seq=3, ts=ts_at(now_m - 60, 0), account_id="A-OTHER"),
        ],
        make_cashout(seq=4, ts=ts_at(now_m, 0), account_id="A-1"),
        1,
    )
    check(
        "f.cashouts_10m",
        [
            make_cashout(seq=2, ts=ts_at(now_m - 10, -1), account_id="A-1"),
            make_cashout(seq=3, ts=ts_at(now_m - 10, 0), account_id="A-1"),
            make_cashout(seq=4, ts=ts_at(now_m - 5, 0), account_id="A-2"),
        ],
        make_cashout(seq=5, ts=ts_at(now_m, 0), account_id="A-1"),
        1,
    )

    # 10. f.cash_max_45m (max amount, MFS_CASHOUT, account_id, 45m, inc=FALSE, empty=None)
    check(
        "f.cash_max_45m",
        [
            make_cashout(seq=2, ts=ts_at(now_m - 45, -1), amount=9000),
            make_cashout(seq=3, ts=ts_at(now_m - 45, 0), amount=2500),
            make_cashout(seq=4, ts=ts_at(now_m - 10, 0), amount=1500),
        ],
        make_cashout(seq=5, ts=ts_at(now_m, 0), amount=9999),
        2500,
    )
    check("f.cash_max_45m", [], make_cashout(seq=5, ts=ts_at(now_m, 0), amount=5000), None)

    # 12, 45, 46, 47. Counterparty senders: f.cp_senders_30m (inc=T), f.payers_60m (inc=F),
    # f.senders_15m (inc=T), f.senders_to_cp_60m (inc=T)
    check(
        "f.cp_senders_30m",
        [
            make_transfer(seq=2, ts=ts_at(now_m - 30, -1), account_id="A-9", cp_account="X-MULE"),
            make_transfer(seq=3, ts=ts_at(now_m - 30, 0), account_id="A-2", cp_account="X-MULE"),
        ],
        make_transfer(seq=4, ts=ts_at(now_m, 0), account_id="A-1", cp_account="X-MULE"),
        2,
    )
    check(
        "f.payers_60m",
        [
            make_transfer(seq=2, ts=ts_at(now_m - 60, -1), account_id="A-9", cp_account="X-MULE"),
            make_transfer(seq=3, ts=ts_at(now_m - 60, 0), account_id="A-2", cp_account="X-MULE"),
        ],
        make_transfer(seq=4, ts=ts_at(now_m, 0), account_id="A-1", cp_account="X-MULE"),
        1,
    )
    check(
        "f.senders_15m",
        [make_transfer(seq=2, ts=ts_at(now_m - 15, 0), account_id="A-2", cp_account="X-MULE")],
        make_transfer(seq=3, ts=ts_at(now_m, 0), account_id="A-1", cp_account="X-MULE"),
        2,
    )
    check(
        "f.senders_to_cp_60m",
        [make_transfer(seq=2, ts=ts_at(now_m - 60, 0), account_id="A-2", cp_account="X-MULE")],
        make_transfer(seq=3, ts=ts_at(now_m, 0), account_id="A-1", cp_account="X-MULE"),
        2,
    )

    # 13. f.cust_amt_60m (TRANSFER, LOGIN; extra amount on LOGIN MUST be stripped by sanitize!)
    login_with_extra = make_login(seq=2, ts=ts_at(now_m - 10, 0), success=True)
    login_with_extra["amount"] = 77777  # unlisted extra field on LOGIN -> must be ignored!
    check(
        "f.cust_amt_60m",
        [
            login_with_extra,
            make_transfer(seq=3, ts=ts_at(now_m - 60, -1), amount=5000),
            make_transfer(seq=4, ts=ts_at(now_m - 60, 0), amount=3000),
        ],
        make_transfer(seq=5, ts=ts_at(now_m, 0), amount=9999),
        3000,
    )

    # 14. f.dev_big_60m (TRANSFER, MFS_CASHOUT, device_id, amount >= 10000, 60m, inc=FALSE)
    check(
        "f.dev_big_60m",
        [
            make_transfer(seq=2, ts=ts_at(now_m - 10, 0), device_id="D-1", amount=9999),
            make_transfer(seq=3, ts=ts_at(now_m - 60, 0), device_id="D-1", amount=10000),
            make_transfer(seq=4, ts=ts_at(now_m - 60, -1), device_id="D-1", amount=50000),
        ],
        make_transfer(seq=5, ts=ts_at(now_m, 0), device_id="D-1", amount=20000),
        1,
    )

    # 15. f.dev_fail_30m (LOGIN, device_id, success=False, 30m)
    check(
        "f.dev_fail_30m",
        [
            make_login(seq=2, ts=ts_at(now_m - 30, -1), device_id="D-1", success=False),
            make_login(seq=3, ts=ts_at(now_m - 30, 0), device_id="D-1", success=False),
            make_login(seq=4, ts=ts_at(now_m - 5, 0), device_id="D-1", success=True),
        ],
        make_transfer(seq=5, ts=ts_at(now_m, 0), device_id="D-1"),
        1,
    )

    # 16. f.dev_people_60m (distinct customer.id, LOGIN/TRANSFER, device_id, 60m, inc=F)
    check(
        "f.dev_people_60m",
        [
            make_login(seq=2, ts=ts_at(now_m - 60, 0), device_id="D-1", customer=make_customer("C-1")),
            make_transfer(seq=3, ts=ts_at(now_m - 10, 0), device_id="D-1", customer=make_customer("C-2")),
            make_transfer(seq=4, ts=ts_at(now_m - 5, 0), device_id="D-1", customer=make_customer("C-2")),
        ],
        make_transfer(seq=5, ts=ts_at(now_m, 0), device_id="D-1", customer=make_customer("C-3")),
        2,
    )

    # 17. f.devices_60m (distinct device_id, LOGIN, customer.id, 60m, inc=F)
    check(
        "f.devices_60m",
        [
            make_login(seq=2, ts=ts_at(now_m - 60, -1), device_id="D-OLD"),
            make_login(seq=3, ts=ts_at(now_m - 60, 0), device_id="D-1"),
            make_login(seq=4, ts=ts_at(now_m - 5, 0), device_id="D-2"),
        ],
        make_transfer(seq=5, ts=ts_at(now_m, 0), device_id="D-3"),
        2,
    )

    # 18-22. Failed logins by customer: f.failed_25m + f.failed_logins_{20,30,45,60}m
    for fname, w in [("f.failed_25m", 25), ("f.failed_logins_20m", 20),
                     ("f.failed_logins_30m", 30), ("f.failed_logins_45m", 45),
                     ("f.failed_logins_60m", 60)]:
        check(
            fname,
            [
                make_login(seq=2, ts=ts_at(now_m - w, -1), success=False),
                make_login(seq=3, ts=ts_at(now_m - w, 0), success=False),
                make_login(seq=4, ts=ts_at(now_m - 1, 0), success=True),
            ],
            make_transfer(seq=5, ts=ts_at(now_m, 0)),
            1,
        )

    # 23. f.last_memo (latest TRANSFER memo; null on latest MUST return None, NOT fall back!)
    check(
        "f.last_memo",
        [
            make_transfer(seq=2, ts=ts_at(10), memo="earlier"),
            make_transfer(seq=3, ts=ts_at(20), memo=None),
        ],
        make_transfer(seq=4, ts=ts_at(30), memo="now"),
        None,
    )
    check(
        "f.last_memo",
        [
            make_transfer(seq=2, ts=ts_at(10), memo="earlier"),
            make_cashout(seq=3, ts=ts_at(20), memo="cashout-memo"),
        ],
        make_transfer(seq=4, ts=ts_at(30)),
        "earlier",
    )

    # 24. f.last_out_memo (TRANSFER or MFS_CASHOUT)
    check(
        "f.last_out_memo",
        [
            make_transfer(seq=2, ts=ts_at(10), memo="earlier"),
            make_cashout(seq=3, ts=ts_at(20), memo="cashout-memo"),
        ],
        make_transfer(seq=4, ts=ts_at(30)),
        "cashout-memo",
    )

    # 25. f.last_reset_method & 30. f.mins_since_reset
    reset_ev = {
        "session_id": "S-1", "seq": 2, "type": "PASSWORD_RESET",
        "ts": ts_at(now_m - 12, -30), "received_at": ts_at(now_m - 12, -30),
        "customer": make_customer(), "device_id": "D-1", "method": "CALL_CENTER",
    }
    check("f.last_reset_method", [reset_ev], make_transfer(seq=3, ts=ts_at(now_m, 0)), "CALL_CENTER")
    check("f.mins_since_reset", [reset_ev], make_transfer(seq=3, ts=ts_at(now_m, 0)), 12)

    # 26. f.mins_since_device_change & 32. f.new_device
    dc_ev = {
        "session_id": "S-1", "seq": 2, "type": "DEVICE_CHANGE",
        "ts": ts_at(now_m - 7, -59), "received_at": ts_at(now_m - 7, -59),
        "customer": make_customer(), "old_device_id": "D-OLD", "new_device_id": "D-NEW",
    }
    check("f.mins_since_device_change", [dc_ev], make_transfer(seq=3, ts=ts_at(now_m, 0)), 7)
    check("f.new_device", [dc_ev], make_transfer(seq=3, ts=ts_at(now_m, 0)), "D-NEW")

    # 27. f.mins_since_fail & 28. f.mins_since_login
    check(
        "f.mins_since_fail",
        [
            make_login(seq=2, ts=ts_at(now_m - 20, 0), success=False),
            make_login(seq=3, ts=ts_at(now_m - 5, 0), success=True),
        ],
        make_transfer(seq=4, ts=ts_at(now_m, 0)),
        20,
    )
    check(
        "f.mins_since_login",
        [
            make_login(seq=2, ts=ts_at(now_m - 20, 0), success=True),
            make_login(seq=3, ts=ts_at(now_m - 5, 0), success=False),
        ],
        make_transfer(seq=4, ts=ts_at(now_m, 0)),
        20,
    )

    # 29. f.mins_since_out
    check(
        "f.mins_since_out",
        [make_bill(seq=2, ts=ts_at(now_m - 9, -15))],
        make_transfer(seq=3, ts=ts_at(now_m, 0)),
        9,
    )

    # 31. f.mins_since_sim_swap
    ss_ev = {
        "session_id": "S-1", "seq": 2, "type": "SIM_SWAP",
        "ts": ts_at(now_m - 15, 0), "received_at": ts_at(now_m - 15, 0),
        "customer": make_customer(),
    }
    check("f.mins_since_sim_swap", [ss_ev], make_transfer(seq=3, ts=ts_at(now_m, 0)), 15)

    # 33-38. Outgoing counts: f.out_cnt_60m + f.out_count_{10,15,20,25,30}m
    for fname, w in [("f.out_cnt_60m", 60), ("f.out_count_10m", 10),
                     ("f.out_count_15m", 15), ("f.out_count_20m", 20),
                     ("f.out_count_25m", 25), ("f.out_count_30m", 30)]:
        check(
            fname,
            [
                make_bill(seq=2, ts=ts_at(now_m - w, -1)),
                make_bill(seq=3, ts=ts_at(now_m - w, 0)),
                make_card(seq=4, ts=ts_at(now_m - 2, 0)),
            ],
            make_transfer(seq=5, ts=ts_at(now_m, 0)),
            2,
        )

    # 39. f.out_new_sum_90m (TRANSFER with first_seen is None, 90m, inc=FALSE)
    check(
        "f.out_new_sum_90m",
        [
            make_transfer(seq=2, ts=ts_at(now_m - 90, -1), amount=5000, first_seen=None),
            make_transfer(seq=3, ts=ts_at(now_m - 90, 0), amount=3000, first_seen=None),
            make_transfer(seq=4, ts=ts_at(now_m - 10, 0), amount=4000, first_seen="2026-01-01"),
        ],
        make_transfer(seq=5, ts=ts_at(now_m, 0), amount=9000, first_seen=None),
        3000,
    )

    # 40. f.out_sum_30m_inc (inc=TRUE) vs 41-44. f.out_sum_{15,30,60,90}m (inc=FALSE)
    check(
        "f.out_sum_30m_inc",
        [
            make_bill(seq=2, ts=ts_at(now_m - 30, -1), amount=100),
            make_bill(seq=3, ts=ts_at(now_m - 30, 0), amount=200),
        ],
        make_transfer(seq=4, ts=ts_at(now_m, 0), amount=500),
        700,
    )
    for fname, w in [("f.out_sum_15m", 15), ("f.out_sum_30m", 30),
                     ("f.out_sum_60m", 60), ("f.out_sum_90m", 90)]:
        check(
            fname,
            [
                make_bill(seq=2, ts=ts_at(now_m - w, -1), amount=100),
                make_bill(seq=3, ts=ts_at(now_m - w, 0), amount=250),
            ],
            make_transfer(seq=4, ts=ts_at(now_m, 0), amount=500),
            250,
        )

    # 48. f.small_card_10m (CARD_TXN, card_id, amount <= 100, 10m, inc=FALSE)
    check(
        "f.small_card_10m",
        [
            make_card(seq=2, ts=ts_at(now_m - 10, -1), amount=50),
            make_card(seq=3, ts=ts_at(now_m - 10, 0), amount=100),
            make_card(seq=4, ts=ts_at(now_m - 5, 0), amount=101),
        ],
        make_card(seq=5, ts=ts_at(now_m, 0), amount=50),
        1,
    )

    # 49. f.tr_max_60m (TRANSFER, account_id, max amount, 60m, inc=FALSE, empty=None)
    check(
        "f.tr_max_60m",
        [
            make_transfer(seq=2, ts=ts_at(now_m - 60, -1), amount=99999),
            make_transfer(seq=3, ts=ts_at(now_m - 60, 0), amount=4000),
            make_bill(seq=4, ts=ts_at(now_m - 5, 0), amount=88888),  # BILL_PAY ignored
        ],
        make_transfer(seq=5, ts=ts_at(now_m, 0), amount=10000),
        4000,
    )
    check("f.tr_max_60m", [], make_transfer(seq=5, ts=ts_at(now_m, 0), amount=10000), None)

    # Guarantee 100% coverage of all 49 features!
    assert tested == set(FEATURE_SPECS.keys()), f"untested features: {set(FEATURE_SPECS.keys()) - tested}"


def test_distinct_type_sensitivity():
    """Values of different JSON types (e.g. 1 vs '1') count as distinct."""
    t1 = parse_ts(ts_at(10))
    t2 = parse_ts(ts_at(12))
    t3 = parse_ts(ts_at(15))
    hist = [
        (t1, {"type": "MFS_CASHOUT", "account_id": "A-1", "agent_id": 1}),
        (t2, {"type": "MFS_CASHOUT", "account_id": "A-1", "agent_id": "1"}),
    ]
    cur = {"type": "MFS_CASHOUT", "ts": ts_at(15), "account_id": "A-1", "agent_id": True}
    # 1 (int), "1" (str), True (bool) -> 3 distinct typed values
    assert compute_feature("f.agents_90m", hist, cur, t3) == 3
