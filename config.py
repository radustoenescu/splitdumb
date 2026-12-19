"""Application configuration and backend mode resolution.

Pure Python (no browser or CPython-only stdlib imports) so it runs in both
browser MicroPython and local pytest.
"""

SUPABASE_URL = "https://hwtnzpdsaqccahidazgc.supabase.co"
SUPABASE_PUBLISHABLE_KEY = "sb_publishable_ECdl1wDgk_kaNzJ40TczvQ_2tvMCgd3"

LOCAL_HOSTS = ("localhost", "127.0.0.1")

DEFAULT_BASE_CURRENCY = "EUR"
DEFAULT_EXPENSE_CURRENCY = "RON"
COMMON_CURRENCIES = ("EUR", "RON", "USD", "GBP", "CHF", "PLN", "HUF", "CAD", "AUD", "JPY")

LOCAL_MOCK_USERS = (
    {
        "id": "00000000-0000-0000-0000-000000000001",
        "email": "user1@local.dev",
        "display_name": "Radu (Local)",
        "base_currency": "EUR",
    },
    {
        "id": "00000000-0000-0000-0000-000000000002",
        "email": "user2@local.dev",
        "display_name": "Partner (Local)",
        "base_currency": "EUR",
    },
)


def parse_query_params(search: str) -> dict[str, str]:
    """Parse a URL query string (e.g. '?mode=local&a=1') without urllib."""
    params: dict[str, str] = {}
    cleaned = search.lstrip("?")
    if not cleaned:
        return params
    for part in cleaned.split("&"):
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
            params[key.strip()] = value.strip()
        else:
            params[part.strip()] = ""
    return params


def resolve_mode(hostname: str, search: str) -> str:
    """Resolve active backend mode: 'supabase' (default) or 'local' (localhost opt-in only)."""
    params = parse_query_params(search)
    requested = params.get("mode", "").lower()
    if requested == "local" and hostname.lower() in LOCAL_HOSTS:
        return "local"
    return "supabase"
