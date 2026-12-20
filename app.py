"""Browser UI controller running in PyScript (MicroPython)."""

import asyncio
import sys

from pyscript import document, ffi, when, window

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

# Active screen & data sync state
active_screen: str = "expenses"
_sync_in_flight: bool = False
_last_sync_ms: int = 0
_pending_resume_sync: bool = False
_auto_sync_task = None
_retry_task = None
_event_proxies: list = []

# Toast state (global task ref prevents MicroPython GC of in-flight sleep)
_toast_task = None
_toast_seq: int = 0


# ---------------------------------------------------------------------------
# DOM, Toast & Date Helpers
# ---------------------------------------------------------------------------
def _el(selector: str):
    return document.querySelector(selector)


def _win():
    """Return a real Window JsProxy (pyscript.window is the raw js global module)."""
    dv = getattr(document, "defaultView", None)
    return window if backend._is_nullish(dv) else dv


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


async def _hide_toast_later(seq: int) -> None:
    await asyncio.sleep(2.4)
    if seq == _toast_seq:
        toast = _el("#toast")
        if not backend._is_nullish(toast):
            toast.setAttribute("hidden", "")


def _show_toast(message: str) -> None:
    global _toast_task, _toast_seq
    toast = _el("#toast")
    if backend._is_nullish(toast):
        return
    _toast_seq += 1
    toast.textContent = message
    toast.removeAttribute("hidden")
    _toast_task = asyncio.create_task(_hide_toast_later(_toast_seq))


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


def _now_ms() -> int:
    return int(window.Date.now())


def _is_browser_online() -> bool:
    nav = getattr(_win(), "navigator", None)
    if backend._is_nullish(nav):
        return True
    online = getattr(nav, "onLine", None)
    if backend._is_nullish(online):
        return True
    return bool(online)


def _is_settle_dialog_open() -> bool:
    dialog = _el("#settle-dialog")
    if backend._is_nullish(dialog):
        return False
    return bool(getattr(dialog, "open", False))


def _is_editing_or_modal_open() -> bool:
    if current_user is None:
        return True
    if active_screen == "form":
        return True
    return _is_settle_dialog_open()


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


def _partner_name() -> str:
    partner = _partner_profile()
    if partner:
        return str(partner.get("display_name") or partner.get("email") or "Partner")
    return "Other person"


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


def _sync_segmented_radios(name: str) -> None:
    radios = document.querySelectorAll(f'input[name="{name}"]')
    for i in range(int(radios.length)):
        r = radios.item(i)
        parent = getattr(r, "parentElement", None)
        if not backend._is_nullish(parent):
            if bool(r.checked):
                parent.classList.add("is-active")
            else:
                parent.classList.remove("is-active")


def _render_header_user() -> None:
    prof = _my_profile()
    name = str(prof.get("display_name") or prof.get("email") or "Me")
    _el("#header-user-name").textContent = name
    _el("#header-user-avatar").textContent = core.extract_initials(name)


def _set_boot_stage(msg: str, is_error: bool = False) -> None:
    fn = getattr(window, "_sdSetBootStage", None)
    if not backend._is_nullish(fn):
        try:
            fn(msg, is_error)
        except Exception:
            pass


def _show_top_view(view_id: str) -> None:
    if view_id != "loading-view":
        try:
            window._sdBootDone = True
        except Exception:
            pass
    for name in ("loading-view", "login-view", "app-view"):
        el = _el(f"#{name}")
        if name == view_id:
            el.removeAttribute("hidden")
        else:
            el.setAttribute("hidden", "")
    nav = _el("#app-nav")
    boot_wrap = _el("#boot-status-wrap")
    user_pill = _el("#header-user-pill")
    sync_pill = _el("#sync-status-pill")
    if view_id == "app-view":
        nav.removeAttribute("hidden")
        boot_wrap.setAttribute("hidden", "")
        user_pill.removeAttribute("hidden")
    else:
        nav.setAttribute("hidden", "")
        boot_wrap.removeAttribute("hidden")
        user_pill.setAttribute("hidden", "")
        if not backend._is_nullish(sync_pill):
            sync_pill.setAttribute("hidden", "")


