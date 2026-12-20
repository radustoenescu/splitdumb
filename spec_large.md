# Splitdumb — v1 Specification

## 1. Overview & Constraints
- **Purpose:** Minimal, serverless two-person expense tracker and bill splitter.
- **Users:** Strictly **2 authenticated users** (no public signups, no multi-user groups).
- **Stack:** Static PWA hosted on GitHub Pages (`https://radu.ro/splitdumb/`), built with **PyScript (MicroPython)** + **Pico.css**, backed by **Supabase** (Auth + Postgres + RLS).
- **Local Dev Parity:** `SupabaseBackend` is the default; `LocalBackend` (`?mode=local`, restricted to `localhost` / `127.0.0.1`) runs unauthenticated against `localStorage` and mirrors the exact data contract and balance math.

---

## 2. Core Domain Rules

### 2.1 Money & Split Math
- **Integer minor units only (no floats):** All monetary values are stored and summed as integer cents (`100` = `1.00` major currency unit, 2 decimal places).
- **Payer + Other-User Share model:** Every entry records **who paid (`paid_by`)** and **how much the *other* user owes the payer (`owed_cents`)**:
  - **50/50 (`50%`):** `owed_cents = round(amount_cents / 2)`
  - **Payer owed full (`100%`):** `owed_cents = amount_cents`
  - **Custom percentage (`0%..100%`):** `other_share_bps` (`0..10000` basis points, e.g. `3333` = `33.33%`), `owed_cents = round(amount_cents * other_share_bps / 10000)`
  - *(Note: `0%` represents a personal expense logged solely for tag analytics; it has `0` effect on balances.)*
- **Rounding invariant:** `owed_cents` is rounded once at save time and persisted, ensuring zero rounding drift between UI and SQL.

### 2.2 Multi-Currency & FX Coercion
- **Explicit per-currency ledger:** Every expense has an explicit 3-letter ISO `currency` (e.g., `EUR`, `RON`, `USD`, `GBP`, `CHF`). Ledger balances are never auto-converted in the database, preventing historical FX drift after settlements.
- **Base currency coercion (UI only):**
  - Each user configures a preferred `base_currency` in their profile (default `EUR`).
  - The browser fetches daily exchange rates from a free, keyless public API (e.g., Frankfurter `https://api.frankfurter.dev/v1/latest?base=<CCY>`, cached in `localStorage` with timestamp fallback) **only** to display:
    1. Approximate consolidated net balance in `base_currency` alongside the exact per-currency balances.
    2. Coerced `base_currency` totals on the Analytics screen.
  - If offline or if an exotic currency isn't covered by the FX API, exact per-currency figures still work normally and the UI marks the consolidated estimate as unavailable/partial.

### 2.3 Balance Calculation (SQL-First)
- With only 2 users (`A` and `B`), balances require no debt-simplification graph.
- **Sign convention:** From user `U`'s perspective:
  - **Positive (`> 0`):** `U` is **owed** money.
  - **Negative (`< 0`):** `U` **owes** money.
  - Invariant: `balance(A, currency) == -balance(B, currency)`.
- **Uniform SQL formula (covers both expenses and settlements):**
  ```sql
  SELECT
    currency,
    SUM(CASE WHEN paid_by = :user_id THEN owed_cents ELSE -owed_cents END) AS net_cents
  FROM expenses
  GROUP BY currency
  HAVING SUM(CASE WHEN paid_by = :user_id THEN owed_cents ELSE -owed_cents END) <> 0;
  ```
- Exposed in Supabase via a `SECURITY INVOKER` SQL view or RPC (and mirrored identically in Python inside `LocalBackend`).

### 2.4 Settlements
- **Unified ledger entry:** Settling inserts regular row(s) into `expenses` rather than a separate table:
  - `title`: `settle-YYYY-MM-DDTHH:MM` (local timestamp at settlement creation)
  - `paid_by`: the user with the **negative** balance for that currency (the debtor paying back the creditor)
  - `amount_cents`: `abs(net_cents)` for that currency
  - `other_share_bps`: `10000` (`100%`), `owed_cents = amount_cents`
  - `tags`: automatically includes `"settlement"`
  - `is_settlement`: `true`
- **Multi-currency settle flow:** Tapping **Settle** opens a confirmation view/modal listing every currency with a non-zero balance as selectable checkboxes (all selected by default). Confirming inserts one settlement entry per selected currency in a single batch, zeroing each selected currency balance immediately.
- **Editing rules for settlements:**
  - **Editable:** `title`, `amount_cents` (keeps `owed_cents = amount_cents`), `currency`, `paid_by`, `expense_date`, additional tags, or **Delete** (to undo a settlement).
  - **Locked:** Split proportion (fixed at `100%`), `is_settlement` flag, and the `"settlement"` tag (cannot be removed).

