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

    def upsert(self, payload, opts: dict | None = None):
        self._op = "upsert"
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
        if self._op in ("insert", "upsert"):
            inserted = []
            by_id = {r.get("id"): idx for idx, r in enumerate(rows) if r.get("id")}
            for idx, item in enumerate(self._payload):
                row = dict(item)
                row.setdefault("id", f"sb-{len(rows) + idx + 1}")
                row.setdefault("created_at", f"{row.get('expense_date', '2026-01-01')}T10:00:00Z")
                if self._op == "upsert" and row["id"] in by_id:
                    rows[by_id[row["id"]]] = row
                else:
                    by_id[row["id"]] = len(rows)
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


class _ToggleableRemote:
    """Wraps a real backend and raises NetworkError whenever online=False."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.mode = inner.mode
        self.online = True

    def _guard(self) -> None:
        if not self.online:
            raise backend.NetworkError("TypeError: Failed to fetch")

    async def get_user(self):
        self._guard()
        return await self._inner.get_user()

    async def sign_in(self, email: str, password: str):
        self._guard()
        return await self._inner.sign_in(email, password)

    async def sign_out(self):
        self._guard()
        return await self._inner.sign_out()

    async def get_profiles(self):
        self._guard()
        return await self._inner.get_profiles()

    async def update_base_currency(self, user_id: str, base_currency: str):
        self._guard()
        return await self._inner.update_base_currency(user_id, base_currency)

    async def get_balances(self, user_id: str):
        self._guard()
        return await self._inner.get_balances(user_id)

    async def get_all_tags(self):
        self._guard()
        return await self._inner.get_all_tags()

    async def list_initial_expenses(self, since_date: str, min_limit: int = 25):
        self._guard()
        return await self._inner.list_initial_expenses(since_date, min_limit=min_limit)

    async def list_expenses_in_range(self, date_from: str, date_to: str):
        self._guard()
        return await self._inner.list_expenses_in_range(date_from, date_to)

    async def has_expenses_before(self, before_date: str):
        self._guard()
        return await self._inner.has_expenses_before(before_date)

    async def query_analytics_expenses(
        self, selected_tags, tag_mode="and", date_from="", date_to=""
    ):
        self._guard()
        return await self._inner.query_analytics_expenses(
            selected_tags=selected_tags,
            tag_mode=tag_mode,
            date_from=date_from,
            date_to=date_to,
        )

    async def get_expense(self, expense_id: str):
        self._guard()
        return await self._inner.get_expense(expense_id)

    async def create_expenses(self, entries, created_by: str):
        self._guard()
        return await self._inner.create_expenses(entries, created_by=created_by)

    async def update_expense(self, expense_id: str, updates: dict):
        self._guard()
        return await self._inner.update_expense(expense_id, updates)

    async def delete_expense(self, expense_id: str):
        self._guard()
        return await self._inner.delete_expense(expense_id)


def test_offline_sync_backend_full_offline_crud_settlement_and_reconnect() -> None:
    u1 = config.LOCAL_MOCK_USERS[0]
    u2 = config.LOCAL_MOCK_USERS[1]
    fake_client = _FakeJsSupabaseClient([u1, u2], active_user_id=u1["id"])
    sb = backend.SupabaseBackend(client=fake_client)
    remote = _ToggleableRemote(sb)
    storage = MemoryStorage()

    sync_be = backend.OfflineSyncBackend(
        remote=remote,
        storage=storage,
        online_getter=lambda: remote.online,
    )

    # 1. Online boot + seed one synced expense
    user = asyncio.run(sync_be.get_user())
    assert user is not None and user.id == u1["id"]
    asyncio.run(sync_be.get_profiles())
    seeded = asyncio.run(
        sync_be.create_expenses(
            [
                {
                    "title": "Hotel",
                    "amount_cents": 20000,
                    "currency": "EUR",
                    "paid_by": u1["id"],
                    "split_mode": "equal",
                    "other_share_bps": 5000,
                    "owed_cents": 10000,
                    "expense_date": "2026-12-18",
                    "tags": ["travel"],
                    "is_settlement": False,
                }
            ],
            created_by=u1["id"],
        )
    )
    seeded_id = seeded[0]["id"]
    assert asyncio.run(sync_be.get_balances(u1["id"])) == [{"currency": "EUR", "net_cents": 10000}]
    assert len(asyncio.run(sync_be.list_initial_expenses("2026-12-01"))) == 1
    assert asyncio.run(sync_be.get_all_tags()) == ["travel"]

    # 2. Go offline and simulate cold restart (fresh OfflineSyncBackend reading same storage)
    remote.online = False
    cold_be = backend.OfflineSyncBackend(
        remote=remote,
        storage=storage,
        online_getter=lambda: remote.online,
    )
    offline_user = asyncio.run(cold_be.get_user())
    assert offline_user is not None and offline_user.id == u1["id"]
    assert len(asyncio.run(cold_be.get_profiles())) == 2
    assert asyncio.run(cold_be.get_balances(u1["id"])) == [{"currency": "EUR", "net_cents": 10000}]

    # 3. Create expense offline, edit it offline (coalesced), create & delete another offline
    created_off = asyncio.run(
        cold_be.create_expenses(
            [
                {
                    "title": "Mountain Hut",
                    "amount_cents": 14000,
                    "currency": "RON",
                    "paid_by": u1["id"],
                    "split_mode": "equal",
                    "other_share_bps": 5000,
                    "owed_cents": 7000,
                    "expense_date": "2026-12-19",
                    "tags": ["trip", "food"],
                    "is_settlement": False,
                }
            ],
            created_by=u1["id"],
        )
    )
    assert created_off[0].get("_pending") is True
    off_id = created_off[0]["id"]

    asyncio.run(
        cold_be.update_expense(
            off_id,
            {"title": "Mountain Hut Lunch", "amount_cents": 16000, "owed_cents": 8000},
        )
    )
    temp_off = asyncio.run(
        cold_be.create_expenses(
            [
                {
                    "title": "Accidental",
                    "amount_cents": 1000,
                    "currency": "RON",
                    "paid_by": u1["id"],
                    "split_mode": "equal",
                    "other_share_bps": 5000,
                    "owed_cents": 500,
                    "expense_date": "2026-12-19",
                    "tags": [],
                    "is_settlement": False,
                }
            ],
            created_by=u1["id"],
        )
    )
    asyncio.run(cold_be.delete_expense(temp_off[0]["id"]))
    assert cold_be.pending_count() == 1

    # 4. Edit previously synced expense offline + settle RON offline
    asyncio.run(
        cold_be.update_expense(
            seeded_id, {"title": "Hotel Updated", "amount_cents": 18000, "owed_cents": 9000}
        )
    )
    bal_before_settle = asyncio.run(cold_be.get_balances(u1["id"]))
    assert bal_before_settle == [
        {"currency": "EUR", "net_cents": 9000},
        {"currency": "RON", "net_cents": 8000},
    ]

    import core

    settle_entries = core.build_settlement_entries(
        balances=bal_before_settle,
        selected_currencies=["RON"],
        me_id=u1["id"],
        partner_id=u2["id"],
        now_iso_minute="2026-12-19T14:00",
        expense_date="2026-12-19",
    )
    asyncio.run(cold_be.create_expenses(settle_entries, created_by=u1["id"]))
    assert cold_be.pending_count() == 3
    assert asyncio.run(cold_be.get_balances(u1["id"])) == [{"currency": "EUR", "net_cents": 9000}]
    assert "food" in asyncio.run(cold_be.get_all_tags())

    # Offline analytics works and excludes settlements by default
    trip_rows = asyncio.run(cold_be.query_analytics_expenses(["trip"], tag_mode="and"))
    assert len(trip_rows) == 1 and trip_rows[0]["title"] == "Mountain Hut Lunch"

    # 5. Reconnect and flush outbox
    remote.online = True
    flush_res = asyncio.run(cold_be.flush_outbox())
    assert flush_res["flushed"] == 3
    assert flush_res["remaining"] == 0
    assert flush_res["error"] is None
    assert cold_be.pending_count() == 0

    # Verify authoritative remote Supabase state matches to the cent (zero duplicates)
    assert asyncio.run(sb.get_balances(u1["id"])) == [{"currency": "EUR", "net_cents": 9000}]
    all_remote = asyncio.run(sb.list_initial_expenses("2026-01-01", min_limit=50))
    assert len(all_remote) == 3
    assert sorted(r["title"] for r in all_remote) == [
        "Hotel Updated",
        "Mountain Hut Lunch",
        "settle-2026-12-19T14:00",
    ]


def test_offline_sync_handles_idempotent_retry_and_partner_delete() -> None:
    u1 = config.LOCAL_MOCK_USERS[0]
    u2 = config.LOCAL_MOCK_USERS[1]
    fake_client = _FakeJsSupabaseClient([u1, u2], active_user_id=u1["id"])
    sb = backend.SupabaseBackend(client=fake_client)
    remote = _ToggleableRemote(sb)
    storage = MemoryStorage()
    sync_be = backend.OfflineSyncBackend(
        remote=remote, storage=storage, online_getter=lambda: remote.online
    )

    asyncio.run(sync_be.get_user())
    seeded = asyncio.run(
        sync_be.create_expenses(
            [
                {
                    "title": "Shared Bill",
                    "amount_cents": 5000,
                    "currency": "EUR",
                    "paid_by": u1["id"],
                    "split_mode": "equal",
                    "other_share_bps": 5000,
                    "owed_cents": 2500,
                    "expense_date": "2026-12-18",
                    "tags": [],
                    "is_settlement": False,
                }
            ],
            created_by=u1["id"],
        )
    )
    seeded_id = seeded[0]["id"]

    # Go offline, edit seeded expense, while partner deletes it remotely
    remote.online = False
    asyncio.run(sync_be.update_expense(seeded_id, {"title": "Edited Offline"}))
    asyncio.run(sb.delete_expense(seeded_id))

    # Reconnect: stale update drops cleanly instead of deadlocking the queue
    remote.online = True
    res = asyncio.run(sync_be.flush_outbox())
    assert res["remaining"] == 0 and res["error"] is None

    # Idempotent upsert: sending the same client UUID twice never duplicates
    dup_id = backend.generate_uuid4()
    entry = {
        "id": dup_id,
        "title": "Idempotent Lunch",
        "amount_cents": 3000,
        "currency": "EUR",
        "paid_by": u1["id"],
        "split_mode": "equal",
        "other_share_bps": 5000,
        "owed_cents": 1500,
        "expense_date": "2026-12-19",
        "tags": [],
        "is_settlement": False,
    }
    asyncio.run(sb.create_expenses([entry], created_by=u1["id"]))
    asyncio.run(sb.create_expenses([entry], created_by=u1["id"]))
    rows = asyncio.run(sb.list_initial_expenses("2026-01-01", min_limit=50))
    assert len(rows) == 1 and rows[0]["id"] == dup_id


def test_ios_false_online_fast_fail_and_expired_jwt_offline_recovery() -> None:
    u1 = config.LOCAL_MOCK_USERS[0]
    u2 = config.LOCAL_MOCK_USERS[1]
    fake_client = _FakeJsSupabaseClient([u1, u2], active_user_id=u1["id"])
    sb = backend.SupabaseBackend(client=fake_client)
    remote = _ToggleableRemote(sb)
    storage = MemoryStorage()

    # Browser claims navigator.onLine=True even when network is dead (iOS WKWebView cold start)
    sync_be = backend.OfflineSyncBackend(
        remote=remote, storage=storage, online_getter=lambda: True
    )
    assert asyncio.run(sync_be.get_user()) is not None
    assert len(asyncio.run(sync_be.get_profiles())) == 2

    # Now kill actual network while online_getter still returns True, and count remote attempts
    calls = {"count": 0}
    orig_guard = remote._guard

    def _counting_guard() -> None:
        calls["count"] += 1
        orig_guard()

    remote._guard = _counting_guard  # type: ignore[method-assign]
    remote.online = False

    # First call trips the circuit breaker; remaining startup calls skip network immediately
    assert len(asyncio.run(sync_be.get_profiles())) == 2
    assert calls["count"] == 1
    asyncio.run(sync_be.get_balances(u1["id"]))
    asyncio.run(sync_be.get_all_tags())
    asyncio.run(sync_be.list_initial_expenses("2026-12-01"))
    asyncio.run(sync_be.has_expenses_before("2026-12-01"))
    assert calls["count"] == 1

    # Simulate GoTrue returning session=None when offline with persisted sb-<ref>-auth-token
    remote.online = True
    sync_be.reset_reachability()
    fake_client.auth._signed_in = False
    storage.setItem("sb-hwtnzpdsaqccahidazgc-auth-token", '{"refresh_token":"still-valid"}')
    recovered = asyncio.run(sync_be.get_user())
    assert recovered is not None and recovered.id == u1["id"]
