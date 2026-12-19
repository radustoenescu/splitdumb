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


class _JsObj:
    """Minimal JS-object stand-in that raises AttributeError on undefined properties."""

    def __init__(self, **kwargs) -> None:
        for k, v in kwargs.items():
            setattr(self, k, v)


class _FakePostgrestBuilder:
    """Simulates @supabase/postgrest-js builder chaining + awaitable execution."""

    def __init__(self, store: dict, table: str) -> None:
        self._store = store
        self._table = table
        self._op = "select"
        self._payload = None
        self._filters = []
        self._orders = []
        self._limit: int | None = None
        self._want_rows = False

    def select(self, columns: str = "*"):
        if self._op == "select":
            self._want_rows = True
        else:
            self._want_rows = True
        return self

    def insert(self, payload):
        self._op = "insert"
        self._payload = payload
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = payload
        return self

    def delete(self):
        self._op = "delete"
        return self

    def eq(self, col: str, val):
        self._filters.append(lambda r: r.get(col) == val)
        return self

    def gte(self, col: str, val):
        self._filters.append(lambda r: str(r.get(col, "")) >= str(val))
        return self

    def lte(self, col: str, val):
        self._filters.append(lambda r: str(r.get(col, "")) <= str(val))
        return self

    def lt(self, col: str, val):
        self._filters.append(lambda r: str(r.get(col, "")) < str(val))
        return self

    def contains(self, col: str, vals: list):
        self._filters.append(lambda r: set(vals).issubset(set(r.get(col) or [])))
        return self

    def overlaps(self, col: str, vals: list):
        self._filters.append(lambda r: bool(set(vals) & set(r.get(col) or [])))
        return self

    def order(self, col: str, opts: dict | None = None):
        asc = True if opts is None else bool(opts.get("ascending", True))
        self._orders.append((col, asc))
        return self

    def limit(self, count: int):
        self._limit = count
        return self

    def _execute(self):
        rows = self._store[self._table]
        if self._op == "insert":
            inserted = []
            for idx, item in enumerate(self._payload):
                row = dict(item)
                row.setdefault("id", f"sb-{len(rows) + idx + 1}")
                row.setdefault("created_at", f"{row.get('expense_date', '2026-01-01')}T10:00:00Z")
                rows.append(row)
                inserted.append(dict(row))
            return _JsObj(data=inserted if self._want_rows else None, error=None)

        matched = [r for r in rows if all(fn(r) for fn in self._filters)]
        if self._op == "update":
            updated = []
            for r in matched:
                r.update(self._payload)
                updated.append(dict(r))
            return _JsObj(data=updated if self._want_rows else None, error=None)

        if self._op == "delete":
            ids = {id(r) for r in matched}
            self._store[self._table] = [r for r in rows if id(r) not in ids]
            return _JsObj(data=None, error=None)

        result = [dict(r) for r in matched]
        for col, asc in reversed(self._orders):
            result.sort(key=lambda r, c=col: str(r.get(c, "")), reverse=not asc)
        if self._limit is not None:
            result = result[: self._limit]
        return _JsObj(data=result, error=None)

    def __await__(self):
        async def _coro():
            return self._execute()

        return _coro().__await__()


class _FakeSupabaseAuth:
    def __init__(self, user_dict: dict) -> None:
        self._user_obj = _JsObj(**user_dict)
        self._signed_in = True

    async def getSession(self):
        session = _JsObj(user=self._user_obj) if self._signed_in else None
        return _JsObj(data=_JsObj(session=session), error=None)

    async def signInWithPassword(self, credentials: dict):
        self._signed_in = True
        return _JsObj(data=_JsObj(user=self._user_obj), error=None)

    async def signOut(self):
        self._signed_in = False
        return _JsObj(error=None)