### 2.5 Tags
- **Format:** Lowercase alphanumeric plus `-`, `_`, `@` — no spaces (`^[a-z0-9_@-]+$`). Uppercase input is auto-normalized to lowercase on entry.
- **Cardinality:** `0..N` tags per expense (deduplicated).
- **Ad-hoc creation & ergonomics:** New tags can be typed on the fly when adding/editing an expense; existing tags appear as tappable suggestion chips for quick mobile entry.
- **Reserved tag:** `"settlement"` is system-managed — auto-attached to settlements, non-removable from settlements, and rejected as a manual tag on non-settlement expenses.

---

## 3. Data Model & Security

### 3.1 `profiles` (2 rows)
| Column | Type | Notes |
|---|---|---|
| `id` | `UUID` (PK) | Matches `auth.users.id` |
| `email` | `TEXT NOT NULL` | User email |
| `display_name` | `TEXT NOT NULL` | Short friendly label (e.g., `"Radu"`, `"Partner"`) |
| `base_currency` | `TEXT NOT NULL` | 3-letter ISO code, default `'EUR'` |

### 3.2 `expenses`
| Column | Type | Notes |
|---|---|---|
| `id` | `UUID` (PK) | `gen_random_uuid()` |
| `title` | `TEXT NOT NULL` | Non-empty description (e.g., `"Groceries"`, `"settle-2026-12-19T18:30"`) |
| `amount_cents` | `BIGINT NOT NULL` | `CHECK (amount_cents > 0)` |
| `currency` | `TEXT NOT NULL` | 3-letter uppercase ISO code (`CHECK (currency ~ '^[A-Z]{3}$')`) |
| `paid_by` | `UUID NOT NULL` | FK → `profiles(id)` |
| `split_mode` | `TEXT NOT NULL` | `'equal'`, `'full'`, or `'custom'` (drives edit form state) |
| `other_share_bps` | `INTEGER NOT NULL` | `0..10000` (`5000` = 50%, `10000` = 100%) |
| `owed_cents` | `BIGINT NOT NULL` | `CHECK (owed_cents >= 0 AND owed_cents <= amount_cents)` |
| `expense_date` | `DATE NOT NULL` | Defaults to `CURRENT_DATE` |
| `tags` | `TEXT[] NOT NULL` | Defaults to `'{}'`; GIN-indexed for tag filtering |
| `is_settlement` | `BOOLEAN NOT NULL` | Defaults to `false`; enforces `'settlement' = ANY(tags)` when `true` |
| `created_by` | `UUID NOT NULL` | FK → `profiles(id)`, defaults to `auth.uid()` |
| `created_at` | `TIMESTAMPTZ NOT NULL` | `now()` |
| `updated_at` | `TIMESTAMPTZ NOT NULL` | Auto-updated timestamp |

**Indexes:**
- `(expense_date DESC, created_at DESC)` for feed pagination and date-range queries.
- `GIN (tags)` for Analytics `AND` (`@>`) / `OR` (`&&`) tag queries.

### 3.3 Row Level Security (RLS)
- RLS enabled on `profiles` and `expenses`; public user signups disabled in Supabase Auth.
- Policies use `TO authenticated` and verify `(SELECT auth.uid()) IN (SELECT id FROM public.profiles)` for `SELECT`, `INSERT`, `UPDATE`, and `DELETE`, plus `created_by = (SELECT auth.uid())` on `INSERT`.

---

## 4. Screens & UX Flows

Persistent top navigation / tab bar once signed in: **Expenses** | **Analytics** | **Settings / Sign out** (base currency picker & user indicator).

### 4.1 Expenses Screen (Home)
- **Balance Header Card:**
  - Shows exact per-currency net balances for the logged-in user (e.g., *"You are owed 50.00 EUR · You owe 120.00 RON"*, or *"All settled up"* when empty).
  - Shows approximate consolidated net balance in `base_currency` when multiple currencies are active or differ from `base_currency`.
  - Primary actions: **+ Add Expense** button and **Settle** button (disabled when all currency balances are `0`).
- **Settle Confirmation Dialog:**
  - Lists each non-zero currency balance with a checkbox (all checked by default) showing who pays whom and exact amount.
  - **Confirm Settle** creates the selected `settle-<datetime>` rows and refreshes balances and feed.
- **Expenses Feed & Pagination:**
  - Ordered by `expense_date DESC, created_at DESC`.
  - Initial load fetches the **most recent 25 entries (or last 30 days, whichever returns more)** so quiet weeks never show a blank screen.
  - Scrolling down (via `IntersectionObserver` sentinel) **or** tapping **"Load older"** fetches older entries **one calendar month at a time**.
  - Each row displays: title, date, payer, total amount + currency, user's net impact (*"+25.00 EUR"*, *"-50.00 RON"*, or *"no balance impact"*), and tag chips (`settlement` rows visually distinguished).
  - Tapping any row opens **Edit Expense**.

