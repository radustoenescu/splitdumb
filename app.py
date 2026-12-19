"""Browser UI controller running in PyScript (MicroPython)."""

import asyncio
import sys

from pyscript import document, when, window

import backend
import config
import core
import fx

# ---------------------------------------------------------------------------
# Application State
# ---------------------------------------------------------------------------
active_backend = None
current_user: backend.User | None = None
profiles_by_id: dict[str, dict] = {}
all_tags: list[str] = []
current_balances: list[dict] = []
fx_rates: dict[str, float] = {}
fx_date: str = ""
last_used_currency: str | None = None

# Feed & pagination state
feed_expenses: list[dict] = []
feed_oldest_date: str = ""
feed_next_month_ym: tuple[int, int] | None = None

# Add/Edit form state
editing_expense_id: str | None = None
editing_is_settlement: bool = False
form_tags: list[str] = []
return_screen: str = "expenses"

# Analytics state
analytics_selected_tags: list[str] = []


# ---------------------------------------------------------------------------
# DOM & Date Helpers
# ---------------------------------------------------------------------------
def _el(selector: str):
    return document.querySelector(selector)


def _closest(event, selector: str):
    target = getattr(event, "target", None)
    if backend._is_nullish(target):
        return None
    # On some browsers event.target can be a Text node (no .closest method)
    if not hasattr(target, "closest"):
        target = getattr(target, "parentElement", None)
        if backend._is_nullish(target) or not hasattr(target, "closest"):
            return None
    # Call target.closest(...) directly (detaching DOM methods throws Illegal invocation)
    found = target.closest(selector)
    return None if backend._is_nullish(found) else found


def _today_iso() -> str:
    js_date = window.Date.new()
    y = int(js_date.getFullYear())
    m = int(js_date.getMonth()) + 1
    d = int(js_date.getDate())
    return core.format_iso_date(y, m, d)


def _now_iso_minute() -> str:
    js_date = window.Date.new()
    y = int(js_date.getFullYear())
    m = int(js_date.getMonth()) + 1
    d = int(js_date.getDate())
    hh = int(js_date.getHours())
    mm = int(js_date.getMinutes())
    return f"{y:04d}-{m:02d}-{d:02d}T{hh:02d}:{mm:02d}"


def _my_profile() -> dict:
    if current_user and current_user.id in profiles_by_id:
        return profiles_by_id[current_user.id]
    return {
        "id": current_user.id if current_user else "",
        "email": current_user.email if current_user else "",
        "display_name": current_user.email.split("@")[0] if current_user else "Me",
        "base_currency": config.DEFAULT_BASE_CURRENCY,
    }


def _partner_profile() -> dict | None:
    if not current_user:
        return None
    for pid, prof in profiles_by_id.items():
        if pid != current_user.id:
            return prof
    return None


def _display_name(user_id: str) -> str:
    if current_user and user_id == current_user.id:
        return "You"
    prof = profiles_by_id.get(user_id)
    if prof:
        return str(prof.get("display_name") or prof.get("email") or "Partner")
    return "Partner"


def _base_currency() -> str:
    return str(_my_profile().get("base_currency") or config.DEFAULT_BASE_CURRENCY).upper()


def _default_expense_currency() -> str:
    if last_used_currency:
        return last_used_currency.upper()
    if feed_expenses:
        ccy = feed_expenses[0].get("currency")
        if ccy:
            return str(ccy).upper()
    return config.DEFAULT_EXPENSE_CURRENCY


def _show_top_view(view_id: str) -> None:
    for name in ("loading-view", "login-view", "app-view"):
        el = _el(f"#{name}")
        if name == view_id:
            el.removeAttribute("hidden")
        else:
            el.setAttribute("hidden", "")
    nav = _el("#app-nav")
    boot_wrap = _el("#boot-status-wrap")
    if view_id == "app-view":
        nav.removeAttribute("hidden")
        boot_wrap.setAttribute("hidden", "")
    else:
        nav.setAttribute("hidden", "")
        boot_wrap.removeAttribute("hidden")


def _show_screen(screen: str) -> None:
    screens = {
        "expenses": "expenses-screen",
        "form": "expense-form-screen",
        "analytics": "analytics-screen",
        "settings": "settings-screen",
    }
    for key, dom_id in screens.items():
        el = _el(f"#{dom_id}")
        if key == screen:
            el.removeAttribute("hidden")
        else:
            el.setAttribute("hidden", "")
    for tab in ("expenses", "analytics", "settings"):
        link = _el(f"#nav-{tab}")
        if tab == screen or (screen == "form" and tab == return_screen):
            link.classList.add("active")
        else:
            link.classList.remove("active")


def _set_app_error(message: str | None) -> None:
    el = _el("#app-error")
    if message:
        el.textContent = message
        el.removeAttribute("hidden")
    else:
        el.textContent = ""
        el.setAttribute("hidden", "")


