"""Backend adapters for authentication and expense data operations.

Provides a single async interface with two interchangeable implementations:
- SupabaseBackend: real Supabase Auth + Postgres tables & SQL RPCs (default).
- LocalBackend: unauthenticated local dev mode backed by localStorage (localhost only).
"""

import json

import config
import core


class AuthError(Exception):
    """Raised when an authentication call fails."""


class BackendError(Exception):
    """Raised when a data operation fails."""


class User:
    """Minimal authenticated user representation."""

    def __init__(self, user_id: str, email: str) -> None:
        self.id = user_id
        self.email = email


def _is_nullish(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value in ("null", "undefined")
    try:
        from pyscript import ffi

        return bool(ffi.is_none(value))
    except Exception:
        return False


def _raise_if_error(response, err_cls=BackendError) -> None:
    if _is_nullish(response):
        return
    err = getattr(response, "error", None)
    if not _is_nullish(err):
        msg = getattr(err, "message", None) or str(err)
        raise err_cls(str(msg))


def _js_to_py(js_val):
    if _is_nullish(js_val):
        return None
    try:
        from pyscript import window

        serialized = window.JSON.stringify(js_val)
        if _is_nullish(serialized):
            return None
        s = str(serialized)
        if s in ("undefined", "null", ""):
            return None
        return json.loads(s)
    except ImportError:
        return json.loads(json.dumps(js_val))


def _py_to_js(py_val):
    try:
        from pyscript import window

        return window.JSON.parse(json.dumps(py_val))
    except ImportError:
        return json.loads(json.dumps(py_val))


async def _await_js(awaitable):
    """Resolve both native JS Promises and custom JS Thenables (e.g. PostgrestBuilder)."""
    try:
        from pyscript import window

        return await window.Promise.resolve(awaitable)
    except ImportError:
        return await awaitable


def _sort_expenses_desc(expenses: list[dict]) -> list[dict]:
    return sorted(
        expenses,
        key=lambda e: (str(e.get("expense_date") or ""), str(e.get("created_at") or "")),
        reverse=True,
    )


class SupabaseBackend:
    """Production backend using @supabase/supabase-js v2 via PyScript's JS bridge."""

    mode = "supabase"

    def __init__(
        self,
        url: str = config.SUPABASE_URL,
        key: str = config.SUPABASE_PUBLISHABLE_KEY,
        client=None,
    ):
        if client is None:
            from pyscript import window

            client = window.supabase.createClient(url, key)
        self._client = client

    def _table(self, name: str):
        # @supabase/supabase-js uses client.from(table); MicroPython JsProxy does not
        # map trailing-underscore .from_ -> .from like Pyodide does.
        return getattr(self._client, "from")(name)

    # -- Auth ----------------------------------------------------------------
    async def get_user(self) -> User | None:
        response = await _await_js(self._client.auth.getSession())
        _raise_if_error(response, AuthError)
        session = response.data.session
        if _is_nullish(session) or _is_nullish(session.user):
            return None
        return User(str(session.user.id), str(session.user.email))

    async def sign_in(self, email: str, password: str) -> User:
        credentials = _py_to_js({"email": email.strip(), "password": password})
        response = await _await_js(self._client.auth.signInWithPassword(credentials))
        _raise_if_error(response, AuthError)
        user = response.data.user
        if _is_nullish(user):
            raise AuthError("Sign-in succeeded but no user was returned.")
        return User(str(user.id), str(user.email))

    async def sign_out(self) -> None:
        response = await _await_js(self._client.auth.signOut())
        _raise_if_error(response, AuthError)

    # -- Profiles ------------------------------------------------------------
    async def get_profiles(self) -> list[dict]:
        resp = await _await_js(self._table("profiles").select("*").order("display_name"))
        _raise_if_error(resp)
        return _js_to_py(resp.data) or []

    async def update_base_currency(self, user_id: str, base_currency: str) -> None:
        payload = _py_to_js({"base_currency": base_currency.upper()})
        resp = await _await_js(self._table("profiles").update(payload).eq("id", user_id))
        _raise_if_error(resp)

    # -- Balances & Tags (SQL RPCs) ------------------------------------------
    async def get_balances(self, user_id: str) -> list[dict]:
        resp = await _await_js(self._client.rpc("get_balances"))
        _raise_if_error(resp)
        rows = _js_to_py(resp.data) or []
        return [
            {"currency": str(r["currency"]).upper(), "net_cents": int(r["net_cents"])}
            for r in rows
            if int(r["net_cents"]) != 0
        ]

    async def get_all_tags(self) -> list[str]:
        resp = await _await_js(self._client.rpc("get_all_tags"))
        _raise_if_error(resp)
        rows = _js_to_py(resp.data) or []
        return [str(r["tag"]) for r in rows if r.get("tag")]

    # -- Expenses ------------------------------------------------------------
    async def list_initial_expenses(self, since_date: str, min_limit: int = 25) -> list[dict]:
        q_recent = (
            self._table("expenses")
            .select("*")
            .gte("expense_date", since_date)
            .order("expense_date", _py_to_js({"ascending": False}))
            .order("created_at", _py_to_js({"ascending": False}))
        )
        resp_recent = await _await_js(q_recent)
        _raise_if_error(resp_recent)
        recent_rows = _js_to_py(resp_recent.data) or []
        if len(recent_rows) >= min_limit:
            return recent_rows

        q_min = (
            self._table("expenses")
            .select("*")
            .order("expense_date", _py_to_js({"ascending": False}))
            .order("created_at", _py_to_js({"ascending": False}))
            .limit(min_limit)
        )
        resp_min = await _await_js(q_min)
        _raise_if_error(resp_min)
        return _js_to_py(resp_min.data) or []

    async def list_expenses_in_range(self, date_from: str, date_to: str) -> list[dict]:
        q = (
            self._table("expenses")
            .select("*")
            .gte("expense_date", date_from)
            .lte("expense_date", date_to)
            .order("expense_date", _py_to_js({"ascending": False}))
            .order("created_at", _py_to_js({"ascending": False}))
        )
        resp = await _await_js(q)
        _raise_if_error(resp)
        return _js_to_py(resp.data) or []

    async def has_expenses_before(self, before_date: str) -> bool:
        q = (
            self._table("expenses")
            .select("id")
            .lt("expense_date", before_date)
            .limit(1)
        )
        resp = await _await_js(q)
        _raise_if_error(resp)
        rows = _js_to_py(resp.data) or []
        return len(rows) > 0

    async def query_analytics_expenses(
        self,
        selected_tags: list[str],
        tag_mode: str = "and",
        date_from: str = "",
        date_to: str = "",
    ) -> list[dict]:
        norm_tags = [core.normalize_tag(t) for t in selected_tags if t.strip()]
        q = self._table("expenses").select("*")
        if core.SETTLEMENT_TAG not in norm_tags:
            q = q.eq("is_settlement", False)
        if date_from:
            q = q.gte("expense_date", date_from)
        if date_to:
            q = q.lte("expense_date", date_to)
        if norm_tags:
            if tag_mode.lower() == "or":
                q = q.overlaps("tags", _py_to_js(norm_tags))
            else:
                q = q.contains("tags", _py_to_js(norm_tags))
        q = q.order("expense_date", _py_to_js({"ascending": False})).order(
            "created_at", _py_to_js({"ascending": False})
        )
        resp = await _await_js(q)
        _raise_if_error(resp)
        return _js_to_py(resp.data) or []

    async def get_expense(self, expense_id: str) -> dict | None:
        resp = await _await_js(
            self._table("expenses").select("*").eq("id", expense_id).limit(1)
        )
        _raise_if_error(resp)
        rows = _js_to_py(resp.data) or []
        return rows[0] if rows else None

    async def create_expenses(self, entries: list[dict], created_by: str) -> list[dict]:
        payload = []
        for entry in entries:
            row = dict(entry)
            row["created_by"] = created_by
            payload.append(row)
        resp = await _await_js(self._table("expenses").insert(_py_to_js(payload)).select("*"))
        _raise_if_error(resp)
        return _js_to_py(resp.data) or []

    async def update_expense(self, expense_id: str, updates: dict) -> dict:
        resp = await _await_js(
            self._table("expenses")
            .update(_py_to_js(updates))
            .eq("id", expense_id)
            .select("*")
        )
        _raise_if_error(resp)
        rows = _js_to_py(resp.data) or []
        if not rows:
            raise BackendError("Expense not found or update was not permitted.")
        return rows[0]

    async def delete_expense(self, expense_id: str) -> None:
        resp = await _await_js(self._table("expenses").delete().eq("id", expense_id))
        _raise_if_error(resp)


class LocalBackend:
    """Unauthenticated local dev backend stored in browser localStorage."""

    mode = "local"
    _USER_KEY = "splitdumb_local_user_id"
    _PROFILES_KEY = "splitdumb_local_profiles"
    _EXPENSES_KEY = "splitdumb_local_expenses"
    _SEQ_KEY = "splitdumb_local_seq"

    def __init__(self, storage=None) -> None:
        if storage is None:
            from pyscript import window

            storage = window.localStorage
        self._storage = storage
        self.mock_users = [User(u["id"], u["email"]) for u in config.LOCAL_MOCK_USERS]
        self._ensure_seeded_profiles()

    def _get_json(self, key: str, default):
        raw = self._storage.getItem(key)
        if _is_nullish(raw) or str(raw) == "":
            return default
        try:
            return json.loads(str(raw))
        except Exception:
            return default

    def _set_json(self, key: str, value) -> None:
        self._storage.setItem(key, json.dumps(value))

    def _ensure_seeded_profiles(self) -> None:
        profiles = self._get_json(self._PROFILES_KEY, None)
        if not profiles:
            self._set_json(self._PROFILES_KEY, [dict(u) for u in config.LOCAL_MOCK_USERS])

    def _next_id(self) -> str:
        seq = int(self._get_json(self._SEQ_KEY, 0)) + 1
        self._set_json(self._SEQ_KEY, seq)
        return f"local-exp-{seq:06d}"

    def _find_user(self, user_id: str | None) -> User:
        for user in self.mock_users:
            if user.id == user_id:
                return user
        return self.mock_users[0]

    # -- Auth ----------------------------------------------------------------
    async def get_user(self) -> User | None:
        stored_id = self._storage.getItem(self._USER_KEY)
        if _is_nullish(stored_id):
            user = self.mock_users[0]
            self._storage.setItem(self._USER_KEY, user.id)
            return user
        return self._find_user(str(stored_id))

    async def sign_in(self, email: str, password: str) -> User:
        for user in self.mock_users:
            if user.email == email.strip():
                self._storage.setItem(self._USER_KEY, user.id)
                return user
        return await self.get_user()

    async def sign_out(self) -> None:
        self._storage.removeItem(self._USER_KEY)

    def switch_user(self, user_id: str) -> User:
        user = self._find_user(user_id)
        self._storage.setItem(self._USER_KEY, user.id)
        return user

    # -- Profiles ------------------------------------------------------------
    async def get_profiles(self) -> list[dict]:
        self._ensure_seeded_profiles()
        return self._get_json(self._PROFILES_KEY, [])

    async def update_base_currency(self, user_id: str, base_currency: str) -> None:
        profiles = await self.get_profiles()
        for prof in profiles:
            if prof["id"] == user_id:
                prof["base_currency"] = base_currency.upper()
        self._set_json(self._PROFILES_KEY, profiles)

    # -- Balances & Tags -----------------------------------------------------
    def _load_expenses(self) -> list[dict]:
        return _sort_expenses_desc(self._get_json(self._EXPENSES_KEY, []))

    def _save_expenses(self, expenses: list[dict]) -> None:
        self._set_json(self._EXPENSES_KEY, expenses)

    async def get_balances(self, user_id: str) -> list[dict]:
        return core.compute_balances(self._load_expenses(), user_id)

    async def get_all_tags(self) -> list[str]:
        tags: set[str] = set()
        for exp in self._load_expenses():
            for tag in exp.get("tags") or []:
                tags.add(str(tag))
        return sorted(tags)

    # -- Expenses ------------------------------------------------------------
    async def list_initial_expenses(self, since_date: str, min_limit: int = 25) -> list[dict]:
        all_rows = self._load_expenses()
        recent = [e for e in all_rows if str(e.get("expense_date") or "") >= since_date]
        if len(recent) >= min_limit:
            return recent
        return all_rows[:min_limit]

    async def list_expenses_in_range(self, date_from: str, date_to: str) -> list[dict]:
        return [
            e
            for e in self._load_expenses()
            if date_from <= str(e.get("expense_date") or "") <= date_to
        ]

    async def has_expenses_before(self, before_date: str) -> bool:
        return any(str(e.get("expense_date") or "") < before_date for e in self._load_expenses())

    async def query_analytics_expenses(
        self,
        selected_tags: list[str],
        tag_mode: str = "and",
        date_from: str = "",
        date_to: str = "",
    ) -> list[dict]:
        return core.filter_expenses_for_analytics(
            self._load_expenses(),
            selected_tags=selected_tags,
            tag_mode=tag_mode,
            date_from=date_from,
            date_to=date_to,
        )

    async def get_expense(self, expense_id: str) -> dict | None:
        for exp in self._load_expenses():
            if exp.get("id") == expense_id:
                return exp
        return None

    async def create_expenses(self, entries: list[dict], created_by: str) -> list[dict]:
        all_rows = self._load_expenses()
        created: list[dict] = []
        for entry in entries:
            exp_id = self._next_id()
            ts = f"{entry['expense_date']}T00:00:{exp_id[-6:]}"
            row = dict(entry)
            row["id"] = exp_id
            row["created_by"] = created_by
            row["created_at"] = ts
            row["updated_at"] = ts
            all_rows.append(row)
            created.append(row)
        self._save_expenses(all_rows)
        return created

    async def update_expense(self, expense_id: str, updates: dict) -> dict:
        all_rows = self._load_expenses()
        for idx, exp in enumerate(all_rows):
            if exp.get("id") == expense_id:
                updated = dict(exp)
                updated.update(updates)
                all_rows[idx] = updated
                self._save_expenses(all_rows)
                return updated
        raise BackendError("Expense not found.")

    async def delete_expense(self, expense_id: str) -> None:
        all_rows = [e for e in self._load_expenses() if e.get("id") != expense_id]
        self._save_expenses(all_rows)


def create_backend(hostname: str, search: str):
    """Factory that instantiates the active backend for the current host and URL."""
    mode = config.resolve_mode(hostname, search)
    if mode == "local":
        return LocalBackend()
    return SupabaseBackend()