def _show_screen(screen: str, scroll_top: bool = True) -> None:
    global active_screen
    active_screen = screen
    document.body.setAttribute("data-screen", screen)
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
    if scroll_top:
        _win().scrollTo(0, 0)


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
    card_el = _el("#balance-card")
    badge_el = _el("#balance-badge")
    lines_el = _el("#balance-lines")
    cons_el = _el("#balance-consolidated")
    settle_btn = _el("#open-settle-btn")
    lines_el.innerHTML = ""

    if not current_balances:
        card_el.setAttribute("data-state", "settled")
        badge_el.className = "status-pill is-settled"
        badge_el.textContent = "Settled"
        badge_el.removeAttribute("hidden")

        span = document.createElement("span")
        span.className = "balance-settled amount-zero"
        span.textContent = "All settled up!"
        lines_el.appendChild(span)
        cons_el.setAttribute("hidden", "")
        settle_btn.disabled = True
        return

    has_pos = any(int(b["net_cents"]) > 0 for b in current_balances)
    has_neg = any(int(b["net_cents"]) < 0 for b in current_balances)
    if has_pos and has_neg:
        state_key, badge_text = "mixed", "Multi-currency"
    elif has_pos:
        state_key, badge_text = "pos", "Owed to you"
    else:
        state_key, badge_text = "neg", "You owe"

    card_el.setAttribute("data-state", state_key)
    badge_el.className = f"status-pill is-{state_key}"
    badge_el.textContent = badge_text
    badge_el.removeAttribute("hidden")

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


def _split_badge_text(exp: dict, is_settle: bool) -> str:
    if is_settle:
        return ""
    bps = int(exp.get("other_share_bps", 5000))
    mode = str(exp.get("split_mode") or "equal")
    if mode == "equal" and bps == 5000:
        return ""
    if bps == 0:
        return "0%"
    if mode == "full" or bps == 10000:
        return "100%"
    return f"{core.bps_to_percent_str(bps)}%"


def _build_expense_row_el(exp: dict, today: str, day_dd: str, short_mon: str):
    row = document.createElement("div")
    is_settle = bool(exp.get("is_settlement")) or (core.SETTLEMENT_TAG in (exp.get("tags") or []))
    is_pending = bool(exp.get("_pending"))
    row_cls = "expense-row"
    if is_settle:
        row_cls += " is-settlement"
    if is_pending:
        row_cls += " is-pending"
    row.className = row_cls
    row.setAttribute("data-expense-id", str(exp["id"]))

    tile = document.createElement("div")
    tile.className = "expense-date-tile" + (" is-settlement-tile" if is_settle else "")
    mon_el = document.createElement("span")
    mon_el.className = "date-tile-month"
    mon_el.textContent = short_mon
    day_el = document.createElement("span")
    day_el.className = "date-tile-day"
    day_el.textContent = day_dd
    tile.appendChild(mon_el)
    tile.appendChild(day_el)

    main = document.createElement("div")
    main.className = "expense-main"

    title = document.createElement("div")
    title.className = "expense-title"
    title.textContent = str(exp["title"])
    main.appendChild(title)

    meta = document.createElement("div")
    meta.className = "expense-meta"
    payer_name = _display_name(str(exp["paid_by"]))
    exp_date_str = str(exp.get("expense_date") or "")
    try:
        rel_day = core.format_relative_day(exp_date_str, today)
    except ValueError:
        rel_day = exp_date_str
    meta_text = document.createElement("span")
    meta_text.textContent = f"{rel_day} · Paid by {payer_name}"
    meta.appendChild(meta_text)

    split_badge = _split_badge_text(exp, is_settle)
    if split_badge:
        sb = document.createElement("span")
        sb.className = "split-mini-badge"
        sb.textContent = split_badge
        meta.appendChild(sb)
    if is_pending:
        pb = document.createElement("span")
        pb.className = "pending-mini-badge"
        pb.textContent = "Pending"
        meta.appendChild(pb)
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

    right = document.createElement("div")
    right.className = "expense-right"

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

    chevron = document.createElement("span")
    chevron.className = "row-chevron"
    chevron.setAttribute("aria-hidden", "true")
    chevron.textContent = "›"

    right.appendChild(amounts)
    right.appendChild(chevron)

    row.appendChild(tile)
    row.appendChild(main)
    row.appendChild(right)
    return row


def _render_expense_list(container_selector: str, expenses: list[dict], empty_msg: str) -> None:
    container = _el(container_selector)
    container.innerHTML = ""
    if not expenses:
        box = document.createElement("div")
        box.className = "empty-state"
        p = document.createElement("p")
        p.className = "empty-state-text"
        p.textContent = empty_msg
        box.appendChild(p)
        container.appendChild(box)
        return

    today = _today_iso()
    current_month = ""
    for exp in expenses:
        exp_date_str = str(exp.get("expense_date") or "")
        try:
            day_dd, short_mon, month_year = core.format_date_parts(exp_date_str)
        except ValueError:
            day_dd, short_mon, month_year = "--", "---", exp_date_str
        if month_year and month_year != current_month:
            hdr = document.createElement("div")
            hdr.className = "feed-month-header"
            hdr.textContent = month_year
            container.appendChild(hdr)
            current_month = month_year
        container.appendChild(_build_expense_row_el(exp, today, day_dd, short_mon))