def _set_login_error(message: str | None) -> None:
    el = _el("#login-error")
    if message:
        el.textContent = message
        el.removeAttribute("hidden")
    else:
        el.textContent = ""
        el.setAttribute("hidden", "")


def _populate_currency_select(select_el, selected: str) -> None:
    select_el.innerHTML = ""
    currencies = list(config.COMMON_CURRENCIES)
    sel = selected.upper()
    if sel and sel not in currencies:
        currencies.insert(0, sel)
    for ccy in currencies:
        opt = document.createElement("option")
        opt.value = ccy
        opt.textContent = ccy
        if ccy == sel:
            opt.selected = True
        select_el.appendChild(opt)


# ---------------------------------------------------------------------------
# Rendering: Expenses & Balances
# ---------------------------------------------------------------------------
def _render_balances() -> None:
    lines_el = _el("#balance-lines")
    cons_el = _el("#balance-consolidated")
    settle_btn = _el("#open-settle-btn")
    lines_el.innerHTML = ""

    if not current_balances:
        span = document.createElement("span")
        span.className = "amount-zero"
        span.textContent = "All settled up!"
        lines_el.appendChild(span)
        cons_el.setAttribute("hidden", "")
        settle_btn.disabled = True
        return

    settle_btn.disabled = _partner_profile() is None
    for item in current_balances:
        ccy = item["currency"]
        net = int(item["net_cents"])
        div = document.createElement("div")
        div.className = "balance-line " + ("amount-pos" if net > 0 else "amount-neg")
        if net > 0:
            div.textContent = f"You are owed {core.format_money(net, ccy)}"
        else:
            div.textContent = f"You owe {core.format_money(abs(net), ccy)}"
        lines_el.appendChild(div)

    base = _base_currency()
    needs_fx = len(current_balances) > 1 or any(b["currency"] != base for b in current_balances)
    if needs_fx:
        pairs = [(b["currency"], int(b["net_cents"])) for b in current_balances]
        total_base, missing = core.consolidate_amounts(pairs, base, fx_rates)
        if not missing:
            label = f"Approx. net: {core.format_money(total_base, base, signed=True)}"
            if fx_date:
                label += f" (ECB {fx_date})"
            cons_el.textContent = label
        else:
            missing_str = ", ".join(missing)
            cons_el.textContent = f"Consolidated {base} unavailable (missing FX: {missing_str})"
        cons_el.removeAttribute("hidden")
    else:
        cons_el.setAttribute("hidden", "")


def _build_expense_row_el(exp: dict):
    row = document.createElement("div")
    is_settle = bool(exp.get("is_settlement")) or (core.SETTLEMENT_TAG in (exp.get("tags") or []))
    row.className = "expense-row" + (" is-settlement" if is_settle else "")
    row.setAttribute("data-expense-id", str(exp["id"]))

    main = document.createElement("div")
    main.className = "expense-main"

    title = document.createElement("div")
    title.className = "expense-title"
    title.textContent = str(exp["title"])
    main.appendChild(title)

    meta = document.createElement("div")
    meta.className = "expense-meta"
    payer_name = _display_name(str(exp["paid_by"]))
    meta.textContent = f"{exp['expense_date']} · Paid by {payer_name}"
    main.appendChild(meta)

    tags = exp.get("tags") or []
    if tags:
        chips = document.createElement("div")
        chips.className = "chip-list"
        for tag in tags:
            chip = document.createElement("span")
            chip.className = "chip" + (" chip-settlement" if tag == core.SETTLEMENT_TAG else "")
            chip.textContent = f"#{tag}"
            chips.appendChild(chip)
        main.appendChild(chips)

    amounts = document.createElement("div")
    amounts.className = "expense-amounts"

    total = document.createElement("div")
    total.className = "expense-total"
    total.textContent = core.format_money(int(exp["amount_cents"]), str(exp["currency"]))
    amounts.appendChild(total)

    impact_cents = core.user_impact_cents(exp, current_user.id) if current_user else 0
    impact = document.createElement("div")
    if impact_cents > 0:
        impact.className = "expense-impact amount-pos"
        impact.textContent = core.format_money(impact_cents, str(exp["currency"]), signed=True)
    elif impact_cents < 0:
        impact.className = "expense-impact amount-neg"
        impact.textContent = core.format_money(impact_cents, str(exp["currency"]), signed=True)
    else:
        impact.className = "expense-impact amount-zero"
        impact.textContent = "personal"
    amounts.appendChild(impact)

    row.appendChild(main)
    row.appendChild(amounts)
    return row


def _render_expense_list(container_selector: str, expenses: list[dict], empty_msg: str) -> None:
    container = _el(container_selector)
    container.innerHTML = ""
    if not expenses:
        p = document.createElement("p")
        p.className = "muted-label"
        p.textContent = empty_msg
        container.appendChild(p)
        return
    for exp in expenses:
        container.appendChild(_build_expense_row_el(exp))


