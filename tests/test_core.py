import pytest

import core


def test_parse_and_format_money() -> None:
    assert core.parse_amount_cents("12.50") == 1250
    assert core.parse_amount_cents("12,5") == 1250
    assert core.parse_amount_cents("100") == 10000
    assert core.parse_amount_cents("0.05") == 5
    assert core.format_cents(1250) == "12.50"
    assert core.format_cents(-1250) == "-12.50"
    assert core.format_cents(1250, signed=True) == "+12.50"
    assert core.format_money(5000, "eur", signed=True) == "+50.00 EUR"

    for bad in ("", "0", "-5", "12.345", "abc"):
        with pytest.raises(ValueError):
            core.parse_amount_cents(bad)


def test_split_math_and_rounding() -> None:
    assert core.compute_owed_cents(1000, "equal") == (5000, 500)
    # Odd cent rounds once cleanly (10.01 / 2 -> 5.01)
    assert core.compute_owed_cents(1001, "equal") == (5000, 501)
    assert core.compute_owed_cents(1000, "full") == (10000, 1000)
    assert core.compute_owed_cents(1000, "custom", 0) == (0, 0)
    assert core.compute_owed_cents(10000, "custom", 3333) == (3333, 3333)

    assert core.parse_percent_to_bps("33.33") == 3333
    assert core.parse_percent_to_bps("0") == 0
    assert core.parse_percent_to_bps("100") == 10000
    assert core.bps_to_percent_str(5000) == "50"
    assert core.bps_to_percent_str(3333) == "33.33"

    with pytest.raises(ValueError):
        core.parse_percent_to_bps("101")


def test_tag_validation_and_settlement_rules() -> None:
    assert core.normalize_tags(["Food", "trip-2026", "at@home", "a_b", "food"]) == [
        "food",
        "trip-2026",
        "at@home",
        "a_b",
    ]
    assert core.parse_tag_input("food, dinner  trip-1") == ["food", "dinner", "trip-1"]

    with pytest.raises(ValueError):
        core.normalize_tag("has space")
    with pytest.raises(ValueError):
        core.normalize_tag("bad!char")
    with pytest.raises(ValueError):
        core.normalize_tags(["food", "settlement"], is_settlement=False)

    assert core.normalize_tags(["bank-transfer"], is_settlement=True) == [
        "settlement",
        "bank-transfer",
    ]


def test_balances_and_multi_currency_settlement_zeroes_out() -> None:
    u1, u2 = "u1", "u2"
    expenses = [
        {
            "currency": "EUR",
            "paid_by": u1,
            "amount_cents": 10000,
            "owed_cents": 5000,
        },
        {
            "currency": "RON",
            "paid_by": u2,
            "amount_cents": 25000,
            "owed_cents": 12500,
        },
        # Personal 0% expense has zero balance impact
        {
            "currency": "EUR",
            "paid_by": u1,
            "amount_cents": 2000,
            "owed_cents": 0,
        },
    ]

    bal_u1 = core.compute_balances(expenses, u1)
    bal_u2 = core.compute_balances(expenses, u2)
    assert bal_u1 == [
        {"currency": "EUR", "net_cents": 5000},
        {"currency": "RON", "net_cents": -12500},
    ]
    assert bal_u2 == [
        {"currency": "EUR", "net_cents": -5000},
        {"currency": "RON", "net_cents": 12500},
    ]

    # Settle both currencies at once from u1's view
    settlements = core.build_settlement_entries(
        balances=bal_u1,
        selected_currencies=["EUR", "RON"],
        me_id=u1,
        partner_id=u2,
        now_iso_minute="2026-12-19T10:15",
        expense_date="2026-12-19",
    )
    assert len(settlements) == 2
    assert settlements[0]["title"] == "settle-2026-12-19T10:15"
    assert settlements[0]["paid_by"] == u2  # u2 owed u1 EUR
    assert settlements[1]["paid_by"] == u1  # u1 owed u2 RON
    assert all(s["is_settlement"] and s["tags"] == ["settlement"] for s in settlements)

    # Combined ledger now has zero balance for both users
    assert core.compute_balances(expenses + settlements, u1) == []
    assert core.compute_balances(expenses + settlements, u2) == []