### 4.2 Add Expense Screen
- **Fields:**
  - **Title** (required text)
  - **Amount** (decimal input, parsed to `amount_cents > 0`) & **Currency** selector (quick list of common currencies + last-used currency preselected)
  - **Date** (date picker, defaults to today)
  - **Paid by** (`[Me | Partner]`, defaults to logged-in user)
  - **Split** (`[50/50 | Owed full (100%) | Custom %]` — when `Custom %` is selected, shows percentage input `0..100%` for the other user's share and a live preview of exact `owed_cents`)
  - **Tags** (ad-hoc tag input validating `[a-z0-9_@-]` + tappable chips of existing non-`settlement` tags)
- **Actions:** **Save** (returns to Expenses feed) and **Cancel**.

### 4.3 Edit Expense Screen
- Pre-populated with the selected expense's fields.
- **Regular expense:** All fields editable; cannot manually add the reserved `"settlement"` tag.
- **Settlement expense (`is_settlement = true`):**
  - Split mode/percentage is locked to `100%` (`owed_cents` tracks `amount_cents` automatically).
  - `"settlement"` tag chip is locked (non-removable), while extra tags, title, amount, currency, payer, and date remain editable.
- **Delete button** (with confirmation prompt) removes the entry and returns to Expenses feed.

### 4.4 Analytics Screen
- **Filters:**
  - **Tags:** Multi-select from existing tags + **`AND` / `OR`** match mode toggle (`AND` = expense has all selected tags; `OR` = expense has any selected tag; empty selection = all tags).
  - **Date range:** `From` and `To` dates (with quick presets: *This month*, *Last month*, *Last 3 months*, *All time*).
  - **Settlement handling:** Entries with `is_settlement = true` are **excluded by default** so repayments never inflate spending totals; they are included only when `"settlement"` is explicitly selected in the tag filter.
- **Summary Totals:**
  - Per-currency breakdown showing **Total spend** (`SUM(amount_cents)`) and **Your share** (`paid_by == me ? amount_cents - owed_cents : owed_cents`).
  - Consolidated **Total spend** and **Your share** coerced into `base_currency` via the cached public FX rates.
- **Filtered List:** Matching expenses listed underneath (tapping an item opens **Edit Expense**).

### 4.5 Data Freshness, Offline Storage & Sync (iOS PWA & Multi-Device)
- **Offline Cold-Start PWA (`sw.js`):** A Service Worker caches the app shell (`index.html`, `style.css`, Python modules, `pyscript.json`, icons) using **network-first (3.5s timeout → cache fallback)** so deploys auto-update immediately when online while allowing cold launches in Airplane Mode, and caches pinned CDN runtime assets (Pico.css, Supabase JS, PyScript `2026.7.2` + MicroPython WASM). Supabase and Frankfurter API calls are never intercepted by `sw.js`.
- **Offline Read Cache & Full CRUD Outbox:** Profiles, last-known server balances, tags, and fetched expenses are cached in `localStorage` per mode/user. When offline or when a remote call fails/times out, creates (expenses & settlements with client-generated UUID v4 primary keys), edits, deletes, and base-currency changes are coalesced into a persistent FIFO outbox (`create → edit` merges into one `upsert`, `create → delete` cancels locally, `edit → delete` becomes one `delete`). Exact balances and Analytics update immediately via pure-Python overlays, and unsynced rows display a subtle `Pending` badge alongside a compact header sync pill (`Offline`, `Offline · N`, `N pending`, `Syncing…`).
- **Automatic & Manual Sync:** Queued mutations flush idempotently (`upsert(..., onConflict="id")`, zero duplicate rows on retry) automatically on `online`, foreground resume (`visibilitychange` → `visible`, `pageshow`, `focus`), a 15s visible-tab retry loop while pending > 0, or tapping `Refresh` / the status pill. Signing out with pending offline changes prompts for confirmation first.
- **Foreground Auto-Refresh:** Resuming the app automatically refreshes balances, tags, feed (preserving already-paginated older months), and active Analytics results after a 1.5s cooldown (bypassed when pending changes are waiting to sync). If the user is actively editing an expense or has the Settle modal open, background refresh is deferred and flushed as soon as the form/modal closes.
- **Screen Refresh Buttons:** Dedicated **Refresh** buttons inside the **Expenses** balance card (`#expenses-refresh-btn`) and **Analytics** card header (`#analytics-refresh-btn`) provide a 1-tap manual sync with a spinning icon indicator and status toast.