# ---------------------------------------------------------------------------
# Data Refresh & Pagination
# ---------------------------------------------------------------------------
async def _refresh_fx() -> None:
    global fx_rates, fx_date
    fx_rates, fx_date = await fx.get_rates(_base_currency(), _today_iso())


async def _refresh_home() -> None:
    global profiles_by_id, all_tags, current_balances
    global feed_expenses, feed_oldest_date, feed_next_month_ym

    _set_app_error(None)
    profiles = await active_backend.get_profiles()
    profiles_by_id = {str(p["id"]): p for p in profiles}

    await _refresh_fx()
    current_balances = await active_backend.get_balances(current_user.id)
    all_tags = await active_backend.get_all_tags()

    today = _today_iso()
    since_30d = core.subtract_days_iso(today, 30)
    feed_expenses = await active_backend.list_initial_expenses(since_30d, min_limit=25)

    if feed_expenses:
        feed_oldest_date = str(feed_expenses[-1]["expense_date"])
        y, m, _ = core.parse_iso_date(feed_oldest_date)
        feed_next_month_ym = (y, m)
    else:
        feed_oldest_date = since_30d
        y, m, _ = core.parse_iso_date(since_30d)
        feed_next_month_ym = core.add_months_ym(y, m, -1)

    _render_balances()
    _render_expense_list(
        "#expenses-list",
        feed_expenses,
        "No expenses yet. Tap '+ Add' to log your first expense.",
    )
    await _update_pagination_controls()
    _render_settings()


async def _update_pagination_controls() -> None:
    btn = _el("#load-older-btn")
    end_label = _el("#feed-end-label")
    if not feed_expenses:
        btn.setAttribute("hidden", "")
        end_label.setAttribute("hidden", "")
        return
    has_older = await active_backend.has_expenses_before(feed_oldest_date)
    if has_older:
        btn.removeAttribute("hidden")
        end_label.setAttribute("hidden", "")
    else:
        btn.setAttribute("hidden", "")
        end_label.removeAttribute("hidden")


async def _load_older_month() -> None:
    global feed_oldest_date, feed_next_month_ym
    if feed_next_month_ym is None:
        return
    btn = _el("#load-older-btn")
    btn.disabled = True
    btn.setAttribute("aria-busy", "true")
    try:
        existing_ids = {str(e["id"]) for e in feed_expenses}
        y, m = feed_next_month_ym
        loaded_any = False
        # Step back up to 12 empty months if there are older expenses
        for _ in range(12):
            month_start, month_end = core.month_bounds(y, m)
            batch = await active_backend.list_expenses_in_range(month_start, month_end)
            new_rows = [e for e in batch if str(e["id"]) not in existing_ids]
            for row in new_rows:
                feed_expenses.append(row)
                existing_ids.add(str(row["id"]))
            feed_oldest_date = (
                min(feed_oldest_date, month_start) if feed_oldest_date else month_start
            )
            y, m = core.add_months_ym(y, m, -1)
            feed_next_month_ym = (y, m)
            if new_rows:
                loaded_any = True
                break
            if not await active_backend.has_expenses_before(month_start):
                break
        if loaded_any:
            _render_expense_list("#expenses-list", feed_expenses, "")
        await _update_pagination_controls()
    except Exception as exc:
        _set_app_error(f"Could not load older expenses: {exc}")
    finally:
        btn.disabled = False
        btn.removeAttribute("aria-busy")


# ---------------------------------------------------------------------------
# Add / Edit Expense Screen
# ---------------------------------------------------------------------------
def _selected_split_mode() -> str:
    checked = document.querySelector('input[name="split_mode"]:checked')
    return str(checked.value) if not backend._is_nullish(checked) else "equal"


def _set_split_mode_radio(mode: str) -> None:
    radios = document.querySelectorAll('input[name="split_mode"]')
    for i in range(int(radios.length)):
        r = radios.item(i)
        r.checked = str(r.value) == mode


def _update_split_ui() -> None:
    mode = _selected_split_mode()
    custom_wrap = _el("#custom-pct-wrap")
    preview = _el("#split-preview")

    if mode == "custom" and not editing_is_settlement:
        custom_wrap.removeAttribute("hidden")
    else:
        custom_wrap.setAttribute("hidden", "")

    raw_amount = str(_el("#exp-amount").value)
    ccy = str(_el("#exp-currency").value or _base_currency())
    try:
        amount_cents = core.parse_amount_cents(raw_amount)
        bps = 5000
        if mode == "custom":
            bps = core.parse_percent_to_bps(str(_el("#exp-custom-pct").value))
        _, owed = core.compute_owed_cents(amount_cents, mode, bps)
        payer_id = str(_el("#exp-paid-by").value)
        payer_name = _display_name(payer_id)
        if owed == 0:
            preview.textContent = "Personal expense (0.00 balance impact)."
        else:
            preview.textContent = f"Other person owes {payer_name} {core.format_money(owed, ccy)}."
    except ValueError:
        preview.textContent = ""