def test_analytics_filters_and_excludes_settlements_by_default() -> None:
    rows = [
        {
            "id": "1",
            "currency": "EUR",
            "paid_by": "u1",
            "amount_cents": 4000,
            "owed_cents": 2000,
            "expense_date": "2026-12-05",
            "tags": ["food", "dinner"],
            "is_settlement": False,
        },
        {
            "id": "2",
            "currency": "EUR",
            "paid_by": "u2",
            "amount_cents": 6000,
            "owed_cents": 3000,
            "expense_date": "2026-12-10",
            "tags": ["food"],
            "is_settlement": False,
        },
        {
            "id": "3",
            "currency": "EUR",
            "paid_by": "u2",
            "amount_cents": 2000,
            "owed_cents": 2000,
            "expense_date": "2026-12-11",
            "tags": ["settlement"],
            "is_settlement": True,
        },
    ]

    # Default excludes settlement
    all_non_settle = core.filter_expenses_for_analytics(rows, [])
    assert [r["id"] for r in all_non_settle] == ["1", "2"]

    # AND vs OR
    and_match = core.filter_expenses_for_analytics(rows, ["food", "dinner"], tag_mode="and")
    assert [r["id"] for r in and_match] == ["1"]
    or_match = core.filter_expenses_for_analytics(rows, ["dinner", "settlement"], tag_mode="or")
    assert [r["id"] for r in or_match] == ["1", "3"]

    # Date range
    ranged = core.filter_expenses_for_analytics(
        rows, [], date_from="2026-12-08", date_to="2026-12-15"
    )
    assert [r["id"] for r in ranged] == ["2"]

    # Summary totals
    summary = core.summarize_analytics(all_non_settle, user_id="u1")
    assert summary == [
        {"currency": "EUR", "total_cents": 10000, "your_share_cents": 5000, "count": 2}
    ]


def test_fx_conversion_and_date_helpers() -> None:
    rates = {"RON": 5.0, "USD": 1.1}
    total, missing = core.consolidate_amounts(
        [("EUR", 1000), ("RON", 5000), ("XYZ", 100)],
        base_currency="EUR",
        rates_from_base=rates,
    )
    assert total == 2000
    assert missing == ["XYZ"]

    assert core.add_months_ym(2026, 1, -1) == (2025, 12)
    assert core.month_bounds(2024, 2) == ("2024-02-01", "2024-02-29")
    assert core.subtract_days_iso("2026-03-05", 10) == "2026-02-23"


def test_date_display_and_initials_helpers() -> None:
    assert core.format_date_parts("2026-12-19") == ("19", "Dec", "December 2026")
    assert core.format_date_parts("2026-01-05") == ("05", "Jan", "January 2026")

    assert core.format_relative_day("2026-12-19", "2026-12-19") == "Today"
    assert core.format_relative_day("2026-12-18", "2026-12-19") == "Yesterday"
    assert core.format_relative_day("2026-03-01", "2026-03-02") == "Yesterday"
    assert core.format_relative_day("2026-12-05", "2026-12-19") == "5 Dec"
    assert core.format_relative_day("2025-11-30", "2026-12-19") == "30 Nov 2025"

    assert core.extract_initials("Radu (Local)") == "R"
    assert core.extract_initials("Radu Stoenescu") == "RS"
    assert core.extract_initials("roxana.angheloiu@gmail.com") == "RA"
    assert core.extract_initials("") == "?"
    assert core.extract_initials("—") == "?"


def test_sync_cooldown() -> None:
    assert core.should_auto_refresh(1000, 0) is True
    assert core.should_auto_refresh(2000, 1000, cooldown_ms=1500) is False
    assert core.should_auto_refresh(2500, 1000, cooldown_ms=1500) is True
