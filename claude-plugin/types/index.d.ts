// The Ticksy panel's state contract: what the hooks module keeps in $.state.
// The API shapes list only the fields the panel reads; the API sends more.

export type Mode = 'for_you' | 'remix'
export type Tab = Mode | 'positions' | 'agent'

export type Card = {
  id: string
  market: { title: string; outcome: string; end_date?: string | null; url?: string | null }
  prices: { agent_entry?: number | null; current?: number | null; target?: number | null; stop_loss?: number | null }
  event?: {
    id?: string
    headline?: string | null
    url?: string | null
    source?: string | null
    trigger?: string | null
    received_at?: string | null
  } | null
  confidence?: number | null
  quote?: string | null
  saved?: boolean
  stake_usd?: number | null
  time_limit_hours?: number | null
  smart_money?: {
    lean?: string | null
    lean_strength?: number | null
    summary?: string | null
    flow_24h?: { net_usd?: Record<string, number> } | null
  } | null
  hedera?: { status?: string | null; topic_id?: string | null; sequence_numbers?: number[] | null } | null
  suggested_by?: { user_id?: string; handle?: string | null; display_name?: string | null } | null
  group?: { size?: number | null } | null
}

/** The numbers a right swipe trades with when the person changed the agent's. */
export type Custom = {
  entry_price?: number
  stake_usd?: number
  target_price?: number
  stop_loss?: number
  time_limit_hours?: number
}

export type Stack = {
  cards: Card[]
  loaded: boolean
  error?: string
  pending: string[]
  following: number
}

export type Quote = {
  id: string
  order_kind: string
  outcome: string
  est_avg_price: number
  est_shares: number
  stake_usd: number
  target_price: number
  stop_loss: number
  potential_profit: number
  loss_at_stop: number
  time_limit_hours: number
  ttl_s?: number
  trading_mode?: string
}

export type Person = {
  user_id: string
  handle?: string | null
  display_name?: string | null
  following: boolean
  stats: { followers: number; picks: number }
  topics?: string[] | null
}

export type Wallet = {
  deposit_wallet?: string | null
  pusd_balance?: number | null
  collateral?: string | null
  network?: string | null
  trading_mode?: string | null
  status?: string | null
  error?: string | null
  privy_configured?: boolean
}

export type Overlay =
  | { kind: 'quote'; card: Card; mode: Mode; status: 'loading' | 'ready' | 'placing' | 'error'; quote?: Quote; deadline?: number; error?: string }
  | { kind: 'edit'; card: Card; mode: Mode; draft: Record<string, string>; error?: string }
  | { kind: 'reasoning'; card: Card; text?: string; error?: string }
  | { kind: 'people'; query: string; people?: Person[]; error?: string }
  | { kind: 'wallet'; wallet?: Wallet; error?: string }

export type Position = {
  id: string
  title?: string | null
  condition_id?: string | null
  outcome?: string | null
  status: string
  entry_price?: number | null
  avg_price?: number | null
  last_price?: number | null
  exit_price?: number | null
  target_price?: number | null
  stop_loss?: number | null
  stake_usd?: number | null
  unrealized_pnl?: number | null
  realized_pnl?: number | null
  created_at?: string | null
}

export type Summary = {
  open?: number
  unrealized_pnl?: number | null
  realized_pnl?: number | null
  win_rate?: number | null
  trading_mode?: string | null
}

export type Positions = { rows: Position[]; summary: Summary; error?: string }

export type AgentView = {
  name?: string | null
  status?: string | null
  stake_usd?: number | null
  max_stake_usd?: number | null
  thesis?: string | null
  preferences?: string | null
  memory: { nodes: number; edges: number }
  triggers: { name?: string | null; topic?: string | null; enabled?: boolean; required?: boolean }[]
  events: { headline?: string | null; url?: string | null; status?: string | null; received_at?: string | null; cards?: number | null; no_match_reason?: string | null }[]
  error?: string
}

export type Phase = {
  step: 'boot' | 'offline' | 'name' | 'onboarding' | 'fund' | 'ready'
  message?: string
}

export type Profile = { handle?: string | null; tradingMode?: string | null; defaultStake: number }

export type Claude = { state: 'idle' | 'working' | 'done' | 'needs-you'; at: number }

export type Topic = {
  label: string
  kind: 'tag' | 'event'
  slug: string
  category: string
  path: string[]
  tags: string[]
}

export type TopicOption = Topic & { key: string; note: string }

export type Onboarding = {
  stage: 'categories' | 'topics' | 'stake' | 'building' | 'done'
  categories: { slug: string; label: string; blurb?: string | null }[]
  chosen: string[]
  catIndex: number
  trail: { slug: string; label: string }[]
  options: TopicOption[]
  picks: Record<string, Topic>
  loading: boolean
  error?: string
  stake: string
  maxStake: string
  steps: { label: string; status: string; detail?: string | null }[]
}

export type Flash = { text: string; tone: 'ok' | 'warn' | 'error' } | null

declare module 'claude-code' {
  interface PluginState {
    ticksy: {
      phase: Shaped<Phase>
      profile: Shaped<Profile>
      tab: Shaped<Tab>
      stacks: Shaped<{ for_you: Stack; remix: Stack }>
      custom: Shaped<Record<string, Custom>>
      history: Shaped<Record<string, number[]>>
      lastPass: Shaped<{ card: Card; mode: Mode } | null>
      overlay: Shaped<Overlay | null>
      positions: Shaped<Positions | null>
      agent: Shaped<AgentView | null>
      claude: Shaped<Claude>
      onboarding: Shaped<Onboarding>
      flash: Shaped<Flash>
      armed: Shaped<string | null>
      now: Shaped<number>
      summary: Shaped<Summary | null>
    }
  }
}
