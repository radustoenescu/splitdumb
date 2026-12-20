"""Backend adapters for authentication, expense data operations, and offline sync.

Provides a single async interface with:
- SupabaseBackend: real Supabase Auth + Postgres tables & SQL RPCs (default).
- LocalBackend: unauthenticated local dev mode backed by localStorage (localhost only).
- OfflineSyncBackend: wraps a remote backend with a localStorage read cache and FIFO
  mutation outbox so expenses, settlements, edits, and deletes work offline and sync
  idempotently once connectivity returns.
"""

import json
import os
import time

import config
import core

_NETWORK_TIMEOUT_MS = 4000
_UNREACHABLE_COOLDOWN_MS = 8000
_MAX_CACHED_EXPENSES = 1000
_NETWORK_ERROR_MARKERS = (
    "failed to fetch",
    "load failed",
    "networkerror",
    "network request failed",
    "network connection was lost",
    "appears to be offline",
    "network timeout",
    "timed out",
    "err_internet_disconnected",
    "err_name_not_resolved",
    "err_connection",
    "err_network",
    "fetch failed",
    "aborterror",
)
_TRANSIENT_HTTP_STATUSES = (0, 502, 503, 504, 520, 521, 522, 523, 524)


class AuthError(Exception):
    """Raised when an authentication call fails."""


class BackendError(Exception):
    """Raised when a data operation fails."""


class NetworkError(BackendError):
    """Raised when the remote database/auth endpoint is unreachable or times out."""


class ExpenseNotFoundError(BackendError):
    """Raised when an update targets an expense row that no longer exists."""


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


def _win():
    """Return a real Window JsProxy (pyscript.window is the raw js global module)."""
    from pyscript import document, window

    dv = getattr(document, "defaultView", None)
    return window if _is_nullish(dv) else dv


def _looks_like_network_error(message: str) -> bool:
    lower = message.lower()
    return any(marker in lower for marker in _NETWORK_ERROR_MARKERS)


def _is_browser_online() -> bool:
    try:
        nav = getattr(_win(), "navigator", None)
        if _is_nullish(nav):
            return True
        online = getattr(nav, "onLine", None)
        if _is_nullish(online):
            return True
        return bool(online)
    except Exception:
        return True


def _raise_if_error(response, err_cls=BackendError) -> None:
    if _is_nullish(response):
        return
    err = getattr(response, "error", None)
    if _is_nullish(err):
        return
    msg = str(getattr(err, "message", None) or err)
    err_name = str(getattr(err, "name", "") or "")
    raw_status = getattr(response, "status", None)
    status = None
    if not _is_nullish(raw_status):
        try:
            status = int(raw_status)
        except Exception:
            status = None

    if (
        err_name == "AuthRetryableFetchError"
        or (status is not None and status in _TRANSIENT_HTTP_STATUSES)
        or _looks_like_network_error(msg)
        or not _is_browser_online()
    ):
        raise NetworkError(msg)
    raise err_cls(msg)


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


async def _await_js(awaitable, timeout_ms: int = _NETWORK_TIMEOUT_MS):
    """Resolve native JS Promises & PostgREST Thenables with a network timeout."""
    try:
        from pyscript import window
    except ImportError:
        return await awaitable

    try:
        race_fn = getattr(window, "_sdRaceTimeout", None)
        if timeout_ms > 0 and not _is_nullish(race_fn):
            return await race_fn(awaitable, timeout_ms)
        return await window.Promise.resolve(awaitable)
    except Exception as exc:
        if _looks_like_network_error(str(exc)) or not _is_browser_online():
            raise NetworkError(str(exc)) from exc
        raise


def generate_uuid4() -> str:
    """Generate a lowercase RFC 4122 UUID v4 (browser crypto.randomUUID with Python fallback)."""
    try:
        from pyscript import window

        uuid_fn = getattr(window, "_sdUuid4", None)
        if not _is_nullish(uuid_fn):
            val = str(uuid_fn()).lower()
            if len(val) == 36:
                return val
    except Exception:
        pass
    try:
        raw = os.urandom(16)
    except Exception:
        import random

        raw = bytes(random.getrandbits(8) for _ in range(16))
    return core.format_uuid4_from_bytes(raw)