def _render_form_tags() -> None:
    sel_el = _el("#form-tags-selected")
    sug_el = _el("#form-tags-suggestions")
    sel_el.innerHTML = ""
    sug_el.innerHTML = ""

    for tag in form_tags:
        chip = document.createElement("span")
        locked = editing_is_settlement and tag == core.SETTLEMENT_TAG
        chip.className = "chip" + (" chip-settlement" if tag == core.SETTLEMENT_TAG else "")
        chip.textContent = f"#{tag}"
        if not locked:
            rm = document.createElement("span")
            rm.className = "chip-remove"
            rm.setAttribute("data-remove-tag", tag)
            rm.textContent = "×"
            chip.appendChild(rm)
        sel_el.appendChild(chip)

    selected_set = set(form_tags)
    for tag in all_tags:
        if tag == core.SETTLEMENT_TAG or tag in selected_set:
            continue
        btn = document.createElement("button")
        btn.type = "button"
        btn.className = "chip-btn"
        btn.setAttribute("data-suggest-tag", tag)
        btn.textContent = f"+ #{tag}"
        sug_el.appendChild(btn)


def _populate_payer_select(selected_id: str) -> None:
    sel = _el("#exp-paid-by")
    sel.innerHTML = ""
    # Put current user first, partner second
    ordered = []
    if current_user and current_user.id in profiles_by_id:
        ordered.append(profiles_by_id[current_user.id])
    for pid, prof in profiles_by_id.items():
        if not current_user or pid != current_user.id:
            ordered.append(prof)
    for prof in ordered:
        opt = document.createElement("option")
        opt.value = str(prof["id"])
        label = str(prof.get("display_name") or prof.get("email"))
        if current_user and prof["id"] == current_user.id:
            label = f"{label} (You)"
        opt.textContent = label
        if str(prof["id"]) == selected_id:
            opt.selected = True
        sel.appendChild(opt)


def _open_expense_form(expense: dict | None, back_to: str = "expenses") -> None:
    global editing_expense_id, editing_is_settlement, form_tags, return_screen

    return_screen = back_to
    err_el = _el("#form-error")
    err_el.setAttribute("hidden", "")
    _el("#exp-tag-input").value = ""

    if expense is None:
        editing_expense_id = None
        editing_is_settlement = False
        form_tags = []
        _el("#form-title").textContent = "Add expense"
        _el("#exp-title").value = ""
        _el("#exp-amount").value = ""
        _populate_currency_select(_el("#exp-currency"), _default_expense_currency())
        _el("#exp-date").value = _today_iso()
        _populate_payer_select(current_user.id if current_user else "")
        _set_split_mode_radio("equal")
        _el("#exp-custom-pct").value = "50"
        _el("#split-fieldset").disabled = False
        _el("#form-delete-btn").setAttribute("hidden", "")
    else:
        editing_expense_id = str(expense["id"])
        editing_is_settlement = bool(expense.get("is_settlement")) or (
            core.SETTLEMENT_TAG in (expense.get("tags") or [])
        )
        form_tags = list(expense.get("tags") or [])
        if editing_is_settlement and core.SETTLEMENT_TAG not in form_tags:
            form_tags.insert(0, core.SETTLEMENT_TAG)

        title_label = "Edit settlement" if editing_is_settlement else "Edit expense"
        _el("#form-title").textContent = title_label
        _el("#exp-title").value = str(expense["title"])
        _el("#exp-amount").value = core.format_cents(int(expense["amount_cents"]))
        _populate_currency_select(_el("#exp-currency"), str(expense["currency"]))
        _el("#exp-date").value = str(expense["expense_date"])
        _populate_payer_select(str(expense["paid_by"]))

        split_mode = "full" if editing_is_settlement else str(expense.get("split_mode") or "equal")
        _set_split_mode_radio(split_mode)
        _el("#exp-custom-pct").value = core.bps_to_percent_str(
            int(expense.get("other_share_bps", 5000))
        )
        _el("#split-fieldset").disabled = editing_is_settlement
        _el("#form-delete-btn").removeAttribute("hidden")

    _render_form_tags()
    _update_split_ui()
    _show_screen("form")


def _clear_form_error() -> None:
    err_el = _el("#form-error")
    err_el.textContent = ""
    err_el.setAttribute("hidden", "")


def _add_tags_from_input() -> bool:
    inp = _el("#exp-tag-input")
    raw = str(inp.value).strip()
    if not raw:
        return True
    err_el = _el("#form-error")
    try:
        tokens = core.parse_tag_input(raw)
        merged = core.normalize_tags(form_tags + tokens, is_settlement=editing_is_settlement)
        form_tags[:] = merged
        inp.value = ""
        _clear_form_error()
        _render_form_tags()
        return True
    except ValueError as exc:
        err_el.textContent = str(exc)
        err_el.removeAttribute("hidden")
        return False