# ---------------------------------------------------------------------------
# Data Refresh & Pagination
# ---------------------------------------------------------------------------
async def _refresh_fx() -> None:
    global fx_rates, fx_date
    allow_net = bool(_backend_sync_status().get("online", True))
    try:
        fx_rates, fx_date = await fx.get_rates(
            _base_currency(), _today_iso(), allow_network=allow_net
        )
    except TypeError:
        fx_rates, fx_date = await fx.get_rates(_base_currency(), _today_iso())


async def _refresh_home(preserve_older: bool = False) -> None:
    global profiles_by_id, all_tags, current_balances
    global feed_expenses, feed_oldest_date, feed_next_month_ym
    global _last_sync_ms, _pending_resume_sync

    prev_oldest = feed_oldest_date
    prev_next_ym = feed_next_month_ym

    _set_app_error(None)
    profiles = await active_backend.get_profiles()
    profiles_by_id = {str(p["id"]): p for p in profiles}
    _render_header_user()

    await _refresh_fx()
    current_balances = await active_backend.get_balances(current_user.id)
    all_tags = await active_backend.get_all_tags()
    if analytics_selected_tags:
        valid_tags = set(all_tags)
        analytics_selected_tags[:] = [t for t in analytics_selected_tags if t in valid_tags]

    today = _today_iso()
    since_30d = core.subtract_days_iso(today, 30)
    keep_older = bool(preserve_older and prev_oldest and prev_oldest < since_30d)
    query_since = prev_oldest if keep_older else since_30d
    feed_expenses = await active_backend.list_initial_expenses(query_since, min_limit=25)

    if keep_older:
        if feed_expenses:
            actual_oldest = str(feed_expenses[-1]["expense_date"])
            feed_oldest_date = min(prev_oldest, actual_oldest)
        else:
            feed_oldest_date = prev_oldest
        if prev_next_ym is not None:
            feed_next_month_ym = prev_next_ym
        else:
            y, m, _ = core.parse_iso_date(feed_oldest_date)
            feed_next_month_ym = (y, m)
    elif feed_expenses:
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
        "No expenses yet. Tap 'Add expense' to log your first purchase.",
    )
    await _update_pagination_controls()
    _render_settings()
    _render_sync_status()
    _last_sync_ms = _now_ms()
    _pending_resume_sync = False


def _set_refresh_buttons_spinning(spinning: bool) -> None:
    for selector in ("#expenses-refresh-btn", "#analytics-refresh-btn"):
        btn = _el(selector)
        if backend._is_nullish(btn):
            continue
        btn.disabled = spinning
        if spinning:
            btn.classList.add("is-spinning")
        else:
            btn.classList.remove("is-spinning")


def _backend_sync_status() -> dict:
    if active_backend is not None and hasattr(active_backend, "get_sync_status"):
        return active_backend.get_sync_status()
    return {
        "online": _is_browser_online(),
        "pending_count": 0,
        "using_cache": False,
        "last_synced_at": "",
        "last_error": None,
    }


def _backend_has_pending() -> bool:
    if active_backend is not None and hasattr(active_backend, "has_pending_changes"):
        return bool(active_backend.has_pending_changes())
    return False


def _render_sync_status(syncing: bool = False) -> None:
    pill = _el("#sync-status-pill")
    text_el = _el("#sync-status-text")
    settings_status = _el("#settings-sync-status")
    settings_btn = _el("#settings-sync-btn")

    st = _backend_sync_status()
    pending = int(st.get("pending_count", 0))
    online = bool(st.get("online", True))
    last_error = st.get("last_error")
    last_synced_at = str(st.get("last_synced_at") or "")

    if not backend._is_nullish(pill) and not backend._is_nullish(text_el):
        if current_user is None:
            pill.setAttribute("hidden", "")
        elif syncing and pending > 0:
            pill.className = "sync-pill is-syncing"
            text_el.textContent = "Syncing…"
            pill.removeAttribute("hidden")
        elif last_error:
            pill.className = "sync-pill is-error"
            text_el.textContent = f"{pending} sync error" if pending > 0 else "Sync error"
            pill.removeAttribute("hidden")
        elif not online and pending > 0:
            pill.className = "sync-pill is-offline"
            text_el.textContent = f"Offline · {pending}"
            pill.removeAttribute("hidden")
        elif not online:
            pill.className = "sync-pill is-offline"
            text_el.textContent = "Offline"
            pill.removeAttribute("hidden")
        elif pending > 0:
            pill.className = "sync-pill is-pending"
            text_el.textContent = f"{pending} pending"
            pill.removeAttribute("hidden")
        else:
            pill.setAttribute("hidden", "")

    if not backend._is_nullish(settings_status):
        word = "change" if pending == 1 else "changes"
        if pending > 0:
            if last_error:
                settings_status.textContent = f"{pending} {word} pending · {last_error}"
            elif not online:
                settings_status.textContent = f"Offline · {pending} {word} queued on this device"
            else:
                settings_status.textContent = f"{pending} {word} waiting to sync"
            if not backend._is_nullish(settings_btn):
                settings_btn.disabled = syncing or not _is_browser_online()
                settings_btn.removeAttribute("hidden")
        elif not online:
            settings_status.textContent = "Offline · showing saved data"
            if not backend._is_nullish(settings_btn):
                settings_btn.setAttribute("hidden", "")
        else:
            sw_ready = not backend._is_nullish(getattr(window, "_sdSwReady", None))
            suffix = " · Offline launch ready" if sw_ready else ""
            if last_synced_at:
                settings_status.textContent = f"All changes synced ({last_synced_at}){suffix}"
            else:
                settings_status.textContent = f"All changes synced{suffix}"
            if not backend._is_nullish(settings_btn):
                settings_btn.setAttribute("hidden", "")

    if current_user is not None and pending > 0:
        _ensure_pending_retry_loop()


