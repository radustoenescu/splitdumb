import asyncio

import backend
import config


class MemoryStorage:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def getItem(self, key: str) -> str | None:
        return self._data.get(key)

    def setItem(self, key: str, value: str) -> None:
        self._data[key] = value

    def removeItem(self, key: str) -> None:
        self._data.pop(key, None)


def test_local_backend_auth_and_profiles() -> None:
    storage = MemoryStorage()
    local = backend.LocalBackend(storage=storage)

    u1_id = config.LOCAL_MOCK_USERS[0]["id"]
    u2_id = config.LOCAL_MOCK_USERS[1]["id"]

    user = asyncio.run(local.get_user())
    assert user is not None and user.id == u1_id

    switched = local.switch_user(u2_id)
    assert switched.id == u2_id

    asyncio.run(local.update_base_currency(u2_id, "RON"))
    profiles = asyncio.run(local.get_profiles())
    u2_prof = [p for p in profiles if p["id"] == u2_id][0]
    assert u2_prof["base_currency"] == "RON"

    asyncio.run(local.sign_out())
    reset = asyncio.run(local.get_user())
    assert reset is not None and reset.id == u1_id


def test_local_backend_crud_balances_pagination_and_analytics() -> None:
    storage = MemoryStorage()
    local = backend.LocalBackend(storage=storage)
    u1_id = config.LOCAL_MOCK_USERS[0]["id"]
    u2_id = config.LOCAL_MOCK_USERS[1]["id"]

    created = asyncio.run(
        local.create_expenses(
            [
                {
                    "title": "Groceries",
                    "amount_cents": 8000,
                    "currency": "EUR",
                    "paid_by": u1_id,
                    "split_mode": "equal",
                    "other_share_bps": 5000,
                    "owed_cents": 4000,
                    "expense_date": "2026-12-15",
                    "tags": ["food", "home"],
                    "is_settlement": False,
                },
                {
                    "title": "Old Trip",
                    "amount_cents": 20000,
                    "currency": "RON",
                    "paid_by": u2_id,
                    "split_mode": "equal",
                    "other_share_bps": 5000,
                    "owed_cents": 10000,
                    "expense_date": "2026-10-10",
                    "tags": ["travel"],
                    "is_settlement": False,
                },
            ],
            created_by=u1_id,
        )
    )
    assert len(created) == 2

    balances = asyncio.run(local.get_balances(u1_id))
    assert balances == [
        {"currency": "EUR", "net_cents": 4000},
        {"currency": "RON", "net_cents": -10000},
    ]

    tags = asyncio.run(local.get_all_tags())
    assert tags == ["food", "home", "travel"]

    # Update & delete
    first_id = created[0]["id"]
    updated = asyncio.run(local.update_expense(first_id, {"title": "Market"}))
    assert updated["title"] == "Market"

    # Analytics query
    food_rows = asyncio.run(
        local.query_analytics_expenses(["food"], tag_mode="and", date_from="2026-12-01")
    )
    assert len(food_rows) == 1 and food_rows[0]["title"] == "Market"

    # Range & before check
    assert asyncio.run(local.has_expenses_before("2026-11-01")) is True
    oct_rows = asyncio.run(local.list_expenses_in_range("2026-10-01", "2026-10-31"))
    assert len(oct_rows) == 1

    asyncio.run(local.delete_expense(first_id))
    assert asyncio.run(local.get_expense(first_id)) is None