# ---------------------------------------------------------------------------
# Settle Confirmation Dialog
# ---------------------------------------------------------------------------
def _open_settle_dialog() -> None:
    partner = _partner_profile()
    if not partner or not current_balances:
        return
    container = _el("#settle-options")
    container.innerHTML = ""
    _el("#settle-error").setAttribute("hidden", "")

    partner_name = str(partner.get("display_name") or partner.get("email"))
    for item in current_balances:
        ccy = item["currency"]
        net = int(item["net_cents"])
        row = document.createElement("label")
        row.className = "settle-item"

        cb = document.createElement("input")
        cb.type = "checkbox"
        cb.name = "settle_currency"
        cb.value = ccy
        cb.checked = True
        row.appendChild(cb)

        span = document.createElement("span")
        amt = core.format_money(abs(net), ccy)
        if net < 0:
            span.textContent = f"You pay {partner_name} {amt}"
        else:
            span.textContent = f"{partner_name} pays You {amt}"
        row.appendChild(span)
        container.appendChild(row)

    _el("#settle-dialog").showModal()


# ---------------------------------------------------------------------------
# Analytics Screen
# ---------------------------------------------------------------------------
def _render_analytics_tag_picker() -> None:
    picker = _el("#analytics-tags-picker")
    picker.innerHTML = ""
    if not all_tags:
        span = document.createElement("small")
        span.className = "muted-label"
        span.textContent = "No tags yet."
        picker.appendChild(span)
        return
    selected_set = set(analytics_selected_tags)
    for tag in all_tags:
        btn = document.createElement("button")
        btn.type = "button"
        btn.className = "chip-btn" + (" selected" if tag in selected_set else "")
        btn.setAttribute("data-analytics-tag", tag)
        btn.textContent = f"#{tag}"
        picker.appendChild(btn)


def _analytics_tag_mode() -> str:
    checked = document.querySelector('input[name="analytics_tag_mode"]:checked')
    return str(checked.value) if not backend._is_nullish(checked) else "and"


def _set_analytics_tag_mode(mode: str) -> None:
    radios = document.querySelectorAll('input[name="analytics_tag_mode"]')
    for i in range(int(radios.length)):
        r = radios.item(i)
        r.checked = str(r.value) == mode


async def _run_analytics() -> None:
    date_from = str(_el("#analytics-from").value)
    date_to = str(_el("#analytics-to").value)
    mode = _analytics_tag_mode()

    note = _el("#analytics-settlement-note")
    if core.SETTLEMENT_TAG in analytics_selected_tags:
        note.setAttribute("hidden", "")
    else:
        note.removeAttribute("hidden")

    try:
        rows = await active_backend.query_analytics_expenses(
            selected_tags=analytics_selected_tags,
            tag_mode=mode,
            date_from=date_from,
            date_to=date_to,
        )
    except Exception as exc:
        _set_app_error(f"Analytics query failed: {exc}")
        return

    summary = core.summarize_analytics(rows, current_user.id)
    summary_el = _el("#analytics-summary")
    cons_el = _el("#analytics-consolidated")
    summary_el.innerHTML = ""

    if not summary:
        p = document.createElement("p")
        p.className = "muted-label"
        p.textContent = "No matching expenses."
        summary_el.appendChild(p)
        cons_el.textContent = ""
    else:
        table = document.createElement("table")
        table.innerHTML = (
            "<thead><tr><th>Currency</th><th>Count</th>"
            "<th>Total spend</th><th>Your share</th></tr></thead><tbody></tbody>"
        )
        tbody = table.querySelector("tbody")
        total_pairs = []
        share_pairs = []
        for row in summary:
            tr = document.createElement("tr")
            tr.innerHTML = (
                f"<td><strong>{row['currency']}</strong></td>"
                f"<td>{row['count']}</td>"
                f"<td>{core.format_money(row['total_cents'], row['currency'])}</td>"
                f"<td>{core.format_money(row['your_share_cents'], row['currency'])}</td>"
            )
            tbody.appendChild(tr)
            total_pairs.append((row["currency"], int(row["total_cents"])))
            share_pairs.append((row["currency"], int(row["your_share_cents"])))
        summary_el.appendChild(table)

        base = _base_currency()
        tot_base, missing = core.consolidate_amounts(total_pairs, base, fx_rates)
        shr_base, _ = core.consolidate_amounts(share_pairs, base, fx_rates)
        if not missing:
            label = (
                f"Consolidated ({base}): Total {core.format_money(tot_base, base)} · "
                f"Your share {core.format_money(shr_base, base)}"
            )
            if fx_date:
                label += f" (ECB {fx_date})"
            cons_el.textContent = label
        else:
            missing_str = ", ".join(missing)
            cons_el.textContent = f"Consolidated {base} unavailable (missing FX: {missing_str})"

    _render_expense_list(
        "#analytics-list",
        rows,
        "No expenses match the current filters.",
    )