class _FakeJsSupabaseClient:
    """Mimics @supabase/supabase-js v2 on MicroPython JsProxy: has 'from', NEVER 'from_'."""

    def __init__(self, profiles: list[dict], active_user_id: str) -> None:
        self._store = {"profiles": [dict(p) for p in profiles], "expenses": []}
        self._active_user_id = active_user_id
        u = [p for p in profiles if p["id"] == active_user_id][0]
        self.auth = _FakeSupabaseAuth({"id": u["id"], "email": u["email"]})
        # Define JS property "from" directly; accessing .from_ raises AttributeError!
        setattr(self, "from", self._from_table)

    def _from_table(self, table: str) -> _FakePostgrestBuilder:
        return _FakePostgrestBuilder(self._store, table)

    async def rpc(self, fn_name: str):
        if fn_name == "get_balances":
            import core

            data = core.compute_balances(self._store["expenses"], self._active_user_id)
            return _JsObj(data=data, error=None)
        if fn_name == "get_all_tags":
            tags = sorted({t for e in self._store["expenses"] for t in (e.get("tags") or [])})
            return _JsObj(data=[{"tag": t} for t in tags], error=None)
        raise AssertionError(f"Unexpected RPC {fn_name}")


def test_supabase_backend_never_uses_from_underscore_and_matches_contract() -> None:
    u1 = config.LOCAL_MOCK_USERS[0]
    u2 = config.LOCAL_MOCK_USERS[1]
    fake_client = _FakeJsSupabaseClient([u1, u2], active_user_id=u1["id"])
    assert not hasattr(fake_client, "from_")

    sb = backend.SupabaseBackend(client=fake_client)

    user = asyncio.run(sb.get_user())
    assert user is not None and user.id == u1["id"]

    profiles = asyncio.run(sb.get_profiles())
    assert len(profiles) == 2

    asyncio.run(sb.update_base_currency(u1["id"], "RON"))
    updated_profiles = asyncio.run(sb.get_profiles())
    assert [p for p in updated_profiles if p["id"] == u1["id"]][0]["base_currency"] == "RON"

    created = asyncio.run(
        sb.create_expenses(
            [
                {
                    "title": "Dinner",
                    "amount_cents": 6000,
                    "currency": "EUR",
                    "paid_by": u1["id"],
                    "split_mode": "equal",
                    "other_share_bps": 5000,
                    "owed_cents": 3000,
                    "expense_date": "2026-12-18",
                    "tags": ["food", "date"],
                    "is_settlement": False,
                }
            ],
            created_by=u1["id"],
        )
    )
    assert len(created) == 1
    exp_id = created[0]["id"]

    assert asyncio.run(sb.get_balances(u1["id"])) == [{"currency": "EUR", "net_cents": 3000}]
    assert asyncio.run(sb.get_all_tags()) == ["date", "food"]

    initial = asyncio.run(sb.list_initial_expenses("2026-12-01", min_limit=25))
    assert len(initial) == 1
    assert asyncio.run(sb.has_expenses_before("2026-12-19")) is True
    assert len(asyncio.run(sb.list_expenses_in_range("2026-12-01", "2026-12-31"))) == 1

    and_rows = asyncio.run(sb.query_analytics_expenses(["food", "date"], tag_mode="and"))
    or_rows = asyncio.run(sb.query_analytics_expenses(["food", "other"], tag_mode="or"))
    assert len(and_rows) == 1 and len(or_rows) == 1

    upd = asyncio.run(sb.update_expense(exp_id, {"title": "Late Dinner"}))
    assert upd["title"] == "Late Dinner"
    fetched = asyncio.run(sb.get_expense(exp_id))
    assert fetched is not None and fetched["title"] == "Late Dinner"

    asyncio.run(sb.delete_expense(exp_id))
    assert asyncio.run(sb.get_expense(exp_id)) is None

    asyncio.run(sb.sign_out())
    assert asyncio.run(sb.get_user()) is None
    signed_back = asyncio.run(sb.sign_in(u1["email"], "pw"))
    assert signed_back.id == u1["id"]
