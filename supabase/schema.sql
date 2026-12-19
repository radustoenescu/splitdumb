-- Splitdumb v1 Postgres schema, RLS policies, and SQL balance functions.
-- Safe to run in the Supabase SQL Editor (idempotent).

-- ---------------------------------------------------------------------------
-- 1. Profiles (2 authenticated users)
-- ---------------------------------------------------------------------------
create table if not exists public.profiles (
    id uuid primary key references auth.users(id) on delete cascade,
    email text not null,
    display_name text not null,
    base_currency text not null default 'EUR' check (base_currency ~ '^[A-Z]{3}$'),
    created_at timestamptz not null default now()
);

-- Backfill existing auth.users into public.profiles
insert into public.profiles (id, email, display_name)
select
    u.id,
    coalesce(u.email, 'user'),
    split_part(coalesce(u.email, 'user'), '@', 1)
from auth.users u
on conflict (id) do nothing;

-- Auto-create profile row if a new user is added in Supabase Auth
create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    insert into public.profiles (id, email, display_name)
    values (
        new.id,
        coalesce(new.email, 'user'),
        split_part(coalesce(new.email, 'user'), '@', 1)
    )
    on conflict (id) do nothing;
    return new;
end;
$$;

revoke execute on function public.handle_new_user() from public, anon, authenticated;

drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created
    after insert on auth.users
    for each row execute function public.handle_new_user();

-- ---------------------------------------------------------------------------
-- 2. Expenses (unified ledger for regular expenses and settlements)
-- ---------------------------------------------------------------------------
create table if not exists public.expenses (
    id uuid primary key default gen_random_uuid(),
    title text not null check (length(btrim(title)) > 0),
    amount_cents bigint not null check (amount_cents > 0),
    currency text not null check (currency ~ '^[A-Z]{3}$'),
    paid_by uuid not null references public.profiles(id),
    split_mode text not null check (split_mode in ('equal', 'full', 'custom')),
    other_share_bps integer not null check (other_share_bps between 0 and 10000),
    owed_cents bigint not null check (owed_cents >= 0 and owed_cents <= amount_cents),
    expense_date date not null default current_date,
    tags text[] not null default '{}',
    is_settlement boolean not null default false,
    created_by uuid not null default auth.uid() references public.profiles(id),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    constraint expenses_settlement_invariants check (
        (not is_settlement and not ('settlement' = any(tags)))
        or
        (
            is_settlement
            and 'settlement' = any(tags)
            and split_mode = 'full'
            and other_share_bps = 10000
            and owed_cents = amount_cents
        )
    )
);

create index if not exists idx_expenses_date_created
    on public.expenses (expense_date desc, created_at desc);

create index if not exists idx_expenses_tags_gin
    on public.expenses using gin (tags);

create index if not exists idx_expenses_paid_by
    on public.expenses (paid_by);

create index if not exists idx_expenses_created_by
    on public.expenses (created_by);

create or replace function public.set_updated_at()
returns trigger
language plpgsql
security invoker
set search_path = ''
as $$
begin
    new.updated_at = now();
    return new;
end;
$$;

drop trigger if exists expenses_set_updated_at on public.expenses;
create trigger expenses_set_updated_at
    before update on public.expenses
    for each row execute function public.set_updated_at();

-- ---------------------------------------------------------------------------
-- 3. Row Level Security (RLS)
-- ---------------------------------------------------------------------------
alter table public.profiles enable row level security;
alter table public.expenses enable row level security;

-- Profiles policies
drop policy if exists "profiles_select_authenticated" on public.profiles;
create policy "profiles_select_authenticated"
    on public.profiles for select
    to authenticated
    using (true);

drop policy if exists "profiles_update_own" on public.profiles;
create policy "profiles_update_own"
    on public.profiles for update
    to authenticated
    using ((select auth.uid()) = id)
    with check ((select auth.uid()) = id);

-- Expenses policies (restricted to authenticated users with a profile)
drop policy if exists "expenses_select_members" on public.expenses;
create policy "expenses_select_members"
    on public.expenses for select
    to authenticated
    using (
        exists (
            select 1 from public.profiles p
            where p.id = (select auth.uid())
        )
    );

drop policy if exists "expenses_insert_members" on public.expenses;
create policy "expenses_insert_members"
    on public.expenses for insert
    to authenticated
    with check (
        exists (
            select 1 from public.profiles p
            where p.id = (select auth.uid())
        )
        and created_by = (select auth.uid())
    );

drop policy if exists "expenses_update_members" on public.expenses;
create policy "expenses_update_members"
    on public.expenses for update
    to authenticated
    using (
        exists (
            select 1 from public.profiles p
            where p.id = (select auth.uid())
        )
    )
    with check (
        exists (
            select 1 from public.profiles p
            where p.id = (select auth.uid())
        )
    );

drop policy if exists "expenses_delete_members" on public.expenses;
create policy "expenses_delete_members"
    on public.expenses for delete
    to authenticated
    using (
        exists (
            select 1 from public.profiles p
            where p.id = (select auth.uid())
        )
    );

-- ---------------------------------------------------------------------------
-- 4. SQL Balance & Tag RPCs (SECURITY INVOKER -> respects RLS)
-- ---------------------------------------------------------------------------
create or replace function public.get_balances()
returns table (currency text, net_cents bigint)
language sql
stable
security invoker
set search_path = ''
as $$
    select
        e.currency,
        sum(
            case
                when e.paid_by = (select auth.uid()) then e.owed_cents
                else -e.owed_cents
            end
        )::bigint as net_cents
    from public.expenses e
    group by e.currency
    having sum(
        case
            when e.paid_by = (select auth.uid()) then e.owed_cents
            else -e.owed_cents
        end
    ) <> 0
    order by e.currency;
$$;

create or replace function public.get_all_tags()
returns table (tag text)
language sql
stable
security invoker
set search_path = ''
as $$
    select distinct t.tag
    from public.expenses e, unnest(e.tags) as t(tag)
    order by t.tag;
$$;

-- Ensure Data API grants for authenticated role
grant usage on schema public to authenticated;
grant select, update on public.profiles to authenticated;
grant select, insert, update, delete on public.expenses to authenticated;
grant execute on function public.get_balances() to authenticated;
grant execute on function public.get_all_tags() to authenticated;