# ---------------------------------------------------------------------------
# Settings Screen
# ---------------------------------------------------------------------------
def _render_settings() -> None:
    prof = _my_profile()
    _el("#user-email").textContent = str(prof.get("email") or current_user.email)
    _el("#user-display-name").textContent = str(prof.get("display_name") or "—")
    _el("#backend-mode").textContent = active_backend.mode
    _el("#runtime-info").textContent = f"MicroPython {sys.version.split()[0]}"
    _populate_currency_select(_el("#settings-base-currency"), _base_currency())

    switcher = _el("#local-user-switcher")
    signout_btn = _el("#signout-btn")
    if active_backend.mode == "local":
        switcher.removeAttribute("hidden")
        signout_btn.setAttribute("hidden", "")
        select = _el("#local-user-select")
        select.innerHTML = ""
        for mock_user in active_backend.mock_users:
            opt = document.createElement("option")
            opt.value = mock_user.id
            p = profiles_by_id.get(mock_user.id)
            opt.textContent = str(p["display_name"]) if p else mock_user.email
            if mock_user.id == current_user.id:
                opt.selected = True
            select.appendChild(opt)
    else:
        switcher.setAttribute("hidden", "")
        signout_btn.removeAttribute("hidden")


# ---------------------------------------------------------------------------
# Auth & Lifecycle
# ---------------------------------------------------------------------------
def _clear_loading_spinners_on_error() -> None:
    lines_el = _el("#balance-lines")
    if not backend._is_nullish(lines_el.querySelector("[aria-busy]")):
        lines_el.innerHTML = '<span class="muted-label">Balance unavailable</span>'
    list_el = _el("#expenses-list")
    if not feed_expenses and not str(list_el.innerHTML).strip():
        _render_expense_list(
            "#expenses-list",
            [],
            "Could not load expenses. Tap Expenses above to retry.",
        )


async def _enter_signed_in(user: backend.User) -> None:
    global current_user
    current_user = user
    _show_top_view("app-view")
    _show_screen("expenses")
    try:
        await _refresh_home()
    except Exception as exc:
        _set_app_error(f"Failed to load data: {exc}")
        _clear_loading_spinners_on_error()


def _enter_signed_out() -> None:
    global current_user
    current_user = None
    _set_login_error(None)
    _el("#password-input").value = ""
    status = _el("#runtime-status")
    status.removeAttribute("aria-busy")
    status.textContent = "Signed out"
    _show_top_view("login-view")


async def init() -> None:
    global active_backend

    hostname = str(window.location.hostname)
    search = str(window.location.search)
    active_backend = backend.create_backend(hostname, search)

    if active_backend.mode == "local":
        _el("#local-mode-banner").removeAttribute("hidden")

    try:
        user = await active_backend.get_user()
    except Exception as exc:
        _enter_signed_out()
        _set_login_error(f"Could not check session: {exc}")
        return

    if user is not None:
        await _enter_signed_in(user)
    else:
        _enter_signed_out()


# ---------------------------------------------------------------------------
# Event Handlers
# ---------------------------------------------------------------------------
@when("submit", "#login-form")
async def on_login(event) -> None:
    event.preventDefault()
    _set_login_error(None)
    email = str(_el("#email-input").value).strip()
    password = str(_el("#password-input").value)
    btn = _el("#login-btn")
    btn.disabled = True
    btn.setAttribute("aria-busy", "true")
    try:
        user = await active_backend.sign_in(email, password)
        await _enter_signed_in(user)
    except Exception as exc:
        _set_login_error(str(exc))
    finally:
        btn.disabled = False
        btn.removeAttribute("aria-busy")


@when("click", "#nav-expenses")
async def on_nav_expenses(event) -> None:
    event.preventDefault()
    _show_screen("expenses")
    try:
        await _refresh_home()
    except Exception as exc:
        _set_app_error(f"Failed to load data: {exc}")
        _clear_loading_spinners_on_error()


@when("click", "#nav-analytics")
async def on_nav_analytics(event) -> None:
    event.preventDefault()
    _show_screen("analytics")
    _render_analytics_tag_picker()
    await _run_analytics()


@when("click", "#nav-settings")
def on_nav_settings(event) -> None:
    event.preventDefault()
    _render_settings()
    _show_screen("settings")


@when("click", "#open-add-btn")
def on_open_add(event) -> None:
    _open_expense_form(None, back_to="expenses")


@when("click", "#load-older-btn")
async def on_load_older(event) -> None:
    await _load_older_month()


@when("click", "#expenses-list")
async def on_click_feed_expense(event) -> None:
    row = _closest(event, "[data-expense-id]")
    if row is None:
        return
    exp_id = str(row.getAttribute("data-expense-id"))
    try:
        exp = await active_backend.get_expense(exp_id)
        if exp is not None:
            _open_expense_form(exp, back_to="expenses")
    except Exception as exc:
        _set_app_error(f"Could not open expense: {exc}")