async def _pending_retry_loop() -> None:
    global _retry_task
    try:
        while current_user is not None and _backend_has_pending():
            await asyncio.sleep(15)
            if current_user is None or not _backend_has_pending():
                break
            vis = str(getattr(document, "visibilityState", "visible"))
            if (
                vis != "hidden"
                and not _sync_in_flight
                and not _is_editing_or_modal_open()
                and _is_browser_online()
            ):
                await _sync_data(manual=False, show_toast=False)
    finally:
        _retry_task = None


def _ensure_pending_retry_loop() -> None:
    global _retry_task
    if _retry_task is None:
        _retry_task = asyncio.create_task(_pending_retry_loop())


async def _sync_data(manual: bool = False, show_toast: bool = False) -> None:
    """Flush queued offline writes, then refresh balances, feed, tags, and analytics safely."""
    global _sync_in_flight, _pending_resume_sync
    if current_user is None or active_backend is None:
        return
    if _sync_in_flight:
        return
    if not manual:
        if _is_editing_or_modal_open():
            _pending_resume_sync = True
            return
        if not _is_browser_online():
            _render_sync_status()
            return

    _sync_in_flight = True
    _pending_resume_sync = False
    if manual and hasattr(active_backend, "reset_reachability"):
        active_backend.reset_reachability()
    _set_refresh_buttons_spinning(True)
    _render_sync_status(syncing=True)
    try:
        flush_res = {"flushed": 0, "remaining": 0, "online": _is_browser_online(), "error": None}
        if hasattr(active_backend, "flush_outbox"):
            flush_res = await active_backend.flush_outbox()

        await _refresh_home(preserve_older=True)
        if active_screen == "analytics":
            _render_analytics_tag_picker()
            await _run_analytics()

        flushed = int(flush_res.get("flushed", 0))
        sync_err = flush_res.get("error")
        if sync_err:
            _set_app_error(f"Sync failed: {sync_err}")
        elif flushed > 0:
            word = "change" if flushed == 1 else "changes"
            _show_toast(f"Synced {flushed} offline {word}")
        elif show_toast:
            st = _backend_sync_status()
            if not st.get("online", True):
                pending = int(st.get("pending_count", 0))
                if pending > 0:
                    _show_toast(f"Offline · {pending} queued")
                else:
                    _show_toast("Offline · showing saved data")
            else:
                _show_toast("Up to date")
    except Exception as exc:
        _set_app_error(f"Failed to refresh data: {exc}")
        _clear_loading_spinners_on_error()
    finally:
        _sync_in_flight = False
        _set_refresh_buttons_spinning(False)
        _render_sync_status(syncing=False)


def _schedule_resume_sync(force: bool = False) -> None:
    global _auto_sync_task, _pending_resume_sync
    if current_user is None or active_backend is None or _sync_in_flight:
        return
    has_pending = _backend_has_pending()
    if not force and not has_pending and not core.should_auto_refresh(_now_ms(), _last_sync_ms):
        return
    if _is_editing_or_modal_open() or not _is_browser_online():
        _pending_resume_sync = True
        _render_sync_status()
        return
    _auto_sync_task = asyncio.create_task(_sync_data(manual=False, show_toast=False))


def _flush_pending_resume_sync() -> None:
    global _auto_sync_task
    if (
        (_pending_resume_sync or _backend_has_pending())
        and not _is_editing_or_modal_open()
        and not _sync_in_flight
        and _is_browser_online()
    ):
        _auto_sync_task = asyncio.create_task(_sync_data(manual=False, show_toast=False))


# ---------------------------------------------------------------------------
# Foreground Resume Lifecycle Listeners
# ---------------------------------------------------------------------------
def _on_visibility_change(event) -> None:
    state = str(getattr(document, "visibilityState", ""))
    if state == "visible":
        _schedule_resume_sync(force=False)


