"""Browser UI glue running in PyScript (MicroPython)."""

import asyncio
import sys

from pyscript import document, when, window

import backend
import core

active_backend = None


def _el(selector: str):
    return document.querySelector(selector)


def _show_view(view_id: str) -> None:
    for name in ("loading-view", "login-view", "app-view"):
        el = _el(f"#{name}")
        if name == view_id:
            el.removeAttribute("hidden")
        else:
            el.setAttribute("hidden", "")


def _set_status(text: str, busy: bool = False) -> None:
    status = _el("#runtime-status")
    status.textContent = text
    if busy:
        status.setAttribute("aria-busy", "true")
    else:
        status.removeAttribute("aria-busy")


def _show_login_error(message: str | None) -> None:
    err_el = _el("#login-error")
    if message:
        err_el.textContent = message
        err_el.removeAttribute("hidden")
    else:
        err_el.textContent = ""
        err_el.setAttribute("hidden", "")


def _render_signed_in(user: backend.User) -> None:
    _el("#welcome-text").textContent = core.greet(user.email)
    _el("#user-email").textContent = user.email
    _el("#backend-mode").textContent = active_backend.mode
    _el("#runtime-info").textContent = f"MicroPython {sys.version.split()[0]}"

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
            opt.textContent = mock_user.email
            if mock_user.id == user.id:
                opt.selected = True
            select.appendChild(opt)
    else:
        switcher.setAttribute("hidden", "")
        signout_btn.removeAttribute("hidden")

    _set_status(user.email, busy=False)
    _show_view("app-view")


def _render_signed_out() -> None:
    _show_login_error(None)
    _el("#password-input").value = ""
    _set_status("Signed out", busy=False)
    _show_view("login-view")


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
        _render_signed_out()
        _show_login_error(f"Could not check session: {exc}")
        return

    if user is not None:
        _render_signed_in(user)
    else:
        _render_signed_out()


@when("submit", "#login-form")
async def on_login(event) -> None:
    event.preventDefault()
    _show_login_error(None)

    email = str(_el("#email-input").value).strip()
    password = str(_el("#password-input").value)
    btn = _el("#login-btn")
    btn.disabled = True
    btn.setAttribute("aria-busy", "true")

    try:
        user = await active_backend.sign_in(email, password)
        _render_signed_in(user)
    except Exception as exc:
        _show_login_error(str(exc))
    finally:
        btn.disabled = False
        btn.removeAttribute("aria-busy")


@when("click", "#signout-btn")
async def on_sign_out(event) -> None:
    btn = _el("#signout-btn")
    btn.disabled = True
    btn.setAttribute("aria-busy", "true")
    try:
        await active_backend.sign_out()
        _render_signed_out()
    except Exception as exc:
        _set_status(f"Sign-out error: {exc}", busy=False)
    finally:
        btn.disabled = False
        btn.removeAttribute("aria-busy")


@when("change", "#local-user-select")
def on_local_user_change(event) -> None:
    if active_backend is not None and active_backend.mode == "local":
        selected_id = str(_el("#local-user-select").value)
        user = active_backend.switch_user(selected_id)
        _render_signed_in(user)


init_task = asyncio.create_task(init())
