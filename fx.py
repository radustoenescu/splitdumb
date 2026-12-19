"""Browser FX rate fetcher backed by Frankfurter (ECB daily rates) + localStorage cache."""

import json

_API_BASE = "https://api.frankfurter.dev/v1/latest"
_CACHE_PREFIX = "splitdumb_fx_cache_"


def _cache_key(base_currency: str) -> str:
    return f"{_CACHE_PREFIX}{base_currency.upper()}"


async def get_rates(
    base_currency: str, today_iso: str, storage=None
) -> tuple[dict[str, float], str]:
    """Return (rates_dict, date_label) where 1 base_currency = rate * other_currency.

    Uses today's localStorage cache when fresh, fetches Frankfurter otherwise,
    and falls back gracefully to stale cached rates or an empty dict if offline.
    """
    base = base_currency.upper()
    if storage is None:
        from pyscript import window

        storage = window.localStorage

    cached_rates: dict[str, float] = {}
    cached_date = ""
    raw_cache = storage.getItem(_cache_key(base))
    if raw_cache is not None and (
        not isinstance(raw_cache, str) or raw_cache not in ("", "null", "undefined")
    ):
        raw_str = str(raw_cache)
        if raw_str not in ("", "null", "undefined"):
            try:
                payload = json.loads(raw_str)
                cached_rates = {
                    k.upper(): float(v) for k, v in payload.get("rates", {}).items()
                }
                cached_date = str(payload.get("date", ""))
                if payload.get("fetched_on") == today_iso and cached_rates:
                    return cached_rates, cached_date
            except Exception:
                cached_rates = {}

    try:
        from pyscript import fetch

        resp = await fetch(f"{_API_BASE}?base={base}")
        if resp.ok:
            raw_text = await resp.text()
            data = json.loads(str(raw_text))
            rates = {str(k).upper(): float(v) for k, v in data.get("rates", {}).items()}
            rate_date = str(data.get("date", today_iso))
            storage.setItem(
                _cache_key(base),
                json.dumps({"fetched_on": today_iso, "date": rate_date, "rates": rates}),
            )
            return rates, rate_date
    except Exception:
        pass

    return cached_rates, cached_date
