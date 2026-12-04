-- Conduence mobile (hackathon) schema. Apply to a NEW Supabase project:
--   Supabase dashboard -> SQL editor -> paste and run, or `supabase db push`.
-- The browser only uses Supabase for sign-in; every table is read and written
-- by the API with the service role key, so RLS is on with no policies.

create extension if not exists pgcrypto;

create or replace function public.touch_updated_at() returns trigger
language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end $$;

-- One row per person (and per seeded demo persona, which has no auth user).
create table public.profiles (
  user_id uuid primary key,
  handle text unique,
  display_name text,
  avatar_url text,
  bio text,
  categories text[] not null default '{}',
  topics jsonb not null default '[]'::jsonb,
  risk jsonb not null default '{}'::jsonb,
  onboarding_status text not null default 'new'
    check (onboarding_status in ('new', 'running', 'done', 'failed')),
  onboarding_steps jsonb not null default '[]'::jsonb,
  onboarding_error text,
  is_demo boolean not null default false,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- One agent per user.
create table public.agents (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null unique references public.profiles(user_id) on delete cascade,
  name text not null,
  thesis text,
  preferences text,
  status text not null default 'active' check (status in ('active', 'paused')),
  stake_usd numeric not null default 10,
  max_stake_usd numeric not null default 50,
  swipes_since_summary int not null default 0,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create table public.trigger_templates (
  id text primary key,
  name text not null,
  source_type text not null default 'news',
  description text,
  categories text[] not null default '{}',
  form jsonb not null
);

create table public.triggers (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  agent_id uuid not null references public.agents(id) on delete cascade,
  template_id text references public.trigger_templates(id),
  name text not null,
  description text,
  topic text,
  topic_tags text[] not null default '{}',
  form jsonb not null,
  thesis_text text,
  provider text not null default 'newsliquid',
  provider_strategy_id text,
  provider_status text not null default 'pending'
    check (provider_status in ('pending', 'registered', 'failed', 'unconfigured', 'disabled')),
  provider_error text,
  enabled boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index triggers_user_idx on public.triggers (user_id);
create index triggers_strategy_idx on public.triggers (provider_strategy_id);

create table public.events (
  id text primary key,
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  agent_id uuid references public.agents(id) on delete cascade,
  trigger_id uuid references public.triggers(id) on delete set null,
  source text not null default 'newsliquid',
  headline text,
  summary text,
  url text,
  news_source text,
  raw jsonb,
  status text not null default 'received'
    check (status in ('received', 'matching', 'matched', 'no_match', 'failed')),
  error text,
  no_match_reason text,
  received_at timestamptz not null default now(),
  matched_at timestamptz
);
create index events_user_idx on public.events (user_id, received_at desc);

-- A market the agent suggested for one event. 3-4 per event.
create table public.cards (
  id uuid primary key default gen_random_uuid(),
  event_id text not null references public.events(id) on delete cascade,
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  agent_id uuid references public.agents(id) on delete cascade,
  rank int not null default 0,
  condition_id text not null,
  market_id text,
  market_slug text,
  event_slug text,
  title text not null,
  outcome text not null,
  token_id text not null,
  outcome_index int,
  image text,
  end_date timestamptz,
  tick_size numeric,
  min_size numeric,
  neg_risk boolean,
  agent_entry numeric not null,
  price_at_suggest numeric,
  target_price numeric not null,
  stop_loss numeric not null,
  time_limit_hours int not null,
  stake_usd numeric not null,
  confidence numeric,
  relevance numeric,
  quote text,
  rationale text,
  tags text[] not null default '{}',
  smart_money jsonb,
  reasoning jsonb,
  reasoning_sha256 text,
  hcs_status text not null default 'pending'
    check (hcs_status in ('pending', 'published', 'failed', 'unconfigured')),
  hcs_topic_id text,
  hcs_sequence_numbers bigint[],
  hcs_error text,
  created_at timestamptz not null default now()
);
create index cards_user_idx on public.cards (user_id, created_at desc);
create index cards_event_idx on public.cards (event_id, rank);

create table public.swipes (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  card_id uuid not null references public.cards(id) on delete cascade,
  direction text not null check (direction in ('left', 'right')),
  mode text not null default 'for_you' check (mode in ('for_you', 'remix')),
  position_id uuid,
  created_at timestamptz not null default now(),
  unique (user_id, card_id)
);
create index swipes_user_idx on public.swipes (user_id, created_at desc);

create table public.saved_cards (
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  card_id uuid not null references public.cards(id) on delete cascade,
  created_at timestamptz not null default now(),
  primary key (user_id, card_id)
);

create table public.quotes (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  card_id uuid not null references public.cards(id) on delete cascade,
  mode text not null default 'for_you',
  trading_mode text not null check (trading_mode in ('paper', 'live')),
  token_id text not null,
  order_kind text not null check (order_kind in ('market', 'limit')),
  entry_price numeric not null,
  best_ask numeric,
  est_avg_price numeric,
  est_shares numeric,
  max_price numeric,
  stake_usd numeric not null,
  target_price numeric not null,
  stop_loss numeric not null,
  time_limit_hours int not null,
  customized boolean not null default false,
  status text not null default 'open'
    check (status in ('open', 'confirmed', 'expired', 'cancelled', 'failed')),
  error text,
  expires_at timestamptz not null,
  created_at timestamptz not null default now()
);

create table public.positions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  card_id uuid references public.cards(id) on delete set null,
  quote_id uuid references public.quotes(id) on delete set null,
  trading_mode text not null check (trading_mode in ('paper', 'live')),
  condition_id text not null,
  token_id text not null,
  title text,
  outcome text,
  image text,
  market_slug text,
  event_slug text,
  entry_order_kind text,
  entry_order_id text,
  entry_price numeric,
  avg_fill_price numeric,
  stake_usd numeric not null,
  shares numeric not null default 0,
  target_price numeric not null,
  stop_loss numeric not null,
  time_limit_hours int not null,
  expires_at timestamptz,
  tp_order_id text,
  exit_order_id text,
  exit_price numeric,
  exit_reason text,
  realized_pnl numeric,
  last_price numeric,
  status text not null default 'pending'
    check (status in ('pending', 'open', 'closing', 'closed', 'failed', 'cancelled')),
  error text,
  opened_at timestamptz,
  closed_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index positions_user_idx on public.positions (user_id, created_at desc);
create index positions_status_idx on public.positions (status);

create table public.user_wallets (
  user_id uuid primary key references public.profiles(user_id) on delete cascade,
  privy_wallet_id text,
  signer_address text,
  deposit_wallet text,
  owner_quorum_id text,
  status text not null default 'pending'
    check (status in ('pending', 'created', 'ready', 'failed', 'unconfigured')),
  error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- The agent's memory: a small weighted graph per user.
create table public.memory_nodes (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  kind text not null check (kind in ('topic', 'entity', 'thesis', 'signal', 'preference')),
  label text not null,
  summary text,
  weight numeric not null default 1.0,
  sources jsonb not null default '[]'::jsonb,
  meta jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (user_id, kind, label)
);
create index memory_nodes_user_idx on public.memory_nodes (user_id, weight desc);

create table public.memory_edges (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  src uuid not null references public.memory_nodes(id) on delete cascade,
  dst uuid not null references public.memory_nodes(id) on delete cascade,
  relation text not null,
  weight numeric not null default 1.0,
  rationale text,
  created_at timestamptz not null default now(),
  unique (user_id, src, dst, relation)
);

create table public.follows (
  follower_id uuid not null references public.profiles(user_id) on delete cascade,
  followee_id uuid not null references public.profiles(user_id) on delete cascade,
  created_at timestamptz not null default now(),
  primary key (follower_id, followee_id),
  check (follower_id <> followee_id)
);
create index follows_followee_idx on public.follows (followee_id);

create table public.agent_runs (
  id uuid primary key default gen_random_uuid(),
  user_id uuid,
  kind text not null,
  ref text,
  status text not null default 'running' check (status in ('running', 'ok', 'failed')),
  summary text,
  output jsonb,
  error text,
  duration_ms int,
  started_at timestamptz not null default now(),
  finished_at timestamptz
);
create index agent_runs_user_idx on public.agent_runs (user_id, started_at desc);

create table public.notifications (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(user_id) on delete cascade,
  kind text not null,
  title text not null,
  body text,
  ref jsonb not null default '{}'::jsonb,
  read boolean not null default false,
  created_at timestamptz not null default now()
);
create index notifications_user_idx on public.notifications (user_id, created_at desc);

create trigger profiles_touch before update on public.profiles
  for each row execute function public.touch_updated_at();
create trigger agents_touch before update on public.agents
  for each row execute function public.touch_updated_at();
create trigger triggers_touch before update on public.triggers
  for each row execute function public.touch_updated_at();
create trigger positions_touch before update on public.positions
  for each row execute function public.touch_updated_at();
create trigger user_wallets_touch before update on public.user_wallets
  for each row execute function public.touch_updated_at();
create trigger memory_nodes_touch before update on public.memory_nodes
  for each row execute function public.touch_updated_at();

do $$
declare t text;
begin
  foreach t in array array[
    'profiles', 'agents', 'trigger_templates', 'triggers', 'events', 'cards',
    'swipes', 'saved_cards', 'quotes', 'positions', 'user_wallets',
    'memory_nodes', 'memory_edges', 'follows', 'agent_runs', 'notifications'
  ] loop
    execute format('alter table public.%I enable row level security', t);
  end loop;
end $$;

-- The three reference triggers the agent adapts during onboarding
-- (same forms as frontend/lib/agents/defaultTriggers.ts).
insert into public.trigger_templates (id, name, source_type, description, categories, form) values
(
  'geopolitics-conflict-diplomacy',
  'Geopolitics – Conflict & Diplomacy Watch',
  'news',
  'Watch for conflict and diplomatic developments. Verify the original report and the resolution rules of any related Polymarket market before acting.',
  array['geopolitics'],
  '{
    "news_types": ["Reuters", "Bloomberg", "BBC", "CNN", "FT", "Interfax", "TASS", "USTR", "Treasury", "Twitter", "Telegram", "Truth Social"],
    "intervalSeconds": 60,
    "condition_groups": [
      {"id": "conflict", "logic": "and", "items": [
        {"type": "metric", "metric": "news_score", "operator": ">=", "value": 70},
        {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": ["Iran", "Israel", "Gaza", "Ukraine", "Russia", "ceasefire", "sanctions package", "NATO", "Taiwan", "invasion", "missile strike", "hostage deal", "nuclear talks", "troop deployment", "airstrike"]}
      ]},
      {"id": "urgent", "logic": "and", "items": [
        {"type": "metric", "metric": "news_score", "operator": ">=", "value": 80},
        {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": ["breaking", "confirmed strike", "martial law", "evacuation order", "emergency session"]}
      ]}
    ]
  }'::jsonb
),
(
  'us-politics-elections',
  'US Politics & Elections Pulse',
  'news',
  'Watch for US election, legislative, executive, and court developments that may affect political prediction markets.',
  array['politics'],
  '{
    "news_types": ["Politico", "CNN", "CNBC", "FT", "Washington Examiner", "LBC", "Google", "Breitbart", "Dailywire", "Truth Social", "Twitter"],
    "intervalSeconds": 60,
    "condition_groups": [
      {"id": "politics", "logic": "and", "items": [
        {"type": "metric", "metric": "news_score", "operator": ">=", "value": 65},
        {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": ["election", "primary results", "swing state", "indictment", "impeachment", "Congress vote", "Senate confirmation", "SCOTUS ruling", "executive order", "cabinet nomination", "poll lead"]}
      ]},
      {"id": "campaign", "logic": "and", "items": [
        {"type": "metric", "metric": "news_score", "operator": ">=", "value": 78},
        {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": ["campaign rally", "endorsement", "resign", "VP pick", "ballot recount"]}
      ]}
    ]
  }'::jsonb
),
(
  'trade-sanctions-tech-policy',
  'Trade, Sanctions & Tech-Policy Shock',
  'news',
  'Watch for trade, sanctions, rate, and technology policy decisions that may move economy, tech, or geopolitical markets.',
  array['economy', 'finance', 'tech', 'crypto'],
  '{
    "news_types": ["Reuters", "Bloomberg", "FT", "USTR", "Treasury", "ECB", "CNBC", "Techcrunch", "Handelsblatt", "Welt"],
    "intervalSeconds": 60,
    "condition_groups": [
      {"id": "policy", "logic": "and", "items": [
        {"type": "metric", "metric": "news_score", "operator": ">=", "value": 70},
        {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": ["tariff", "export ban", "chip ban", "semiconductor restrictions", "trade deal", "sanctions on", "interest rate decision", "rate hike", "antitrust ruling", "subsidy package", "OPEC cut", "oil embargo"]}
      ]}
    ]
  }'::jsonb
);