@when("click", "#analytics-list")
async def on_click_analytics_expense(event) -> None:
    row = _closest(event, "[data-expense-id]")
    if row is None:
        return
    exp_id = str(row.getAttribute("data-expense-id"))
    try:
        exp = await active_backend.get_expense(exp_id)
        if exp is not None:
            _open_expense_form(exp, back_to="analytics")
    except Exception as exc:
        _set_app_error(f"Could not open expense: {exc}")


@when("change", "#expense-form")
def on_form_change(event) -> None:
    _clear_form_error()
    _update_split_ui()


@when("input", "#exp-title")
def on_title_input(event) -> None:
    _clear_form_error()


@when("input", "#exp-amount")
def on_amount_input(event) -> None:
    _clear_form_error()
    _update_split_ui()


@when("input", "#exp-custom-pct")
def on_custom_pct_input(event) -> None:
    _clear_form_error()
    _update_split_ui()


@when("input", "#exp-tag-input")
def on_tag_input(event) -> None:
    _clear_form_error()


@when("keydown", "#exp-tag-input")
def on_tag_keydown(event) -> None:
    if str(getattr(event, "key", "")) == "Enter":
        event.preventDefault()
        _add_tags_from_input()


@when("click", "#exp-add-tag-btn")
def on_add_tag_click(event) -> None:
    _add_tags_from_input()


@when("click", "#form-tags-selected")
def on_remove_tag_click(event) -> None:
    btn = _closest(event, "[data-remove-tag]")
    if btn is None:
        return
    tag = str(btn.getAttribute("data-remove-tag"))
    if editing_is_settlement and tag == core.SETTLEMENT_TAG:
        return
    form_tags[:] = [t for t in form_tags if t != tag]
    _render_form_tags()


@when("click", "#form-tags-suggestions")
def on_suggest_tag_click(event) -> None:
    btn = _closest(event, "[data-suggest-tag]")
    if btn is None:
        return
    tag = str(btn.getAttribute("data-suggest-tag"))
    if tag not in form_tags:
        form_tags.append(tag)
        _render_form_tags()


@when("click", "#form-cancel-btn")
@when("click", "#form-cancel-top-btn")
def on_form_cancel(event) -> None:
    _show_screen(return_screen)


@when("submit", "#expense-form")
async def on_expense_save(event) -> None:
    global last_used_currency
    event.preventDefault()
    if not _add_tags_from_input():
        return
    err_el = _el("#form-error")
    err_el.setAttribute("hidden", "")

    btn = _el("#form-save-btn")
    btn.disabled = True
    btn.setAttribute("aria-busy", "true")
    try:
        title = str(_el("#exp-title").value).strip()
        if not title:
            raise ValueError("Description is required.")
        amount_cents = core.parse_amount_cents(str(_el("#exp-amount").value))
        currency = str(_el("#exp-currency").value).upper()
        expense_date = str(_el("#exp-date").value)
        core.parse_iso_date(expense_date)
        paid_by = str(_el("#exp-paid-by").value)

        if editing_is_settlement:
            split_mode = "full"
            bps, owed_cents = 10000, amount_cents
        else:
            split_mode = _selected_split_mode()
            raw_bps = (
                core.parse_percent_to_bps(str(_el("#exp-custom-pct").value))
                if split_mode == "custom"
                else 5000
            )
            bps, owed_cents = core.compute_owed_cents(amount_cents, split_mode, raw_bps)

        tags = core.normalize_tags(form_tags, is_settlement=editing_is_settlement)
        payload = {
            "title": title,
            "amount_cents": amount_cents,
            "currency": currency,
            "paid_by": paid_by,
            "split_mode": split_mode,
            "other_share_bps": bps,
            "owed_cents": owed_cents,
            "expense_date": expense_date,
            "tags": tags,
            "is_settlement": editing_is_settlement,
        }

        if editing_expense_id is None:
            await active_backend.create_expenses([payload], created_by=current_user.id)
        else:
            await active_backend.update_expense(editing_expense_id, payload)

        last_used_currency = currency
        _show_screen(return_screen)
        await _refresh_home()
        if return_screen == "analytics":
            _render_analytics_tag_picker()
            await _run_analytics()
    except Exception as exc:
        err_el.textContent = str(exc)
        err_el.removeAttribute("hidden")
    finally:
        btn.disabled = False
        btn.removeAttribute("aria-busy")