def _now_ms() -> int:
    try:
        from pyscript import window

        return int(window.Date.now())
    except Exception:
        return int(time.time() * 1000)


def _now_utc_iso(fallback_date: str = "2026-01-01") -> str:
    try:
        from pyscript import window

        return str(window.Date.new().toISOString())
    except Exception:
        return f"{fallback_date}T12:00:00Z"


def _now_local_minute() -> str:
    try:
        from pyscript import window

        js_date = window.Date.new()
        y = int(js_date.getFullYear())
        m = int(js_date.getMonth()) + 1
        d = int(js_date.getDate())
        hh = int(js_date.getHours())
        mm = int(js_date.getMinutes())
        return f"{y:04d}-{m:02d}-{d:02d}T{hh:02d}:{mm:02d}"
    except Exception:
        return ""


def _sort_expenses_desc(expenses: list[dict]) -> list[dict]:
    return sorted(
        expenses,
        key=lambda e: (str(e.get("expense_date") or ""), str(e.get("created_at") or "")),
        reverse=True,
    )


def _strip_internal_fields(row: dict) -> dict:
    return {k: v for k, v in row.items() if not str(k).startswith("_")}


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
            row = _strip_internal_fields(entry)
            row["created_by"] = created_by
            payload.append(row)
        resp = await _await_js(
            self._table("expenses")
            .upsert(_py_to_js(payload), _py_to_js({"onConflict": "id"}))
            .select("*")
        )
        _raise_if_error(resp)
        return _js_to_py(resp.data) or []

    async def update_expense(self, expense_id: str, updates: dict) -> dict:
        clean = _strip_internal_fields(updates)
        resp = await _await_js(
            self._table("expenses")
            .update(_py_to_js(clean))
            .eq("id", expense_id)
            .select("*")
        )
        _raise_if_error(resp)
        rows = _js_to_py(resp.data) or []
        if not rows:
            raise ExpenseNotFoundError("Expense not found or update was not permitted.")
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
        by_id = {str(r["id"]): idx for idx, r in enumerate(all_rows)}
        created: list[dict] = []
        for entry in entries:
            clean = _strip_internal_fields(entry)
            exp_id = str(clean.get("id") or self._next_id())
            ts = str(clean.get("created_at") or f"{clean['expense_date']}T00:00:{exp_id[-6:]}")
            row = dict(clean)
            row["id"] = exp_id
            row["created_by"] = created_by
            row["created_at"] = ts
            row["updated_at"] = str(clean.get("updated_at") or ts)
            if exp_id in by_id:
                all_rows[by_id[exp_id]] = row
            else:
                by_id[exp_id] = len(all_rows)
                all_rows.append(row)
            created.append(row)
        self._save_expenses(all_rows)
        return created

    async def update_expense(self, expense_id: str, updates: dict) -> dict:
        clean = _strip_internal_fields(updates)
        all_rows = self._load_expenses()
        for idx, exp in enumerate(all_rows):
            if exp.get("id") == expense_id:
                updated = dict(exp)
                updated.update(clean)
                all_rows[idx] = updated
                self._save_expenses(all_rows)
                return updated
        raise ExpenseNotFoundError("Expense not found.")

    async def delete_expense(self, expense_id: str) -> None:
        all_rows = [e for e in self._load_expenses() if e.get("id") != expense_id]
        self._save_expenses(all_rows)