def _on_window_resume(event) -> None:
    state = str(getattr(document, "visibilityState", "visible"))
    if state != "hidden":
        _schedule_resume_sync(force=False)


def _on_window_online(event) -> None:
    if active_backend is not None and hasattr(active_backend, "reset_reachability"):
        active_backend.reset_reachability()
    _render_sync_status()
    _schedule_resume_sync(force=True)


def _on_window_offline(event) -> None:
    _render_sync_status()


def _on_window_storage(event) -> None:
    if active_backend is None or active_backend.mode != "local":
        return
    raw_key = getattr(event, "key", None)
    if backend._is_nullish(raw_key):
        _schedule_resume_sync(force=True)
        return
    if str(raw_key) in ("splitdumb_local_expenses", "splitdumb_local_profiles"):
        _schedule_resume_sync(force=True)


def _add_listener(target, event_name: str, handler) -> None:
    proxy = ffi.create_proxy(handler)
    _event_proxies.append(proxy)
    target.addEventListener(event_name, proxy)


def _register_global_listeners() -> None:
    if _event_proxies:
        return
    win = _win()
    _add_listener(document, "visibilitychange", _on_visibility_change)
    _add_listener(win, "pageshow", _on_window_resume)
    _add_listener(win, "focus", _on_window_resume)
    _add_listener(win, "online", _on_window_online)
    _add_listener(win, "offline", _on_window_offline)
    _add_listener(win, "storage", _on_window_storage)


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
    _sync_segmented_radios("split_mode")


def _sync_payer_pills() -> None:
    active_id = str(_el("#exp-paid-by").value)
    buttons = document.querySelectorAll("#payer-pills [data-payer-id]")
    for i in range(int(buttons.length)):
        btn = buttons.item(i)
        is_sel = str(btn.getAttribute("data-payer-id")) == active_id
        if is_sel:
            btn.classList.add("is-active")
            btn.setAttribute("aria-pressed", "true")
        else:
            btn.classList.remove("is-active")
            btn.setAttribute("aria-pressed", "false")


def _update_split_ui() -> None:
    _sync_segmented_radios("split_mode")
    _sync_payer_pills()

    mode = _selected_split_mode()
    custom_wrap = _el("#custom-pct-wrap")
    custom_label = _el("#custom-pct-label")
    preview = _el("#split-preview")

    payer_id = str(_el("#exp-paid-by").value)
    i_paid = bool(current_user and payer_id == current_user.id)
    partner_label = _partner_name()
    payer_label = _display_name(payer_id)

    if i_paid:
        custom_label.textContent = f"{partner_label}'s share (%)"
    else:
        custom_label.textContent = "Your share (%)"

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
        preview.classList.remove("is-muted")
        if owed == 0:
            preview.textContent = "Personal expense · 0.00 balance impact"
        elif i_paid:
            preview.textContent = f"{partner_label} owes you {core.format_money(owed, ccy)}"
        else:
            preview.textContent = f"You owe {payer_label} {core.format_money(owed, ccy)}"
    except ValueError:
        preview.classList.add("is-muted")
        preview.textContent = "Enter an amount to preview split"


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
            rm.setAttribute("role", "button")
            rm.setAttribute("aria-label", f"Remove tag {tag}")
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
    pills = _el("#payer-pills")
    sel.innerHTML = ""
    pills.innerHTML = ""

    ordered = []
    if current_user and current_user.id in profiles_by_id:
        ordered.append(profiles_by_id[current_user.id])
    for pid, prof in profiles_by_id.items():
        if not current_user or pid != current_user.id:
            ordered.append(prof)

    if not ordered and current_user:
        ordered.append(_my_profile())

    effective_id = selected_id or (str(ordered[0]["id"]) if ordered else "")

    for prof in ordered:
        pid = str(prof["id"])
        is_me = bool(current_user and pid == current_user.id)
        full_name = str(prof.get("display_name") or prof.get("email") or "User")

        opt = document.createElement("option")
        opt.value = pid
        opt.textContent = f"{full_name} (You)" if is_me else full_name
        if pid == effective_id:
            opt.selected = True
        sel.appendChild(opt)

        pill = document.createElement("button")
        pill.type = "button"
        pill.className = "seg-btn" + (" is-active" if pid == effective_id else "")
        pill.setAttribute("data-payer-id", pid)
        pill.setAttribute("aria-pressed", "true" if pid == effective_id else "false")
        pill.textContent = "You" if is_me else full_name
        pills.appendChild(pill)


