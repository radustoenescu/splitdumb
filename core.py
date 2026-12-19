"""Pure Python domain logic shared between browser MicroPython and local pytest.

Avoids CPython-only stdlib modules (decimal, uuid, dataclasses, datetime.fromisoformat)
so every function executes identically under MicroPython and CPython 3.12.
"""

SETTLEMENT_TAG = "settlement"
SPLIT_MODES = ("equal", "full", "custom")
_ALLOWED_TAG_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789_@-")
_DAYS_IN_MONTH = (0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
_MONTH_SHORT = (
    "",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_MONTH_LONG = (
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def greet(name: str) -> str:
    """Return a greeting for the given name."""
    cleaned = name.strip() or "World"
    return f"Hello, {cleaned}! Running plain Python in your browser."


def next_count(current: int) -> int:
    """Return the incremented click count."""
    return current + 1


# ---------------------------------------------------------------------------
# Money (exact integer cents)
# ---------------------------------------------------------------------------
def parse_amount_cents(raw: str) -> int:
    """Parse a decimal money string (e.g. '12.50' or '12,5') into positive integer cents."""
    text = raw.strip().replace(",", ".")
    if not text:
        raise ValueError("Amount is required.")
    if text.startswith("-"):
        raise ValueError("Amount must be positive.")
    if text.startswith("+"):
        text = text[1:]
    parts = text.split(".")
    if len(parts) > 2:
        raise ValueError("Invalid amount format.")
    whole_str = parts[0] or "0"
    frac_str = parts[1] if len(parts) == 2 else ""
    if not whole_str.isdigit() or (frac_str and not frac_str.isdigit()):
        raise ValueError("Amount must be a number.")
    if len(frac_str) > 2:
        raise ValueError("Amount can have at most 2 decimal places.")
    frac_padded = (frac_str + "00")[:2] if frac_str else "00"
    cents = int(whole_str) * 100 + int(frac_padded)
    if cents <= 0:
        raise ValueError("Amount must be greater than zero.")
    return cents


def format_cents(cents: int, signed: bool = False) -> str:
    """Format integer cents as a 2-decimal string (e.g. 5000 -> '50.00')."""
    abs_cents = abs(cents)
    whole = abs_cents // 100
    frac = abs_cents % 100
    prefix = ""
    if cents < 0:
        prefix = "-"
    elif signed and cents > 0:
        prefix = "+"
    return f"{prefix}{whole}.{frac:02d}"


def format_money(cents: int, currency: str, signed: bool = False) -> str:
    """Format cents with its 3-letter currency code."""
    return f"{format_cents(cents, signed=signed)} {currency.upper()}"


# ---------------------------------------------------------------------------
# Split math (basis points 0..10000)
# ---------------------------------------------------------------------------
def parse_percent_to_bps(raw: str) -> int:
    """Parse a percentage string ('0'..'100', up to 2 decimals) into basis points (0..10000)."""
    text = raw.strip().replace(",", ".")
    if not text:
        raise ValueError("Percentage is required.")
    if text.startswith("-"):
        raise ValueError("Percentage must be between 0 and 100.")
    parts = text.split(".")
    if len(parts) > 2:
        raise ValueError("Invalid percentage format.")
    whole_str = parts[0] or "0"
    frac_str = parts[1] if len(parts) == 2 else ""
    if not whole_str.isdigit() or (frac_str and not frac_str.isdigit()):
        raise ValueError("Percentage must be a number.")
    if len(frac_str) > 2:
        raise ValueError("Percentage can have at most 2 decimal places.")
    frac_padded = (frac_str + "00")[:2] if frac_str else "00"
    bps = int(whole_str) * 100 + int(frac_padded)
    if bps < 0 or bps > 10000:
        raise ValueError("Percentage must be between 0 and 100.")
    return bps


def bps_to_percent_str(bps: int) -> str:
    """Format basis points as a clean percentage string (e.g. 5000 -> '50', 3333 -> '33.33')."""
    whole = bps // 100
    frac = bps % 100
    if frac == 0:
        return str(whole)
    return f"{whole}.{frac:02d}".rstrip("0")


def compute_owed_cents(
    amount_cents: int, split_mode: str, other_share_bps: int = 5000
) -> tuple[int, int]:
    """Return (effective_bps, owed_cents) rounded once to exact integer cents."""
    if amount_cents <= 0:
        raise ValueError("Amount must be greater than zero.")
    if split_mode == "equal":
        bps = 5000
    elif split_mode == "full":
        bps = 10000
    elif split_mode == "custom":
        if other_share_bps < 0 or other_share_bps > 10000:
            raise ValueError("Share must be between 0% and 100%.")
        bps = other_share_bps
    else:
        raise ValueError(f"Unsupported split mode: {split_mode}")
    owed = (amount_cents * bps + 5000) // 10000
    return bps, owed


# ---------------------------------------------------------------------------
# Tags
# ---------------------------------------------------------------------------
def normalize_tag(raw: str) -> str:
    """Normalize and validate a single tag (lowercase alphanumeric plus -, _, @)."""
    tag = raw.strip().lower()
    if not tag:
        raise ValueError("Tag cannot be empty.")
    for ch in tag:
        if ch not in _ALLOWED_TAG_CHARS:
            raise ValueError(
                f"Invalid tag '{raw}': use letters, digits, '-', '_', or '@' (no spaces)."
            )
    return tag


def parse_tag_input(text: str) -> list[str]:
    """Split user tag input on commas and whitespace."""
    tokens: list[str] = []
    for part in text.replace(",", " ").split():
        cleaned = part.strip()
        if cleaned:
            tokens.append(cleaned)
    return tokens


def normalize_tags(raw_tags: list[str], is_settlement: bool = False) -> list[str]:
    """Validate, lowercase, deduplicate tags and enforce reserved 'settlement' rules."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_tags:
        tag = normalize_tag(raw)
        if not is_settlement and tag == SETTLEMENT_TAG:
            raise ValueError("The 'settlement' tag is reserved for settlements.")
        if tag not in seen:
            seen.add(tag)
            result.append(tag)
    if is_settlement and SETTLEMENT_TAG not in seen:
        result.insert(0, SETTLEMENT_TAG)
    return result


# ---------------------------------------------------------------------------
# Balances & Settlements (mirrors SQL get_balances())
# ---------------------------------------------------------------------------
def user_impact_cents(expense: dict, user_id: str) -> int:
    """Signed balance delta for user_id (+owed if user paid, -owed otherwise)."""
    owed = int(expense["owed_cents"])
    return owed if expense["paid_by"] == user_id else -owed


def user_share_cents(expense: dict, user_id: str) -> int:
    """User's own share of an expense's cost."""
    amount = int(expense["amount_cents"])
    owed = int(expense["owed_cents"])
    return (amount - owed) if expense["paid_by"] == user_id else owed


def compute_balances(expenses: list[dict], user_id: str) -> list[dict]:
    """Compute exact per-currency net balances for user_id (non-zero only)."""
    totals: dict[str, int] = {}
    for exp in expenses:
        ccy = str(exp["currency"]).upper()
        totals[ccy] = totals.get(ccy, 0) + user_impact_cents(exp, user_id)
    return [
        {"currency": ccy, "net_cents": net}
        for ccy, net in sorted(totals.items())
        if net != 0
    ]


def build_settlement_entries(
    balances: list[dict],
    selected_currencies: list[str],
    me_id: str,
    partner_id: str,
    now_iso_minute: str,
    expense_date: str,
) -> list[dict]:
    """Build settlement expense payloads for the selected non-zero currency balances."""
    selected = {c.upper() for c in selected_currencies}
    entries: list[dict] = []
    for item in balances:
        ccy = str(item["currency"]).upper()
        net = int(item["net_cents"])
        if ccy not in selected or net == 0:
            continue
        # Debtor pays creditor: if my balance < 0, I pay partner; if > 0, partner pays me.
        payer_id = me_id if net < 0 else partner_id
        amount = abs(net)
        entries.append(
            {
                "title": f"settle-{now_iso_minute}",
                "amount_cents": amount,
                "currency": ccy,
                "paid_by": payer_id,
                "split_mode": "full",
                "other_share_bps": 10000,
                "owed_cents": amount,
                "expense_date": expense_date,
                "tags": [SETTLEMENT_TAG],
                "is_settlement": True,
            }
        )
    return entries


# ---------------------------------------------------------------------------
# Analytics filtering & aggregation
# ---------------------------------------------------------------------------
def filter_expenses_for_analytics(
    expenses: list[dict],
    selected_tags: list[str],
    tag_mode: str = "and",
    date_from: str = "",
    date_to: str = "",
) -> list[dict]:
    """Filter expenses by tag(s) (AND/OR) and date range; excludes settlements by default."""
    norm_selected = [normalize_tag(t) for t in selected_tags if t.strip()]
    include_settlements = SETTLEMENT_TAG in norm_selected
    mode = tag_mode.lower()
    if mode not in ("and", "or"):
        raise ValueError("tag_mode must be 'and' or 'or'.")

    result: list[dict] = []
    for exp in expenses:
        tags = list(exp.get("tags") or [])
        is_settle = bool(exp.get("is_settlement")) or (SETTLEMENT_TAG in tags)
        if is_settle and not include_settlements:
            continue
        exp_date = str(exp.get("expense_date") or "")
        if date_from and exp_date < date_from:
            continue
        if date_to and exp_date > date_to:
            continue
        if norm_selected:
            tag_set = set(tags)
            if mode == "and" and not all(t in tag_set for t in norm_selected):
                continue
            if mode == "or" and not any(t in tag_set for t in norm_selected):
                continue
        result.append(exp)
    return result


def summarize_analytics(expenses: list[dict], user_id: str) -> list[dict]:
    """Summarize total spend and user's share grouped by currency."""
    grouped: dict[str, dict] = {}
    for exp in expenses:
        ccy = str(exp["currency"]).upper()
        entry = grouped.get(ccy)
        if entry is None:
            entry = {"currency": ccy, "total_cents": 0, "your_share_cents": 0, "count": 0}
            grouped[ccy] = entry
        entry["total_cents"] += int(exp["amount_cents"])
        entry["your_share_cents"] += user_share_cents(exp, user_id)
        entry["count"] += 1
    return [grouped[ccy] for ccy in sorted(grouped.keys())]


# ---------------------------------------------------------------------------
# FX conversion helpers (rates_from_base: 1 base_currency = rate * other_currency)
# ---------------------------------------------------------------------------
def convert_cents(
    cents: int,
    from_currency: str,
    base_currency: str,
    rates_from_base: dict[str, float],
) -> int | None:
    """Convert cents from from_currency into base_currency using base->other rates."""
    src = from_currency.upper()
    dst = base_currency.upper()
    if src == dst:
        return cents
    rate = rates_from_base.get(src)
    if rate is None or rate <= 0:
        return None
    return round(cents / rate)


def consolidate_amounts(
    items: list[tuple[str, int]],
    base_currency: str,
    rates_from_base: dict[str, float],
) -> tuple[int, list[str]]:
    """Sum (currency, cents) pairs into base_currency; return (total_cents, missing_currencies)."""
    total = 0
    missing: list[str] = []
    for ccy, cents in items:
        converted = convert_cents(cents, ccy, base_currency, rates_from_base)
        if converted is None:
            code = ccy.upper()
            if code not in missing:
                missing.append(code)
        else:
            total += converted
    return total, missing


# ---------------------------------------------------------------------------
# Calendar date helpers (pure Python, YYYY-MM-DD)
# ---------------------------------------------------------------------------
def is_leap_year(year: int) -> bool:
    return (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0)


def days_in_month(year: int, month: int) -> int:
    if month == 2 and is_leap_year(year):
        return 29
    return _DAYS_IN_MONTH[month]


def parse_iso_date(date_str: str) -> tuple[int, int, int]:
    parts = date_str.strip().split("-")
    if len(parts) != 3:
        raise ValueError(f"Invalid date: {date_str}")
    year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
    if month < 1 or month > 12 or day < 1 or day > days_in_month(year, month):
        raise ValueError(f"Invalid date: {date_str}")
    return year, month, day


def format_iso_date(year: int, month: int, day: int) -> str:
    return f"{year:04d}-{month:02d}-{day:02d}"


def add_months_ym(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return total // 12, (total % 12) + 1


def month_bounds(year: int, month: int) -> tuple[str, str]:
    last_day = days_in_month(year, month)
    return format_iso_date(year, month, 1), format_iso_date(year, month, last_day)


def subtract_days_iso(date_str: str, days: int) -> str:
    year, month, day = parse_iso_date(date_str)
    remaining = days
    while remaining > 0:
        if day > remaining:
            day -= remaining
            remaining = 0
        else:
            remaining -= day
            year, month = add_months_ym(year, month, -1)
            day = days_in_month(year, month)
    return format_iso_date(year, month, day)


def format_date_parts(date_str: str) -> tuple[str, str, str]:
    """Return ('19', 'Dec', 'December 2026') for an ISO YYYY-MM-DD date."""
    year, month, day = parse_iso_date(date_str)
    return f"{day:02d}", _MONTH_SHORT[month], f"{_MONTH_LONG[month]} {year}"


def format_relative_day(date_str: str, today_iso: str) -> str:
    """Return 'Today', 'Yesterday', '19 Dec', or '19 Dec 2025'."""
    cleaned = date_str.strip()
    today = today_iso.strip()
    if cleaned == today:
        return "Today"
    if cleaned == subtract_days_iso(today, 1):
        return "Yesterday"
    year, month, day = parse_iso_date(cleaned)
    ty, _, _ = parse_iso_date(today)
    if year == ty:
        return f"{day} {_MONTH_SHORT[month]}"
    return f"{day} {_MONTH_SHORT[month]} {year}"


def extract_initials(label: str) -> str:
    """Extract 1-2 uppercase initials from a display name or email address."""
    cleaned = label.strip()
    if not cleaned or cleaned == "—":
        return "?"
    if "@" in cleaned and " " not in cleaned:
        cleaned = cleaned.split("@", 1)[0].replace(".", " ").replace("_", " ").replace("-", " ")
    letters: list[str] = []
    for part in cleaned.split():
        if part.startswith("(") and part.endswith(")"):
            continue
        token = part.strip("()[]{}.,-_")
        if token:
            letters.append(token[0].upper())
    if not letters:
        return cleaned[0].upper()
    if len(letters) == 1:
        return letters[0]
    return letters[0] + letters[1]


# ---------------------------------------------------------------------------
# Foreground Auto-Refresh Cooldown Helper (pure Python, MicroPython-safe)
# ---------------------------------------------------------------------------
AUTO_REFRESH_COOLDOWN_MS = 1500


def should_auto_refresh(
    now_ms: int,
    last_sync_ms: int,
    cooldown_ms: int = AUTO_REFRESH_COOLDOWN_MS,
) -> bool:
    """Return True when enough time has elapsed since the previous data sync."""
    if last_sync_ms <= 0:
        return True
    return (now_ms - last_sync_ms) >= cooldown_ms