@when("click", "#form-delete-btn")
async def on_expense_delete(event) -> None:
    if editing_expense_id is None:
        return
    if not window.confirm("Delete this entry? This cannot be undone."):
        return
    btn = _el("#form-delete-btn")
    btn.disabled = True
    btn.setAttribute("aria-busy", "true")
    try:
        await active_backend.delete_expense(editing_expense_id)
        _show_screen(return_screen)
        await _refresh_home()
        if return_screen == "analytics":
            _render_analytics_tag_picker()
            await _run_analytics()
    except Exception as exc:
        err_el = _el("#form-error")
        err_el.textContent = f"Delete failed: {exc}"
        err_el.removeAttribute("hidden")
    finally:
        btn.disabled = False
        btn.removeAttribute("aria-busy")


@when("click", "#open-settle-btn")
def on_open_settle(event) -> None:
    _open_settle_dialog()


@when("click", "#settle-cancel-btn")
def on_settle_cancel(event) -> None:
    _el("#settle-dialog").close()


@when("click", "#settle-confirm-btn")
async def on_settle_confirm(event) -> None:
    partner = _partner_profile()
    err_el = _el("#settle-error")
    err_el.setAttribute("hidden", "")
    if not partner:
        return

    boxes = document.querySelectorAll('input[name="settle_currency"]:checked')
    selected = [str(boxes.item(i).value) for i in range(int(boxes.length))]
    if not selected:
        err_el.textContent = "Select at least one currency to settle."
        err_el.removeAttribute("hidden")
        return

    btn = _el("#settle-confirm-btn")
    btn.disabled = True
    btn.setAttribute("aria-busy", "true")
    try:
        entries = core.build_settlement_entries(
            balances=current_balances,
            selected_currencies=selected,
            me_id=current_user.id,
            partner_id=str(partner["id"]),
            now_iso_minute=_now_iso_minute(),
            expense_date=_today_iso(),
        )
        if entries:
            await active_backend.create_expenses(entries, created_by=current_user.id)
        _el("#settle-dialog").close()
        await _refresh_home()
    except Exception as exc:
        err_el.textContent = f"Settlement failed: {exc}"
        err_el.removeAttribute("hidden")
    finally:
        btn.disabled = False
        btn.removeAttribute("aria-busy")


@when("click", "#analytics-tags-picker")
async def on_analytics_tag_click(event) -> None:
    btn = _closest(event, "[data-analytics-tag]")
    if btn is None:
        return
    tag = str(btn.getAttribute("data-analytics-tag"))
    if tag in analytics_selected_tags:
        analytics_selected_tags.remove(tag)
    else:
        analytics_selected_tags.append(tag)
    _render_analytics_tag_picker()
    await _run_analytics()


@when("click", "#analytics-screen")
async def on_analytics_preset_click(event) -> None:
    btn = _closest(event, "[data-preset]")
    if btn is None:
        return
    preset = str(btn.getAttribute("data-preset"))
    today = _today_iso()
    y, m, _ = core.parse_iso_date(today)
    if preset == "this_month":
        start, end = core.month_bounds(y, m)
    elif preset == "last_month":
        ly, lm = core.add_months_ym(y, m, -1)
        start, end = core.month_bounds(ly, lm)
    elif preset == "last_3m":
        sy, sm = core.add_months_ym(y, m, -2)
        start, _ = core.month_bounds(sy, sm)
        end = today
    else:
        start, end = "", ""
    _el("#analytics-from").value = start
    _el("#analytics-to").value = end
    await _run_analytics()


@when("change", ".tag-mode-toggle")
async def on_analytics_tag_mode_change(event) -> None:
    await _run_analytics()


@when("click", "#analytics-apply-btn")
async def on_analytics_apply(event) -> None:
    await _run_analytics()


@when("click", "#analytics-clear-btn")
async def on_analytics_clear(event) -> None:
    analytics_selected_tags.clear()
    _el("#analytics-from").value = ""
    _el("#analytics-to").value = ""
    _set_analytics_tag_mode("and")
    _render_analytics_tag_picker()
    await _run_analytics()


@when("change", "#settings-base-currency")
async def on_base_currency_change(event) -> None:
    new_base = str(_el("#settings-base-currency").value).upper()
    try:
        await active_backend.update_base_currency(current_user.id, new_base)
        if current_user.id in profiles_by_id:
            profiles_by_id[current_user.id]["base_currency"] = new_base
        await _refresh_fx()
        _render_balances()
    except Exception as exc:
        _set_app_error(f"Could not save base currency: {exc}")


@when("change", "#local-user-select")
async def on_local_user_change(event) -> None:
    if active_backend is not None and active_backend.mode == "local":
        selected_id = str(_el("#local-user-select").value)
        user = active_backend.switch_user(selected_id)
        await _enter_signed_in(user)


@when("click", "#signout-btn")
async def on_sign_out(event) -> None:
    btn = _el("#signout-btn")
    btn.disabled = True
    btn.setAttribute("aria-busy", "true")
    try:
        await active_backend.sign_out()
        _enter_signed_out()
    except Exception as exc:
        _set_app_error(f"Sign-out error: {exc}")
    finally:
        btn.disabled = False
        btn.removeAttribute("aria-busy")


init_task = asyncio.create_task(init())