class OfflineSyncBackend:
    """Wraps a remote backend with a localStorage read cache and FIFO mutation outbox."""

    def __init__(
        self,
        remote,
        storage=None,
        online_getter=None,
        uuid_factory=None,
    ) -> None:
        if storage is None:
            from pyscript import window

            storage = window.localStorage
        self._remote = remote
        self._storage = storage
        self._online_getter = online_getter
        self._uuid_factory = uuid_factory or generate_uuid4
        self.mode = remote.mode
        self._active_user: User | None = None
        self._remote_reachable: bool = True
        self._unreachable_until_ms: int = 0
        self._last_observed_online: bool = True
        self._using_cache: bool = False
        self._last_sync_error: str | None = None

    @property
    def mock_users(self):
        return getattr(self._remote, "mock_users", [])

    def switch_user(self, user_id: str) -> User:
        user = self._remote.switch_user(user_id)
        self._active_user = user
        return user

    # -- Storage & Connectivity Helpers -------------------------------------
    def _is_online(self) -> bool:
        if self._online_getter is not None:
            cur = bool(self._online_getter())
        else:
            cur = _is_browser_online()
        if cur and not self._last_observed_online:
            self._unreachable_until_ms = 0
            self._remote_reachable = True
        self._last_observed_online = cur
        return cur

    def reset_reachability(self) -> None:
        """Clear transient fast-fail circuit breaker before a reconnect or manual refresh."""
        self._unreachable_until_ms = 0
        if self._is_online():
            self._remote_reachable = True

    def _mark_unreachable(self) -> None:
        self._remote_reachable = False
        self._unreachable_until_ms = _now_ms() + _UNREACHABLE_COOLDOWN_MS

    def _mark_reachable(self) -> None:
        self._remote_reachable = True
        self._unreachable_until_ms = 0
        self._using_cache = False

    def _should_try_remote(self) -> bool:
        if not self._is_online():
            return False
        return _now_ms() >= self._unreachable_until_ms

    def _has_persisted_supabase_token(self) -> bool:
        if self.mode != "supabase":
            return False
        # Derive project ref from SUPABASE_URL (https://<ref>.supabase.co)
        host = config.SUPABASE_URL.split("//")[-1]
        ref = host.split(".")[0]
        raw = self._storage.getItem(f"sb-{ref}-auth-token")
        return not _is_nullish(raw) and str(raw).strip() not in ("", "null", "undefined")

    def _auth_user_key(self) -> str:
        return f"splitdumb_auth_user_{self.mode}"

    def _cache_key(self, user_id: str | None = None) -> str:
        uid = user_id or (self._active_user.id if self._active_user else "anon")
        return f"splitdumb_cache_v1_{self.mode}_{uid}"

    def _outbox_key(self, user_id: str | None = None) -> str:
        uid = user_id or (self._active_user.id if self._active_user else "anon")
        return f"splitdumb_outbox_v1_{self.mode}_{uid}"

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

    def _load_cache(self, user_id: str | None = None) -> dict:
        data = self._get_json(self._cache_key(user_id), None)
        if not isinstance(data, dict):
            return {
                "profiles": [],
                "server_balances": [],
                "server_tags": [],
                "expenses": [],
                "has_full_history": False,
                "last_synced_at": "",
            }
        data.setdefault("profiles", [])
        data.setdefault("server_balances", [])
        data.setdefault("server_tags", [])
        data.setdefault("expenses", [])
        data.setdefault("has_full_history", False)
        data.setdefault("last_synced_at", "")
        return data

    def _save_cache(self, cache: dict, user_id: str | None = None) -> None:
        expenses = _sort_expenses_desc(cache.get("expenses") or [])
        if len(expenses) > _MAX_CACHED_EXPENSES:
            expenses = expenses[:_MAX_CACHED_EXPENSES]
        cache["expenses"] = expenses
        self._set_json(self._cache_key(user_id), cache)

    def _load_outbox(self, user_id: str | None = None) -> list[dict]:
        data = self._get_json(self._outbox_key(user_id), [])
        return list(data) if isinstance(data, list) else []

    def _save_outbox(self, outbox: list[dict], user_id: str | None = None) -> None:
        self._set_json(self._outbox_key(user_id), outbox)

    def _save_auth_user(self, user: User | None) -> None:
        if user is None:
            self._storage.removeItem(self._auth_user_key())
        else:
            self._set_json(self._auth_user_key(), {"id": user.id, "email": user.email})

    def _load_auth_user(self) -> User | None:
        raw = self._get_json(self._auth_user_key(), None)
        if isinstance(raw, dict) and raw.get("id"):
            return User(str(raw["id"]), str(raw.get("email") or ""))
        return None

    def _find_cached_server_expense(self, expense_id: str) -> dict | None:
        cache = self._load_cache()
        for row in cache["expenses"]:
            if str(row.get("id")) == str(expense_id):
                return dict(row)
        return None

    def _merge_server_rows(
        self,
        rows: list[dict],
        replace_since: str | None = None,
        replace_until: str | None = None,
        replace_all: bool = False,
    ) -> None:
        cache = self._load_cache()
        if replace_all:
            kept: dict[str, dict] = {}
            cache["has_full_history"] = True
        else:
            kept = {}
            for existing in cache["expenses"]:
                edate = str(existing.get("expense_date") or "")
                in_window = True
                if replace_since is not None and edate < replace_since:
                    in_window = False
                if replace_until is not None and edate > replace_until:
                    in_window = False
                if replace_since is None and replace_until is None:
                    in_window = False
                if not in_window:
                    kept[str(existing["id"])] = existing
        for row in rows:
            clean = _strip_internal_fields(row)
            kept[str(clean["id"])] = clean
        cache["expenses"] = list(kept.values())
        cache["last_synced_at"] = _now_local_minute() or cache.get("last_synced_at", "")
        self._save_cache(cache)

    def _remove_cached_server_expense(self, expense_id: str) -> None:
        cache = self._load_cache()
        cache["expenses"] = [
            e for e in cache["expenses"] if str(e.get("id")) != str(expense_id)
        ]
        self._save_cache(cache)

    def _effective_expenses(self) -> list[dict]:
        cache = self._load_cache()
        outbox = self._load_outbox()
        return core.apply_outbox_to_expenses(cache["expenses"], outbox)

    # -- Sync Status & Outbox Replay ----------------------------------------
    def pending_count(self) -> int:
        return len(self._load_outbox())

    def has_pending_changes(self) -> bool:
        return self.pending_count() > 0

    def get_sync_status(self) -> dict:
        browser_online = self._is_online()
        online = bool(browser_online and self._remote_reachable)
        cache = self._load_cache()
        return {
            "online": online,
            "browser_online": browser_online,
            "pending_count": self.pending_count(),
            "using_cache": self._using_cache,
            "last_synced_at": str(cache.get("last_synced_at") or ""),
            "last_error": self._last_sync_error,
        }

    async def flush_outbox(self) -> dict:
        self.reset_reachability()
        outbox = self._load_outbox()
        if not self._is_online():
            self._mark_unreachable()
            return {
                "flushed": 0,
                "remaining": len(outbox),
                "online": False,
                "error": None,
            }
        if not outbox:
            self._last_sync_error = None
            return {"flushed": 0, "remaining": 0, "online": True, "error": None}

        # Ensure Supabase refreshes an expired access JWT before replaying writes
        if self.mode == "supabase":
            try:
                user = await self._remote.get_user()
                if user is not None:
                    self._active_user = user
                    self._save_auth_user(user)
            except NetworkError:
                self._mark_unreachable()
                return {
                    "flushed": 0,
                    "remaining": len(outbox),
                    "online": False,
                    "error": None,
                }
            except Exception as exc:
                self._last_sync_error = str(exc)
                return {
                    "flushed": 0,
                    "remaining": len(outbox),
                    "online": True,
                    "error": str(exc),
                }

        flushed = 0
        while outbox:
            op = outbox[0]
            kind = op.get("op")
            try:
                if kind == "upsert":
                    row = _strip_internal_fields(op["row"])
                    created_by = str(
                        row.get("created_by")
                        or (self._active_user.id if self._active_user else "")
                    )
                    created = await self._remote.create_expenses([row], created_by=created_by)
                    if created:
                        self._merge_server_rows(created)
                elif kind == "update":
                    eid = str(op["expense_id"])
                    try:
                        updated = await self._remote.update_expense(eid, op.get("updates") or {})
                        self._merge_server_rows([updated])
                    except ExpenseNotFoundError:
                        # Row was already deleted remotely while we were offline
                        self._remove_cached_server_expense(eid)
                elif kind == "delete":
                    eid = str(op["expense_id"])
                    await self._remote.delete_expense(eid)
                    self._remove_cached_server_expense(eid)
                elif kind == "base_currency":
                    await self._remote.update_base_currency(
                        str(op["user_id"]), str(op["base_currency"])
                    )
                outbox.pop(0)
                self._save_outbox(outbox)
                flushed += 1
                self._mark_reachable()
                self._last_sync_error = None
            except NetworkError:
                self._mark_unreachable()
                return {
                    "flushed": flushed,
                    "remaining": len(outbox),
                    "online": False,
                    "error": None,
                }
            except Exception as exc:
                self._last_sync_error = str(exc)
                return {
                    "flushed": flushed,
                    "remaining": len(outbox),
                    "online": True,
                    "error": str(exc),
                }

        return {"flushed": flushed, "remaining": 0, "online": True, "error": None}

    # -- Auth ----------------------------------------------------------------
    async def get_user(self) -> User | None:
        if self.mode == "local":
            user = await self._remote.get_user()
            self._active_user = user
            self._remote_reachable = self._is_online()
            self._using_cache = not self._remote_reachable
            return user

        if not self._should_try_remote():
            self._remote_reachable = False
            cached = self._load_auth_user()
            if cached is not None:
                self._active_user = cached
                self._using_cache = True
            return cached

        try:
            user = await self._remote.get_user()
            if user is not None:
                self._mark_reachable()
                self._active_user = user
                self._save_auth_user(user)
                return user
            # If GoTrue returned null while a token still exists in localStorage (e.g.
            # expired JWT refresh failed silently offline), preserve cached user offline.
            cached = self._load_auth_user()
            if cached is not None and (
                not self._is_online() or self._has_persisted_supabase_token()
            ):
                self._mark_unreachable()
                self._active_user = cached
                self._using_cache = True
                return cached
            self._mark_reachable()
            self._active_user = None
            self._save_auth_user(None)
            return None
        except NetworkError:
            self._mark_unreachable()
            cached = self._load_auth_user()
            if cached is not None:
                self._active_user = cached
                self._using_cache = True
                return cached
            raise

    async def sign_in(self, email: str, password: str) -> User:
        if self.mode == "supabase" and not self._is_online():
            raise AuthError("You appear to be offline. Connect to the internet to sign in.")
        user = await self._remote.sign_in(email, password)
        self._active_user = user
        self._mark_reachable()
        self._save_auth_user(user)
        return user

    async def sign_out(self) -> None:
        uid = self._active_user.id if self._active_user else None
        if uid:
            self._storage.removeItem(self._cache_key(uid))
            self._storage.removeItem(self._outbox_key(uid))
        self._save_auth_user(None)
        self._active_user = None
        self._last_sync_error = None
        try:
            await self._remote.sign_out()
        except NetworkError:
            pass

    # -- Profiles ------------------------------------------------------------
    async def get_profiles(self) -> list[dict]:
        if self._should_try_remote():
            try:
                profiles = await self._remote.get_profiles()
                self._mark_reachable()
                cache = self._load_cache()
                cache["profiles"] = profiles
                self._save_cache(cache)
                return self._apply_profile_outbox(profiles)
            except NetworkError:
                self._mark_unreachable()

        self._using_cache = True
        cache = self._load_cache()
        return self._apply_profile_outbox(cache["profiles"])

    def _apply_profile_outbox(self, profiles: list[dict]) -> list[dict]:
        outbox = self._load_outbox()
        result = [dict(p) for p in profiles]
        for op in outbox:
            if op.get("op") == "base_currency":
                for prof in result:
                    if str(prof.get("id")) == str(op.get("user_id")):
                        prof["base_currency"] = str(op["base_currency"]).upper()
        return result

    async def update_base_currency(self, user_id: str, base_currency: str) -> None:
        ccy = base_currency.upper()
        cache = self._load_cache()
        for prof in cache["profiles"]:
            if str(prof.get("id")) == str(user_id):
                prof["base_currency"] = ccy
        self._save_cache(cache)

        outbox = self._load_outbox()
        if not self._should_try_remote() or outbox:
            outbox = core.coalesce_outbox_base_currency(outbox, user_id, ccy)
            self._save_outbox(outbox)
            if self._should_try_remote():
                await self.flush_outbox()
            else:
                self._remote_reachable = False
            return

        try:
            await self._remote.update_base_currency(user_id, ccy)
            self._mark_reachable()
        except NetworkError:
            self._mark_unreachable()
            outbox = core.coalesce_outbox_base_currency(outbox, user_id, ccy)
            self._save_outbox(outbox)

    # -- Balances & Tags -----------------------------------------------------
    async def get_balances(self, user_id: str) -> list[dict]:
        outbox = self._load_outbox()
        if self._should_try_remote():
            try:
                server_balances = await self._remote.get_balances(user_id)
                self._mark_reachable()
                cache = self._load_cache()
                cache["server_balances"] = server_balances
                self._save_cache(cache)
                return core.compute_effective_balances(server_balances, outbox, user_id)
            except NetworkError:
                self._mark_unreachable()

        self._using_cache = True
        cache = self._load_cache()
        return core.compute_effective_balances(cache["server_balances"], outbox, user_id)

    async def get_all_tags(self) -> list[str]:
        if self._should_try_remote():
            try:
                server_tags = await self._remote.get_all_tags()
                self._mark_reachable()
                cache = self._load_cache()
                cache["server_tags"] = server_tags
                self._save_cache(cache)
                return core.compute_effective_tags(server_tags, self._effective_expenses())
            except NetworkError:
                self._mark_unreachable()

        self._using_cache = True
        cache = self._load_cache()
        return core.compute_effective_tags(cache["server_tags"], self._effective_expenses())

    # -- Expenses (Reads) ----------------------------------------------------
    async def list_initial_expenses(self, since_date: str, min_limit: int = 25) -> list[dict]:
        if self._should_try_remote():
            try:
                rows = await self._remote.list_initial_expenses(since_date, min_limit=min_limit)
                self._mark_reachable()
                if len(rows) < min_limit:
                    self._merge_server_rows(rows, replace_all=True)
                else:
                    oldest_returned = min(str(r.get("expense_date") or "") for r in rows)
                    eff_since = min(since_date, oldest_returned)
                    self._merge_server_rows(rows, replace_since=eff_since)
                return self._slice_initial(self._effective_expenses(), since_date, min_limit)
            except NetworkError:
                self._mark_unreachable()

        self._using_cache = True
        return self._slice_initial(self._effective_expenses(), since_date, min_limit)

    @staticmethod
    def _slice_initial(all_rows: list[dict], since_date: str, min_limit: int) -> list[dict]:
        recent = [e for e in all_rows if str(e.get("expense_date") or "") >= since_date]
        if len(recent) >= min_limit:
            return recent
        return all_rows[:min_limit]

    async def list_expenses_in_range(self, date_from: str, date_to: str) -> list[dict]:
        if self._should_try_remote():
            try:
                rows = await self._remote.list_expenses_in_range(date_from, date_to)
                self._mark_reachable()
                self._merge_server_rows(rows, replace_since=date_from, replace_until=date_to)
            except NetworkError:
                self._mark_unreachable()
                self._using_cache = True
        else:
            self._using_cache = True

        return [
            e
            for e in self._effective_expenses()
            if date_from <= str(e.get("expense_date") or "") <= date_to
        ]

    async def has_expenses_before(self, before_date: str) -> bool:
        if any(
            str(e.get("expense_date") or "") < before_date for e in self._effective_expenses()
        ):
            return True
        if self._should_try_remote():
            try:
                has_older = await self._remote.has_expenses_before(before_date)
                self._mark_reachable()
                return has_older
            except NetworkError:
                self._mark_unreachable()
        return False

    async def query_analytics_expenses(
        self,
        selected_tags: list[str],
        tag_mode: str = "and",
        date_from: str = "",
        date_to: str = "",
    ) -> list[dict]:
        outbox = self._load_outbox()
        if self._should_try_remote():
            try:
                rows = await self._remote.query_analytics_expenses(
                    selected_tags=selected_tags,
                    tag_mode=tag_mode,
                    date_from=date_from,
                    date_to=date_to,
                )
                self._mark_reachable()
                if rows:
                    self._merge_server_rows(rows)
                if not outbox:
                    return rows
                combined = core.apply_outbox_to_expenses(rows, outbox)
                return core.filter_expenses_for_analytics(
                    combined,
                    selected_tags=selected_tags,
                    tag_mode=tag_mode,
                    date_from=date_from,
                    date_to=date_to,
                )
            except NetworkError:
                self._mark_unreachable()

        self._using_cache = True
        return core.filter_expenses_for_analytics(
            self._effective_expenses(),
            selected_tags=selected_tags,
            tag_mode=tag_mode,
            date_from=date_from,
            date_to=date_to,
        )

    async def get_expense(self, expense_id: str) -> dict | None:
        # Pending local mutations always take precedence over stale server reads
        eid = str(expense_id)
        for exp in self._effective_expenses():
            if str(exp.get("id")) == eid and exp.get("_pending"):
                return exp

        if self._should_try_remote():
            try:
                row = await self._remote.get_expense(eid)
                self._mark_reachable()
                if row is not None:
                    self._merge_server_rows([row])
                    return row
                self._remove_cached_server_expense(eid)
                return None
            except NetworkError:
                self._mark_unreachable()

        self._using_cache = True
        for exp in self._effective_expenses():
            if str(exp.get("id")) == eid:
                return exp
        return None

    # -- Expenses (Writes with Offline Queue) --------------------------------
    async def create_expenses(self, entries: list[dict], created_by: str) -> list[dict]:
        prepared: list[dict] = []
        for entry in entries:
            row = _strip_internal_fields(entry)
            exp_id = str(row.get("id") or self._uuid_factory())
            ts = str(row.get("created_at") or _now_utc_iso(str(row.get("expense_date") or "")))
            row["id"] = exp_id
            row["created_by"] = created_by
            row["created_at"] = ts
            row["updated_at"] = str(row.get("updated_at") or ts)
            prepared.append(row)

        outbox = self._load_outbox()
        if not self._should_try_remote() or outbox:
            for row in prepared:
                outbox = core.coalesce_outbox_upsert(outbox, row)
            self._save_outbox(outbox)
            if self._should_try_remote():
                await self.flush_outbox()
            else:
                self._remote_reachable = False
            pending_ids = {str(op.get("expense_id")) for op in self._load_outbox()}
            return [
                (dict(r, _pending=True) if str(r["id"]) in pending_ids else dict(r))
                for r in prepared
            ]

        try:
            created = await self._remote.create_expenses(prepared, created_by=created_by)
            self._mark_reachable()
            if created:
                self._merge_server_rows(created)
            return created
        except NetworkError:
            self._mark_unreachable()
            for row in prepared:
                outbox = core.coalesce_outbox_upsert(outbox, row)
            self._save_outbox(outbox)
            return [dict(r, _pending=True) for r in prepared]

    async def update_expense(self, expense_id: str, updates: dict) -> dict:
        eid = str(expense_id)
        clean = _strip_internal_fields(updates)
        base_row = self._find_cached_server_expense(eid)
        outbox = self._load_outbox()

        if not self._should_try_remote() or outbox:
            outbox = core.coalesce_outbox_update(outbox, eid, clean, base_row=base_row)
            self._save_outbox(outbox)
            if self._should_try_remote():
                await self.flush_outbox()
            else:
                self._remote_reachable = False
            for exp in self._effective_expenses():
                if str(exp.get("id")) == eid:
                    return exp
            merged = dict(base_row or {})
            merged.update(clean)
            merged["id"] = eid
            merged["_pending"] = True
            return merged

        try:
            updated = await self._remote.update_expense(eid, clean)
            self._mark_reachable()
            self._merge_server_rows([updated])
            return updated
        except NetworkError:
            self._mark_unreachable()
            outbox = core.coalesce_outbox_update(outbox, eid, clean, base_row=base_row)
            self._save_outbox(outbox)
            merged = dict(base_row or {})
            merged.update(clean)
            merged["id"] = eid
            merged["_pending"] = True
            return merged

    async def delete_expense(self, expense_id: str) -> None:
        eid = str(expense_id)
        base_row = self._find_cached_server_expense(eid)
        outbox = self._load_outbox()

        if not self._should_try_remote() or outbox:
            outbox = core.coalesce_outbox_delete(outbox, eid, base_row=base_row)
            self._save_outbox(outbox)
            if self._should_try_remote():
                await self.flush_outbox()
            else:
                self._remote_reachable = False
            return

        try:
            await self._remote.delete_expense(eid)
            self._mark_reachable()
            self._remove_cached_server_expense(eid)
        except NetworkError:
            self._mark_unreachable()
            outbox = core.coalesce_outbox_delete(outbox, eid, base_row=base_row)
            self._save_outbox(outbox)


def create_backend(hostname: str, search: str):
    """Factory that instantiates the active backend wrapped with offline cache & sync."""
    mode = config.resolve_mode(hostname, search)
    if mode == "local":
        return OfflineSyncBackend(LocalBackend())
    return OfflineSyncBackend(SupabaseBackend())