def _open_expense_form(expense: dict | None, back_to: str = "expenses") -> None:
    global editing_expense_id, editing_is_settlement, form_tags, return_screen

    return_screen = back_to
    _clear_form_error()
    _el("#exp-tag-input").value = ""
    settle_banner = _el("#form-settlement-banner")
    delete_wrap = _el("#form-delete-wrap")
    delete_btn = _el("#form-delete-btn")
    save_btn = _el("#form-save-btn")

    if expense is None:
        editing_expense_id = None
        editing_is_settlement = False
        form_tags = []
        _el("#form-title").textContent = "Add expense"
        save_btn.textContent = "Save expense"
        _el("#exp-title").value = ""
        _el("#exp-amount").value = ""
        _populate_currency_select(_el("#exp-currency"), _default_expense_currency())
        _el("#exp-date").value = _today_iso()
        _populate_payer_select(current_user.id if current_user else "")
        _set_split_mode_radio("equal")
        _el("#exp-custom-pct").value = "50"
        _el("#split-fieldset").disabled = False
        settle_banner.setAttribute("hidden", "")
        delete_wrap.setAttribute("hidden", "")
        delete_btn.setAttribute("hidden", "")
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
        save_btn.textContent = "Save changes"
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
        if editing_is_settlement:
            settle_banner.removeAttribute("hidden")
        else:
            settle_banner.setAttribute("hidden", "")
        delete_wrap.removeAttribute("hidden")
        delete_btn.removeAttribute("hidden")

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

        left = document.createElement("span")
        left.className = "settle-item-left"

        cb = document.createElement("input")
        cb.type = "checkbox"
        cb.name = "settle_currency"
        cb.value = ccy
        cb.checked = True
        left.appendChild(cb)

        direction = document.createElement("span")
        direction.className = "settle-direction"
        if net < 0:
            direction.textContent = f"You pay {partner_name}"
        else:
            direction.textContent = f"{partner_name} pays you"
        left.appendChild(direction)

        amt_el = document.createElement("span")
        amt_el.className = "settle-amount " + ("amount-neg" if net < 0 else "amount-pos")
        amt_el.textContent = core.format_money(abs(net), ccy)

        row.appendChild(left)
        row.appendChild(amt_el)
        container.appendChild(row)

    _el("#settle-dialog").showModal()


# ---------------------------------------------------------------------------
# Analytics Screen
# ---------------------------------------------------------------------------
def _preset_bounds(preset: str, today: str) -> tuple[str, str]:
    y, m, _ = core.parse_iso_date(today)
    if preset == "this_month":
        return core.month_bounds(y, m)
    if preset == "last_month":
        ly, lm = core.add_months_ym(y, m, -1)
        return core.month_bounds(ly, lm)
    if preset == "last_3m":
        sy, sm = core.add_months_ym(y, m, -2)
        start, _ = core.month_bounds(sy, sm)
        return start, today
    return "", ""


def _sync_analytics_preset_pills() -> None:
    cur_from = str(_el("#analytics-from").value)
    cur_to = str(_el("#analytics-to").value)
    today = _today_iso()
    buttons = document.querySelectorAll("[data-preset]")
    for i in range(int(buttons.length)):
        btn = buttons.item(i)
        preset = str(btn.getAttribute("data-preset"))
        p_from, p_to = _preset_bounds(preset, today)
        if cur_from == p_from and cur_to == p_to:
            btn.classList.add("active")
        else:
            btn.classList.remove("active")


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
    _sync_segmented_radios("analytics_tag_mode")


def _build_kpi_tile(label_text: str, value_text: str, accent: bool = False):
    tile = document.createElement("div")
    tile.className = "kpi-tile" + (" is-accent" if accent else "")
    lbl = document.createElement("span")
    lbl.className = "kpi-label"
    lbl.textContent = label_text
    val = document.createElement("span")
    val.className = "kpi-value"
    val.textContent = value_text
    tile.appendChild(lbl)
    tile.appendChild(val)
    return tile


