import asyncio

import backend


class MemoryStorage:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    def getItem(self, key: str) -> str | None:
        return self._data.get(key)

    def setItem(self, key: str, value: str) -> None:
        self._data[key] = value

    def removeItem(self, key: str) -> None:
        self._data.pop(key, None)


def test_local_backend_defaults_and_persists_user() -> None:
    storage = MemoryStorage()
    local = backend.LocalBackend(storage=storage)

    user = asyncio.run(local.get_user())
    assert user is not None
    assert user.id == "local-user-1"
    assert user.email == "user1@local.dev"

    switched = local.switch_user("local-user-2")
    assert switched.id == "local-user-2"
    assert switched.email == "user2@local.dev"

    # Re-instantiating reads the persisted user
    local2 = backend.LocalBackend(storage=storage)
    persisted = asyncio.run(local2.get_user())
    assert persisted is not None
    assert persisted.id == "local-user-2"


def test_local_backend_sign_out_resets_to_default_user() -> None:
    storage = MemoryStorage()
    local = backend.LocalBackend(storage=storage)
    local.switch_user("local-user-2")

    asyncio.run(local.sign_out())
    user = asyncio.run(local.get_user())
    assert user is not None
    assert user.id == "local-user-1"
