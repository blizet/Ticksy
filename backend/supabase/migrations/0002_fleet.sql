-- Fleet mode: run the main Conduence images (event-dispatcher, orchestrator-worker,
-- unified-mcp) unchanged against this project, with this API as their control plane.
--
-- The dispatcher only READS four tables, with the exact columns below:
--   trigger_sandbox_routes  (which agent a NewsLiquid strategy wakes)
--   agent_registry          (status, max_slots, tool_catalog)
--   agent_configs           (the config snapshot the worker runs with)
--   agent_markets           (each agent's open book: select=* where status=open)
-- Column names, types and CHECKs match the main migration
-- (00000000000000_initial_migration.sql) so the images parse them unchanged.
-- Foreign keys point at this project's tables (profiles, triggers) instead of
-- user_profiles / auth.users, and the main app's cross-table validation
-- triggers are left out: this API is the only writer.
--
-- Memory lives in Zep (graph per agent); the graphs table records which one.
-- Apply after 0001_init.sql.

-- ---------------------------------------------------------------- graphs
create table public.graphs (
  graph_id text primary key default gen_random_uuid()::text,
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  name text not null default '',
  description text not null default '',
  zep_user_id text not null default '',
  thread_id text not null default '',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index graphs_user_idx on public.graphs (user_id);

-- ---------------------------------------------------------------- agent_registry
create table public.agent_registry (
  agent_id text primary key,                       -- = agents.id::text (uuid)
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  agent_config_id uuid,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  name text,
  role text not null default 'Orchestration',
  user_prompt text not null default '',
  status text not null default 'Active'
    check (status in ('Active', 'Paused', 'Disabled', 'Testing')),
  trading_mode text not null default 'paper' check (trading_mode in ('paper', 'live')),
  trading_paused boolean not null default false,
  tool_catalog jsonb not null default '[]'::jsonb,
  llm_provider text check (llm_provider is null or llm_provider in ('openai', 'alibaba', 'deepseek', 'grok')),
  model text not null default '',
  max_slots integer not null default 5
);
create index agent_registry_user_idx on public.agent_registry (user_id, status);

-- ---------------------------------------------------------------- agent_configs
create table public.agent_configs (
  agent_config_id uuid primary key default gen_random_uuid(),
  name text not null default '',
  status text not null default 'paused' check (status in ('active', 'paused')),
  llm_provider text not null default '',
  model text not null default '',
  max_slots integer not null default 1 check (max_slots > 0),
  tool_access jsonb not null default '[]'::jsonb check (jsonb_typeof(tool_access) = 'array'),
  user_prompt text not null default '',
  trading_mode text not null default 'paper',
  graph_ids uuid[] not null default '{}',
  trigger_ids uuid[] not null default '{}',
  scoring_constants jsonb not null default '{}'::jsonb check (jsonb_typeof(scoring_constants) = 'object'),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  agent_id text unique references public.agent_registry(agent_id) on delete cascade,
  config jsonb not null default '{}'::jsonb
);

-- ---------------------------------------------------------------- agent_markets
-- The worker's view of each agent's book. Mirrored by this API from `positions`
-- (the user-facing ledger) on every open, close and adjustment. `position_id`
-- is an extra column: hydrated rows reach the worker as `select=*`, and
-- SimulatedPosition.from_dict reads `position_id`, so the worker keeps the id
-- its own entry minted (sim-...) and later exits/adjustments line up.
create table public.agent_markets (
  open_market_id uuid primary key default gen_random_uuid(),
  agent_id uuid not null,
  condition_id text,
  market_id text not null default '' unique,
  token_id text not null default '',
  title text not null default '',
  slug text not null default '',
  side text not null default '',
  trading_mode text not null default 'paper',
  polymarket_status text not null default 'processing'
    check (polymarket_status in ('processing', 'entered', 'rejected', 'failed')),
  polymarket_order_id text,
  order_request jsonb not null default '{}'::jsonb,
  order_response jsonb not null default '{}'::jsonb,
  failure_reason text,
  stake_usd numeric,
  entry_price numeric,
  shares numeric,
  opened_at timestamptz,
  updated_at timestamptz not null default now(),
  user_id text not null default '',
  market_url text,
  platform text not null default 'Polymarket',
  status text not null default 'watching',
  source_goal text not null default '',
  graph_synced boolean not null default false,
  added_at bigint not null default 0,
  last_price double precision,
  last_checked_at bigint,
  entry_at bigint,
  entry_thesis text not null default '',
  entry_event_headline text not null default '',
  entry_conditions jsonb not null default '[]'::jsonb,
  exit_plan jsonb not null default '[]'::jsonb,
  exit_price double precision,
  exit_at bigint,
  exit_reason text not null default '',
  exit_criteria_met jsonb not null default '[]'::jsonb,
  realized_pnl_usd double precision,
  realized_pnl_pct double precision,
  trigger_id text not null default '',
  entry_run_id text not null default '',
  exit_run_id text not null default '',
  current_conviction double precision,
  position_version integer not null default 1,
  lifecycle_events jsonb not null default '[]'::jsonb,
  entry_estimated_probability double precision,
  entry_confidence double precision,
  tags jsonb not null default '[]'::jsonb,
  exchange_order_id text not null default '',
  target_sell_order_id text not null default '',
  live_order_status text not null default '',
  idempotency_key text not null default '',
  current_thesis text not null default '',
  conviction_updated_at text not null default '',
  conviction_run_id text not null default '',
  venue_state jsonb,
  position_id text not null default '',
  slim_position_id uuid references public.positions(id) on delete set null
);
create index agent_markets_book_idx on public.agent_markets (agent_id, status);
create index agent_markets_user_idx on public.agent_markets (user_id, agent_id, status);
create index agent_markets_position_idx on public.agent_markets (slim_position_id);

-- ---------------------------------------------------------------- routes
create table public.trigger_sandbox_routes (
  id uuid primary key default gen_random_uuid(),
  user_id text not null,
  agent_id text not null,
  trigger_id uuid not null references public.triggers(id) on delete cascade,
  provider_strategy_id bigint not null default 0,
  enabled boolean not null default true,
  route_version bigint not null default 1,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (trigger_id, agent_id)
);
create index trigger_sandbox_routes_agent_idx on public.trigger_sandbox_routes (user_id, agent_id);
create index trigger_sandbox_routes_enabled_idx on public.trigger_sandbox_routes (enabled) where enabled = true;
create index trigger_sandbox_routes_provider_idx on public.trigger_sandbox_routes (provider_strategy_id);

-- Same three RPCs as the main app (bodies copied verbatim).
create function public.upsert_trigger_sandbox_route(
  p_user_id text, p_agent_id text, p_trigger_id text, p_provider_strategy_id bigint, p_enabled boolean default true
) returns public.trigger_sandbox_routes
language plpgsql set search_path to 'public' as $$
declare
  result public.trigger_sandbox_routes;
begin
  insert into public.trigger_sandbox_routes as r (
    user_id, agent_id, trigger_id, provider_strategy_id, enabled, route_version
  ) values (
    p_user_id, p_agent_id, p_trigger_id::uuid, coalesce(p_provider_strategy_id, 0),
    p_enabled, 1
  )
  on conflict (trigger_id, agent_id)
  do update set
    user_id = excluded.user_id,
    provider_strategy_id = excluded.provider_strategy_id,
    enabled = excluded.enabled,
    route_version = r.route_version + 1,
    updated_at = now()
  returning * into result;
  return result;
end;
$$;

create function public.disable_agent_trigger_routes(p_user_id text, p_agent_id text) returns integer
language plpgsql set search_path to 'public' as $$
declare
  n integer;
begin
  update public.trigger_sandbox_routes
  set enabled = false,
      route_version = route_version + 1,
      updated_at = now()
  where user_id = p_user_id
    and agent_id = p_agent_id
    and enabled = true;
  get diagnostics n = row_count;
  return n;
end;
$$;

create function public.reconcile_agent_trigger_routes(p_user_id text, p_agent_id text, p_routes jsonb) returns integer
language plpgsql set search_path to 'public' as $$
declare
  route jsonb;
  route_count integer := 0;
begin
  if jsonb_typeof(p_routes) <> 'array' then
    raise exception 'p_routes must be a JSON array';
  end if;

  delete from public.trigger_sandbox_routes current
  where current.user_id = p_user_id
    and current.agent_id = p_agent_id
    and not exists (
      select 1
      from jsonb_array_elements(p_routes) wanted
      where wanted->>'trigger_id' = current.trigger_id::text
    );

  for route in select value from jsonb_array_elements(p_routes)
  loop
    if coalesce(route->>'trigger_id', '') = ''
       or coalesce(nullif(route->>'provider_strategy_id', '')::bigint, 0) <= 0 then
      raise exception 'route is missing its trigger or provider binding';
    end if;

    perform public.upsert_trigger_sandbox_route(
      p_user_id,
      p_agent_id,
      route->>'trigger_id',
      (route->>'provider_strategy_id')::bigint,
      coalesce((route->>'enabled')::boolean, true)
    );
    route_count := route_count + 1;
  end loop;

  return route_count;
end;
$$;

-- ---------------------------------------------------------------- run reports
-- What the worker POSTs to /api/internal/orchestrator-runs/{event_id}.
-- Idempotent on (trigger_id, event_id) like the main ledger.
create table public.orchestrator_runs (
  run_id text primary key,
  user_id text not null default '',
  agent_id text not null default '',
  trigger_id text not null default '',
  event_id text not null default '',
  wake_role text not null default 'research',
  status text not null default 'completed',
  action text not null default '',
  reasoning_summary text not null default '',
  error text not null default '',
  error_class text not null default '',
  payload jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  completed_at timestamptz,
  unique (trigger_id, event_id)
);
create index orchestrator_runs_agent_idx on public.orchestrator_runs (agent_id, created_at desc);

-- Every operation a worker sent to /api/internal/trading/paper-intents, with what
-- this API did about it. Makes redelivery (early flush + final commit, retries)
-- return the same answer instead of acting twice.
create table public.fleet_operations (
  agent_id text not null,
  operation_id text not null,
  intent_id text not null default '',
  user_id text not null default '',
  run_id text not null default '',
  kind text not null,
  result jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  primary key (agent_id, operation_id)
);

-- ---------------------------------------------------------------- slim tables
alter table public.agents
  add column graph_id text,
  add column zep_user_id text,
  add column zep_thread_id text,
  add column config_version bigint not null default 0,
  add column fleet_status text not null default 'unprovisioned'
    check (fleet_status in ('unprovisioned', 'provisioned', 'failed')),
  add column fleet_error text;

-- Cards made from a worker's research entry (one per `enter` operation).
alter table public.cards
  add column source text not null default 'local' check (source in ('local', 'fleet')),
  add column run_id text,
  add column intent_id text,
  add column operation_id text unique,
  add column worker_position_id text,
  add column exit_plan jsonb not null default '[]'::jsonb,
  add column estimated_probability numeric,
  add column memory_path jsonb;

-- The book worker revises these; `revisions` keeps every version (the main app
-- overwrites; we keep history so the CLI can show how the agent's view moved).
alter table public.positions
  add column agent_id uuid references public.agents(id) on delete set null,
  add column worker_position_id text,
  add column exit_plan jsonb not null default '[]'::jsonb,
  add column entry_thesis text,
  add column current_thesis text,
  add column current_conviction numeric,
  add column conviction_updated_at timestamptz,
  add column conviction_run_id text,
  add column revisions jsonb not null default '[]'::jsonb;
create index positions_worker_idx on public.positions (worker_position_id);

create trigger graphs_touch before update on public.graphs
  for each row execute function public.touch_updated_at();
create trigger agent_registry_touch before update on public.agent_registry
  for each row execute function public.touch_updated_at();
create trigger agent_configs_touch before update on public.agent_configs
  for each row execute function public.touch_updated_at();
create trigger agent_markets_touch before update on public.agent_markets
  for each row execute function public.touch_updated_at();
create trigger trigger_sandbox_routes_touch before update on public.trigger_sandbox_routes
  for each row execute function public.touch_updated_at();

do $$
declare t text;
begin
  foreach t in array array[
    'graphs', 'agent_registry', 'agent_configs', 'agent_markets', 'trigger_sandbox_routes',
    'orchestrator_runs', 'fleet_operations'
  ] loop
    execute format('alter table public.%I enable row level security', t);
  end loop;
end $$;