async def _run_analytics() -> None:
    _sync_analytics_preset_pills()
    _sync_segmented_radios("analytics_tag_mode")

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

    count_badge = _el("#analytics-count-badge")
    count_badge.textContent = "1 entry" if len(rows) == 1 else f"{len(rows)} entries"

    summary = core.summarize_analytics(rows, current_user.id)
    kpis_el = _el("#analytics-kpis")
    summary_el = _el("#analytics-summary")
    cons_el = _el("#analytics-consolidated")
    kpis_el.innerHTML = ""
    summary_el.innerHTML = ""

    if not summary:
        kpis_el.setAttribute("hidden", "")
        p = document.createElement("p")
        p.className = "muted-label"
        p.textContent = "No matching expenses."
        summary_el.appendChild(p)
        cons_el.textContent = ""
    else:
        table = document.createElement("table")
        table.className = "summary-table"
        thead = document.createElement("thead")
        head_tr = document.createElement("tr")
        for idx, col_title in enumerate(("Currency", "Count", "Total spend", "Your share")):
            th = document.createElement("th")
            if idx > 0:
                th.className = "num-col"
            th.textContent = col_title
            head_tr.appendChild(th)
        thead.appendChild(head_tr)
        table.appendChild(thead)

        tbody = document.createElement("tbody")
        total_pairs = []
        share_pairs = []
        for row in summary:
            tr = document.createElement("tr")

            td_ccy = document.createElement("td")
            strong = document.createElement("strong")
            strong.textContent = str(row["currency"])
            td_ccy.appendChild(strong)
            tr.appendChild(td_ccy)

            td_cnt = document.createElement("td")
            td_cnt.className = "num-col"
            td_cnt.textContent = str(row["count"])
            tr.appendChild(td_cnt)

            td_tot = document.createElement("td")
            td_tot.className = "num-col"
            td_tot.textContent = core.format_money(row["total_cents"], row["currency"])
            tr.appendChild(td_tot)

            td_shr = document.createElement("td")
            td_shr.className = "num-col"
            td_shr.textContent = core.format_money(row["your_share_cents"], row["currency"])
            tr.appendChild(td_shr)

            tbody.appendChild(tr)
            total_pairs.append((row["currency"], int(row["total_cents"])))
            share_pairs.append((row["currency"], int(row["your_share_cents"])))
        table.appendChild(tbody)
        summary_el.appendChild(table)

        base = _base_currency()
        tot_base, missing = core.consolidate_amounts(total_pairs, base, fx_rates)
        shr_base, _ = core.consolidate_amounts(share_pairs, base, fx_rates)
        if not missing:
            kpis_el.appendChild(
                _build_kpi_tile(f"Total spend ({base})", core.format_money(tot_base, base))
            )
            kpis_el.appendChild(
                _build_kpi_tile(
                    f"Your share ({base})", core.format_money(shr_base, base), accent=True
                )
            )
            kpis_el.removeAttribute("hidden")

            label = (
                f"Consolidated ({base}): Total {core.format_money(tot_base, base)} · "
                f"Your share {core.format_money(shr_base, base)}"
            )
            if fx_date:
                label += f" (ECB {fx_date})"
            cons_el.textContent = label
        else:
            kpis_el.setAttribute("hidden", "")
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
    email = str(prof.get("email") or (current_user.email if current_user else "—"))
    display_name = str(prof.get("display_name") or "—")
    _el("#user-email").textContent = email
    _el("#user-display-name").textContent = display_name
    _el("#user-avatar").textContent = core.extract_initials(
        display_name if display_name != "—" else email
    )
    _el("#backend-mode").textContent = active_backend.mode
    _el("#runtime-info").textContent = f"Splitdumb · MicroPython {sys.version.split()[0]}"
    _populate_currency_select(_el("#settings-base-currency"), _base_currency())
    _render_header_user()

    fx_note = _el("#settings-fx-note")
    if fx_date:
        fx_note.textContent = (
            f"Ledger balances stay exact per currency; summaries use ECB rates ({fx_date})."
        )
    else:
        fx_note.textContent = (
            "Ledger balances stay exact per currency; consolidated totals use ECB daily rates."
        )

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
        lines_el.innerHTML = ""
        span = document.createElement("span")
        span.className = "muted-label"
        span.textContent = "Balance unavailable"
        lines_el.appendChild(span)
    list_el = _el("#expenses-list")
    if not feed_expenses and not str(list_el.innerHTML).strip():
        _render_expense_list(
            "#expenses-list",
            [],
            "Could not load expenses. Tap Expenses to retry.",
        )


async def _enter_signed_in(user: backend.User) -> None:
    global current_user
    current_user = user
    _render_header_user()
    _show_top_view("app-view")
    _show_screen("expenses")
    _render_sync_status()
    try:
        flushed = 0
        if (
            hasattr(active_backend, "flush_outbox")
            and _backend_has_pending()
            and _is_browser_online()
        ):
            res = await active_backend.flush_outbox()
            flushed = int(res.get("flushed", 0))
            if res.get("error"):
                _set_app_error(f"Sync failed: {res['error']}")
        await _refresh_home()
        if flushed > 0:
            word = "change" if flushed == 1 else "changes"
            _show_toast(f"Synced {flushed} offline {word}")
    except Exception as exc:
        _set_app_error(f"Failed to load data: {exc}")
        _clear_loading_spinners_on_error()
        _render_sync_status()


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

    try:
        _set_boot_stage("Starting Python…")
        _register_global_listeners()
        win = _win()
        hostname = str(win.location.hostname)
        search = str(win.location.search)
        active_backend = backend.create_backend(hostname, search)

        if active_backend.mode == "local":
            _el("#local-mode-banner").removeAttribute("hidden")

        _set_boot_stage("Restoring session…")
        try:
            user = await active_backend.get_user()
        except Exception as exc:
            _enter_signed_out()
            _set_login_error(f"Could not check session: {exc}")
            return

        if user is not None:
            _set_boot_stage("Loading data…")
            await _enter_signed_in(user)
        else:
            _enter_signed_out()
    except Exception as exc:
        _set_boot_stage(f"Init failed: {exc}", is_error=True)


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


