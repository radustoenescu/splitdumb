"""Backend adapters for authentication (and future data operations).

Provides a single interface with two implementations:
- SupabaseBackend: real Supabase Auth (persisted in localStorage, auto-refreshing JWT).
- LocalBackend: unauthenticated local dev mode backed by localStorage (localhost only).
"""

import config


class AuthError(Exception):
    """Raised when an authentication call fails."""


class User:
    """Minimal authenticated user representation."""

    def __init__(self, user_id: str, email: str) -> None:
        self.id = user_id
        self.email = email


def _is_nullish(value) -> bool:
    return value is None or str(value) in ("null", "undefined")


class SupabaseBackend:
    """Production backend using the Supabase JS v2 client via PyScript's JS bridge."""

    mode = "supabase"

    def __init__(self, url: str = config.SUPABASE_URL, key: str = config.SUPABASE_PUBLISHABLE_KEY):
        from pyscript import window

        self._client = window.supabase.createClient(url, key)

    async def get_user(self) -> User | None:
        response = await self._client.auth.getSession()
        if not _is_nullish(response.error):
            msg = getattr(response.error, "message", None) or str(response.error)
            raise AuthError(str(msg))
        session = response.data.session
        if _is_nullish(session) or _is_nullish(session.user):
            return None
        return User(str(session.user.id), str(session.user.email))

    async def sign_in(self, email: str, password: str) -> User:
        from pyscript.ffi import to_js

        credentials = to_js({"email": email.strip(), "password": password})
        response = await self._client.auth.signInWithPassword(credentials)
        if not _is_nullish(response.error):
            msg = getattr(response.error, "message", None) or str(response.error)
            raise AuthError(str(msg))
        user = response.data.user
        if _is_nullish(user):
            raise AuthError("Sign-in succeeded but no user was returned.")
        return User(str(user.id), str(user.email))

    async def sign_out(self) -> None:
        response = await self._client.auth.signOut()
        if not _is_nullish(response.error):
            msg = getattr(response.error, "message", None) or str(response.error)
            raise AuthError(str(msg))


class LocalBackend:
    """Unauthenticated local dev backend stored in browser localStorage."""

    mode = "local"
    _STORAGE_KEY = "splitdumb_local_user_id"

    def __init__(self, storage=None) -> None:
        if storage is None:
            from pyscript import window

            storage = window.localStorage
        self._storage = storage
        self.mock_users = [User(u["id"], u["email"]) for u in config.LOCAL_MOCK_USERS]

    def _find_user(self, user_id: str | None) -> User:
        for user in self.mock_users:
            if user.id == user_id:
                return user
        return self.mock_users[0]

    async def get_user(self) -> User | None:
        stored_id = self._storage.getItem(self._STORAGE_KEY)
        if _is_nullish(stored_id):
            user = self.mock_users[0]
            self._storage.setItem(self._STORAGE_KEY, user.id)
            return user
        return self._find_user(str(stored_id))

    async def sign_in(self, email: str, password: str) -> User:
        for user in self.mock_users:
            if user.email == email.strip():
                self._storage.setItem(self._STORAGE_KEY, user.id)
                return user
        return await self.get_user()

    async def sign_out(self) -> None:
        self._storage.removeItem(self._STORAGE_KEY)

    def switch_user(self, user_id: str) -> User:
        user = self._find_user(user_id)
        self._storage.setItem(self._STORAGE_KEY, user.id)
        return user


def create_backend(hostname: str, search: str):
    """Factory that instantiates the active backend for the current host and URL."""
    mode = config.resolve_mode(hostname, search)
    if mode == "local":
        return LocalBackend()
    return SupabaseBackend()
