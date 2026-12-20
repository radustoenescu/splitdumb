# Splitdumb — Implementation, Extension & Operations Reference

This document is the technical reference for coding agents and maintainers working on **Splitdumb**. Read this alongside [spec_large.md](file:///home/radu/prj/splitdumb/spec_large.md) before modifying schema, backend adapters, or browser Python code.

---

## 1. Architecture Overview

Splitdumb is a **zero-build, static Progressive Web App (PWA)** written in Python that runs directly inside the browser via WebAssembly:

```text
Browser (GitHub Pages: https://radu.ro/splitdumb/ or http://localhost:8000/)
 ├── index.html + style.css + Pico.css v2 (CDN)
 ├── @supabase/supabase-js@2 (UMD CDN -> window.supabase)
 └── PyScript 2026.7.2 (MicroPython WASM runtime, type="mpy")
      ├── app.py      (DOM controller, screens, event handlers)
      ├── backend.py  (SupabaseBackend | LocalBackend adapter)
      ├── fx.py       (Frankfurter ECB daily FX fetcher + localStorage cache)
      ├── config.py   (Pure Python constants + mode resolution)
      └── core.py     (Pure Python money, split, tag, balance, analytics, date math)
```

- **No JS bundler, no application server:** Static files are served directly from the repository root by GitHub Pages (or `python -m http.server` locally).
- **`uv` role:** `uv` manages the **local CPython 3.12 dev environment** (`pytest`, `ruff`, local HTTP server). It does *not* bundle or ship packages into the browser MicroPython runtime.

### File Map

| File | Runs In | Responsibility |
|---|---|---|
| `index.html` | Browser | Semantic HTML shell, CDN imports (Pico.css, Supabase JS, PyScript), all 4 screens + Settle `<dialog>`, iOS PWA tags |
| `style.css` | Browser | Pico.css overrides, mobile safe-area padding, expense cards, tag chips, balance colors |
| `pyscript.json` | Browser (PyScript) | Maps local `.py` modules (`config.py`, `core.py`, `fx.py`, `backend.py`) into MicroPython's virtual filesystem |
| `sw.js` | Browser (Service Worker) | Network-first (3.5s timeout) app shell cache + pinned CDN runtime cache (`WARM_RESOURCES` warming) for offline cold-starts without breaking deploy auto-updates |
| `manifest.json`, `apple-touch-icon.png`, `icon-512.png` | Browser / iOS | Standalone PWA configuration and PNG icons (iOS Safari ignores SVG for `apple-touch-icon`) |
| `config.py` | **Both** (MicroPython & CPython) | Supabase URL & publishable key, currency list, local mock users, `resolve_mode(hostname, search)` |
| `core.py` | **Both** (MicroPython & CPython) | Pure domain logic: integer cents parsing/formatting, split basis-point math, tag normalization, balance & settlement calculation, analytics filtering, FX math, calendar date math |
| `fx.py` | Browser (MicroPython) | Fetches daily rates from `https://api.frankfurter.dev/v1/latest?base=<CCY>` via `pyscript.fetch`, cached per day in `localStorage` |
| `backend.py` | Browser (`SupabaseBackend`) & Both (`LocalBackend`, `OfflineSyncBackend`) | Unified async auth + data interface plus `OfflineSyncBackend` localStorage read cache, client-UUID idempotent upserts, and FIFO mutation outbox |
| `app.py` | Browser (MicroPython) | View state, DOM rendering, delegated `@when` event handlers, pagination, settle dialog |
| `supabase/schema.sql` | Supabase Postgres 17 | Idempotent DDL: `profiles`, `expenses`, triggers, indexes, RLS policies, `get_balances()` & `get_all_tags()` RPCs |
| `tests/test_*.py` | Local CPython (`pytest`) | Unit tests for `config.py`, `core.py`, and `LocalBackend` |

---

## 2. Critical MicroPython & PyScript Rules

Future changes **will break in the browser** even if `pytest` passes locally if these constraints are violated:

1. **Keep `core.py` and `config.py` 100% pure Python with MicroPython-safe stdlib:**
   - **Do NOT import** `decimal`, `uuid`, `dataclasses`, `urllib.parse`, `typing` runtime helpers (annotations like `list[dict]` / `str | None` are fine in MicroPython, or basic imports, but avoid `TypedDict`/`Protocol`/`dataclass`), `datetime.fromisoformat`, or `re.fullmatch` (MicroPython's `re` lacks `fullmatch`).
   - Use integer cents (`int`), basis points (`0..10000`), plain classes/dicts, and the string/date helpers in `core.py`.
   - Never import `pyscript` at the top level of modules tested by `pytest` (`backend.py` imports `pyscript` lazily inside methods/initializers when no mock storage is injected).

2. **Register every new `.py` module in `pyscript.json`:**
   - MicroPython in WASM cannot discover files on the HTTP server automatically. Every `.py` file imported directly or transitively by `app.py` **must** appear in `pyscript.json` under `"files"`:
     ```json
     {
       "files": {
         "./config.py": "./config.py",
         "./core.py": "./core.py",
         "./fx.py": "./fx.py",
         "./backend.py": "./backend.py"
       }
     }
     ```

3. **Always use relative `./` asset paths:**
   - In production, the app is hosted at a subpath (`https://radu.ro/splitdumb/`, routed automatically by GitHub Pages because `radustoenescu.github.io` owns `radu.ro`).
   - Always reference local files as `./style.css`, `./app.py`, `./manifest.json`, `./apple-touch-icon.png` — never `/style.css`, which would 404 against `https://radu.ro/style.css`.

4. **Cross the JS ↔ MicroPython FFI boundary safely (no Pyodide-isms!):**
   - **Never use trailing-underscore keyword escapes (like `.from_`, `.in_`, `.or_`):** Pyodide's `JsProxy` automatically strips a trailing underscore (`client.from_` → `client.from`), **MicroPython's `JsProxy` does NOT** (`'JsProxy' object has no attribute 'from_'`). Always use `getattr(js_obj, "from")(...)` (wrapped by `self._table(name)` in `backend.py`).
   - **Normalize custom JS Thenables with `window.Promise.resolve(...)`:** `@supabase/postgrest-js` query builders are custom Thenables rather than `instanceof Promise`; always await them via `_await_js(query)` in `backend.py`.
   - **Use DOM `NodeList.length` and `NodeList.item(i)`** when iterating `document.querySelectorAll(...)` results in `app.py` rather than Python `len()` / `[]` indexing.
   - In `backend.py`, all payloads passed into `supabase-js` use `_py_to_js(val)` (`window.JSON.parse(json.dumps(val))`) and all returned `response.data` payloads use `_js_to_py(val)` (`json.loads(str(window.JSON.stringify(val)))`).
   - Always check JS nullable fields with `_is_nullish(val)` (which uses `pyscript.ffi.is_none` instead of calling `.toString()` on JS arrays/objects).

5. **Async tasks & DOM event delegation in `app.py`:**
   - Keep a global reference to startup and background UI coroutines (`init_task = asyncio.create_task(init())`, `_toast_task = asyncio.create_task(...)`, `_auto_sync_task`) and to `ffi.create_proxy(...)` callbacks (`_event_proxies`) so MicroPython's GC cannot collect in-flight tasks or DOM listeners.
   - For dynamically rendered elements (expense rows, tag chips, payer pills, date preset buttons), attach a single `@when("click", "#container")` handler and inspect `_closest(event, "[data-...]")`. Do not dynamically register `@when` inside render loops.
   - **Never call WebIDL `EventTarget` or `WindowOrWorkerGlobalScope` timer methods directly across MicroPython's `window` / `WindowProxy`:** In PyScript's MicroPython runtime, `from pyscript import window` is the top-level `js` global module (`mp_module_js`), so `window.addEventListener(...)` throws `TypeError: Illegal invocation` (use `win = document.defaultView` for `addEventListener`/`scrollTo`/`confirm`), and `win.setTimeout(...)` / `win.clearTimeout(...)` across MicroPython `JsProxy` also throws `TypeError: Illegal invocation` due to WebIDL receiver brand checks (use `asyncio.sleep(...)` in Python or plain JS arrow-function helpers like `window._sdRaceTimeout` in `index.html`).

---

## 3. Dual-Backend Contract & Storage Keys

### Mode Resolution (`config.resolve_mode`)
- **Default:** `"supabase"` everywhere (including `http://localhost:8000/`).
- **Local opt-in:** `http://localhost:8000/?mode=local` (or `127.0.0.1`) activates `LocalBackend` and displays `#local-mode-banner`.
- **Production safety guardrail:** Any hostname other than `localhost` / `127.0.0.1` unconditionally resolves to `"supabase"`, even if `?mode=local` is present in the URL.

### Backend Interface (`backend.py`)
Any new backend method **must** be added to both `SupabaseBackend` and `LocalBackend` with identical return shapes:

- **Auth:** `get_user() -> User | None`, `sign_in(email, password) -> User`, `sign_out() -> None`
- **Profiles:** `get_profiles() -> list[dict]`, `update_base_currency(user_id, base_currency) -> None`
- **Aggregates:** `get_balances(user_id) -> list[dict]`, `get_all_tags() -> list[str]`
- **Expenses:**
  - `list_initial_expenses(since_date, min_limit=25) -> list[dict]`
  - `list_expenses_in_range(date_from, date_to) -> list[dict]`
  - `has_expenses_before(before_date) -> bool`
  - `query_analytics_expenses(selected_tags, tag_mode, date_from, date_to) -> list[dict]`
  - `get_expense(expense_id) -> dict | None`
  - `create_expenses(entries, created_by) -> list[dict]`
  - `update_expense(expense_id, updates) -> dict`
  - `delete_expense(expense_id) -> None`

### Browser `localStorage` Keys
| Key | Used By | Purpose |
|---|---|---|
| `sb-hwtnzpdsaqccahidazgc-auth-token` | `@supabase/supabase-js` | Persisted JWT access + refresh token (`autoRefreshToken: true`) |
| `splitdumb_auth_user_<mode>` | `OfflineSyncBackend` | Cached `{id, email}` for offline cold-starts when access JWT is expired |
| `splitdumb_cache_v1_<mode>_<uid>` | `OfflineSyncBackend` | Last-known server snapshot (`profiles`, `server_balances`, `server_tags`, `expenses`) |
| `splitdumb_outbox_v1_<mode>_<uid>` | `OfflineSyncBackend` | Persistent FIFO queue of coalesced offline ops (`upsert`, `update`, `delete`, `base_currency`) |
| `splitdumb_fx_cache_<CCY>` | `fx.py` | Cached daily Frankfurter ECB rates `{fetched_on, date, rates}` |
| `splitdumb_local_user_id` | `LocalBackend` | Currently active mock user ID in `?mode=local` |
| `splitdumb_local_profiles` | `LocalBackend` | Mock 2-user `profiles` rows |
| `splitdumb_local_expenses` | `LocalBackend` | Local JSON array of expense rows |
| `splitdumb_local_seq` | `LocalBackend` | Monotonic ID counter for local expense IDs |

---

## 4. Database, Ledger Math & Security (Supabase)

- **Project Ref:** `hwtnzpdsaqccahidazgc` (`eu-west-1`, Postgres 17)
- **URL:** `https://hwtnzpdsaqccahidazgc.supabase.co`
- **Frontend Key:** Publishable key (`sb_publishable_...`) in `config.py`. **Never** place a `service_role` / `sb_secret_...` key anywhere in the repository.

### Unified Ledger & Settlement Math
Both regular expenses and settlements live in `public.expenses`:
- `amount_cents` (`BIGINT > 0`): total paid in integer cents (`100` = `1.00`).
- `paid_by` (`UUID` → `profiles.id`): who paid the money.
- `owed_cents` (`BIGINT`, `0..amount_cents`): exact integer cents owed to `paid_by` by the *other* user (rounded once on save via `core.compute_owed_cents`).
- **Balance query (`public.get_balances()` and `core.compute_balances()`):**
  $$\text{net\_cents}(U, C) = \sum_{e \in \text{expenses}(C)} \begin{cases} +e.\text{owed\_cents} & \text{if } e.\text{paid\_by} = U \\ -e.\text{owed\_cents} & \text{otherwise} \end{cases}$$
  - `net_cents > 0`: user `U` **is owed** money.
  - `net_cents < 0`: user `U` **owes** money.
  - Settling currency `C` inserts a row with `paid_by = debtor` (the user with `net_cents < 0`), `amount_cents = owed_cents = abs(net_cents)`, `split_mode = 'full'`, `other_share_bps = 10000`, `is_settlement = true`, `tags = ['settlement']`, which brings `net_cents` to `0` with no special-case SQL branches.

### Database Constraints & RLS
- `expenses_settlement_invariants`: Postgres `CHECK` constraint guaranteeing regular expenses never contain `'settlement'` in `tags`, and settlement rows always have `'settlement' = ANY(tags)`, `split_mode = 'full'`, `other_share_bps = 10000`, and `owed_cents = amount_cents`.
- **RLS:** Enabled on `public.profiles` and `public.expenses`. All policies target `TO authenticated` and use `(select auth.uid())` for Postgres initplan caching. `expenses` policies verify membership in `public.profiles` and enforce `created_by = (select auth.uid())` on `INSERT`.
- **RPCs & Triggers:**
  - `public.get_balances()` and `public.get_all_tags()` are `SECURITY INVOKER` with `set search_path = ''` so RLS always applies.
  - `public.handle_new_user()` (trigger on `auth.users`) is `SECURITY DEFINER` with `set search_path = ''` and has `EXECUTE` revoked from `public, anon, authenticated` so it cannot be called over the Data API.

---

## 5. Local Development & Verification Commands

```bash
# 1. Sync dev dependencies (pytest, ruff)
uv sync

# 2. Run unit test suite
uv run pytest -v

# 3. Run linter (line-length 100, rules E/F/I/UP)
uv run ruff check .

# 4. Validate JSON configs and Python syntax
uv run python -c 'import json, py_compile
json.load(open("pyscript.json")); json.load(open("manifest.json"))
for f in ("config.py", "core.py", "fx.py", "backend.py", "app.py"):
    py_compile.compile(f, doraise=True)'

# 5. Start local static HTTP server (PyScript will NOT run over file://)
uv run python -m http.server 8000
```

- Test against **live Supabase**: http://localhost:8000/
- Test against **offline `LocalBackend`**: http://localhost:8000/?mode=local (use **Settings → Act as local user** to flip between User 1 and User 2 and verify balances invert symmetrically).

---

## 6. Playbooks for Extending the App

### Adding or Modifying Domain Logic
1. Implement pure functions in `core.py` (keep free of browser/CPython-only imports).
2. Add unit tests in `tests/test_core.py` and run `uv run pytest` + `uv run ruff check .`.

### Adding a New Python File
1. Create `<module>.py` at repo root.
2. Add `"./<module>.py": "./<module>.py"` to `"files"` in `pyscript.json`.
3. Verify `pyscript.json` parses cleanly and test loading in the browser (check DevTools Network tab for `200 OK` on `<module>.py`).

### Changing the Database Schema or Adding an RPC
1. Update `supabase/schema.sql` first so the checked-in schema stays authoritative and idempotent.
2. Apply the DDL to project `hwtnzpdsaqccahidazgc` via Supabase MCP `apply_migration` (never leave ad-hoc DDL untracked).
3. If adding a new table or RPC:
   - Enable RLS and add `TO authenticated` policies using `(select auth.uid())`.
   - Prefer `SECURITY INVOKER` + `set search_path = ''` on functions; if a trigger requires `SECURITY DEFINER`, immediately `revoke execute on function ... from public, anon, authenticated;`.
   - Add explicit `grant` statements for `authenticated`.
4. Run Supabase MCP `get_advisors` (`security` and `performance`) and resolve any new warnings.
5. Update **both** `SupabaseBackend` and `LocalBackend` in `backend.py`, and add unit tests in `tests/test_backend.py`.

### Adding UI Controls or a New Screen
1. Add semantic HTML in `index.html` (Pico.css v2 + `style.css` design tokens `--sd-*` support both light and `prefers-color-scheme: dark` automatically; keep `[hidden] { display: none !important; }` intact and keep mobile form inputs `>= 1rem` / `16px` to prevent iOS Safari focus zoom).
2. Register any new top-level screen in `_show_screen()` inside `app.py` (which sets `body[data-screen="<screen>"]` — used on mobile `<= 640px` to hide the fixed bottom `#app-nav` dock while `data-screen="form"` is active).
3. Use delegated `@when` handlers on static container IDs for dynamic lists/chips/segmented pills, and use `_show_toast("...")` for non-blocking action confirmations.

---

## 7. Debugging & Operations

### Troubleshooting Common Errors
- **`'JsProxy' object has no attribute 'from_'` (or similar trailing-underscore attribute error):**
  - MicroPython's `JsProxy` does not strip trailing underscores for Python reserved keywords. Use `getattr(js_obj, "from")(...)` (or `self._table(...)` in `SupabaseBackend`), never `js_obj.from_(...)`.
- **Stuck on "Loading…" or "Starting Python runtime…":**
  - Open Chrome/Safari DevTools Console. A Python syntax error, missing `pyscript.json` entry (`ImportError`), or blocked CDN script (`core.js` / `supabase-js`) will print a traceback there.
  - Ensure you are serving over `http://` or `https://`, not `file://`.
- **404 for `app.py` / `pyscript.json` on `radu.ro/splitdumb/`:**
  - An asset path used a leading `/` instead of `./`, or GitHub Pages hasn't finished its ~60s branch deploy yet.
- **Supabase `new row violates row-level security policy` on insert:**
  - Verify the logged-in user has a matching row in `public.profiles` (`select * from public.profiles;`) and that `created_by` equals `auth.uid()`.
- **Supabase `violates check constraint "expenses_settlement_invariants"`:**
  - Regular expenses (`is_settlement = false`) cannot include `"settlement"` in `tags`.
  - Settlement expenses (`is_settlement = true`) must include `"settlement"` in `tags`, `split_mode = 'full'`, `other_share_bps = 10000`, and `owed_cents = amount_cents`.
- **Consolidated base-currency total says "unavailable":**
  - `api.frankfurter.dev` covers ~30 major ECB-tracked currencies (`EUR`, `RON`, `USD`, `GBP`, `CHF`, `PLN`, `HUF`, `JPY`, etc.). If offline with an empty `localStorage` cache or using an unlisted currency code, exact per-currency balances still function normally while FX coercion gracefully degrades.

### Operating Users & Production Deployment
- **Updating user display names:** Friendly names shown in *"Paid by"* and *"Settle"* come from `public.profiles.display_name`. Update them via SQL / Table Editor:
  ```sql
  update public.profiles set display_name = 'Radu' where email = 'radu.stoe@gmail.com';
  update public.profiles set display_name = 'Roxana' where email = 'roxana.c.angheloiu@gmail.com';
  ```
- **Adding/replacing one of the 2 users:** Keep **"Allow new users to sign up" disabled** in Supabase Auth. Create users manually in **Authentication → Users** (with *Auto Confirm User* checked); the `on_auth_user_created` trigger automatically populates `public.profiles`.
- **iOS Home Screen PWA notes:**
  - iOS isolates `localStorage` between Safari and a pinned Home Screen icon — sign in once *inside* the pinned app.
  - WebKit may evict `localStorage` after 7+ consecutive days without opening the app; standard `autocomplete="username"` / `autocomplete="current-password"` attributes on `#login-form` allow 1-tap Face ID re-entry via iOS Keychain if eviction ever occurs.
  - iOS aggressively caches `apple-touch-icon.png` and `manifest.json`; if changing the icon, delete and re-add the Home Screen shortcut.
- **Deploying changes:** Commit and push to `main` on `git@github.com:radustoenescu/splitdumb.git`. GitHub Pages deploys automatically to `https://radu.ro/splitdumb/` in ~1 minute with zero build step.