@when("click", "#expenses-refresh-btn")
@when("click", "#analytics-refresh-btn")
@when("click", "#sync-status-pill")
@when("click", "#settings-sync-btn")
async def on_manual_refresh(event) -> None:
    event.preventDefault()
    await _sync_data(manual=True, show_toast=True)


@when("click", "#nav-expenses")
async def on_nav_expenses(event) -> None:
    event.preventDefault()
    _show_screen("expenses")
    await _sync_data(manual=True, show_toast=False)


@when("click", "#nav-analytics")
async def on_nav_analytics(event) -> None:
    global all_tags
    event.preventDefault()
    _show_screen("analytics")
    try:
        all_tags = await active_backend.get_all_tags()
        if analytics_selected_tags:
            valid_tags = set(all_tags)
            analytics_selected_tags[:] = [t for t in analytics_selected_tags if t in valid_tags]
    except Exception:
        pass
    _render_analytics_tag_picker()
    await _run_analytics()


@when("click", "#nav-settings")
@when("click", "#header-user-pill")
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


@when("click", "#payer-pills")
def on_payer_pill_click(event) -> None:
    btn = _closest(event, "[data-payer-id]")
    if btn is None:
        return
    payer_id = str(btn.getAttribute("data-payer-id"))
    _el("#exp-paid-by").value = payer_id
    _clear_form_error()
    _update_split_ui()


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
    _flush_pending_resume_sync()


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
    was_edit = editing_expense_id is not None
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

        saved_offline = False
        if editing_expense_id is None:
            created = await active_backend.create_expenses([payload], created_by=current_user.id)
            saved_offline = any(bool(r.get("_pending")) for r in (created or []))
        else:
            updated = await active_backend.update_expense(editing_expense_id, payload)
            saved_offline = bool((updated or {}).get("_pending"))

        last_used_currency = currency
        _show_screen(return_screen)
        await _refresh_home()
        if return_screen == "analytics":
            _render_analytics_tag_picker()
            await _run_analytics()
        if saved_offline:
            _show_toast("Saved offline · will sync when online")
        else:
            _show_toast("Changes saved" if was_edit else "Expense added")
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
    if not _win().confirm("Delete this entry? This cannot be undone."):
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
        st = _backend_sync_status()
        if not st.get("online", True):
            _show_toast("Deleted offline · will sync when online")
        else:
            _show_toast("Entry deleted")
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


@when("click", "#settle-dialog")
def on_settle_backdrop_click(event) -> None:
    if _closest(event, ".settle-modal-card") is None:
        _el("#settle-dialog").close()


@when("close", "#settle-dialog")
def on_settle_dialog_closed(event) -> None:
    _flush_pending_resume_sync()


@when("click", "#settle-confirm-btn")
async def on_settle_confirm(event) -> None:
    global _pending_resume_sync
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
        saved_offline = False
        if entries:
            created = await active_backend.create_expenses(entries, created_by=current_user.id)
            saved_offline = any(bool(r.get("_pending")) for r in (created or []))
        _pending_resume_sync = False
        _el("#settle-dialog").close()
        await _refresh_home()
        settled_ccys = ", ".join(selected)
        if saved_offline:
            _show_toast(f"Settled {settled_ccys} (offline · will sync)")
        else:
            _show_toast(f"Settled {settled_ccys}")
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
    start, end = _preset_bounds(preset, _today_iso())
    _el("#analytics-from").value = start
    _el("#analytics-to").value = end
    await _run_analytics()


@when("change", "#analytics-from")
@when("change", "#analytics-to")
async def on_analytics_date_change(event) -> None:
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
        _render_settings()
        _render_sync_status()
        st = _backend_sync_status()
        if not st.get("online", True):
            _show_toast(f"Base currency set to {new_base} (offline · will sync)")
        else:
            _show_toast(f"Base currency set to {new_base}")
    except Exception as exc:
        _set_app_error(f"Could not save base currency: {exc}")


@when("change", "#local-user-select")
async def on_local_user_change(event) -> None:
    if active_backend is not None and active_backend.mode == "local":
        selected_id = str(_el("#local-user-select").value)
        user = active_backend.switch_user(selected_id)
        await _enter_signed_in(user)
        _show_toast(f"Acting as {_my_profile().get('display_name') or user.email}")


@when("click", "#signout-btn")
async def on_sign_out(event) -> None:
    pending = int(_backend_sync_status().get("pending_count", 0))
    if pending > 0:
        word = "change" if pending == 1 else "changes"
        if not _win().confirm(
            f"You have {pending} unsynced {word} stored on this device. "
            "Signing out will discard them. Sign out anyway?"
        ):
            return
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
