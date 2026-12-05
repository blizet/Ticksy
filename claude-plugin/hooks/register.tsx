// Ticksy inside Claude Code: a panel beside the chat where you swipe Polymarket
// cards while Claude works. It talks to the same API as cli/ (the terminal app).
import { atom, read, update } from 'claude-code'
import type { Elements, EngineInterface, Register, RenderChildren, RenderSurface, Timer } from 'claude-code'

import type {
  AgentView,
  Card,
  Claude,
  Custom,
  Flash,
  Mode,
  Onboarding,
  Overlay,
  Person,
  Phase,
  Position,
  Positions,
  Profile,
  Quote,
  Stack,
  Summary,
  Tab,
  Topic,
  TopicOption,
  Wallet,
} from '../types'
import { ApiError, call, errorText } from './api'
import type { Account, Api } from './api'
import * as F from './format'
import { TICKSY_API } from './endpoint'
import { arrowOf, gridOf, moveFocus } from './nav'
import type { Line } from './format'

type $ = EngineInterface
type El = Elements[RenderSurface]
type Stacks = { for_you: Stack; remix: Stack }
type LastPass = { card: Card; mode: Mode } | null

const PANE = 'ticksy'
const MAX_TOPICS = 5
const BOOT_STALE_MS = 20_000
const MAX_MARKETS = 10

const EMPTY_STACK: Stack = { cards: [], loaded: false, pending: [], following: 0 }
const FRESH_ONBOARDING: Onboarding = {
  stage: 'categories',
  categories: [],
  chosen: [],
  catIndex: 0,
  trail: [],
  options: [],
  picks: {},
  loading: false,
  stake: '10',
  maxStake: '50',
  steps: [],
}

// Each tag names the value's shape: change it when a shape changes, so a
// value an older version stored reads as the initial instead.
const phase = atom({ plugin: 'ticksy', key: 'phase' } as const, { step: 'boot' } as Phase, { shape: 'phase-1' })
const profile = atom({ plugin: 'ticksy', key: 'profile' } as const, { defaultStake: 10 } as Profile, { shape: 'profile-1' })
const tab = atom({ plugin: 'ticksy', key: 'tab' } as const, 'for_you' as Tab, { shape: 'tab-1' })
const stacks = atom({ plugin: 'ticksy', key: 'stacks' } as const, { for_you: EMPTY_STACK, remix: EMPTY_STACK }, { shape: 'stacks-1' })
const customs = atom({ plugin: 'ticksy', key: 'custom' } as const, {} as Record<string, Custom>, { shape: 'custom-1' })
const histories = atom({ plugin: 'ticksy', key: 'history' } as const, {} as Record<string, number[]>, { shape: 'history-1' })
const lastPass = atom({ plugin: 'ticksy', key: 'lastPass' } as const, null as { card: Card; mode: Mode } | null, { shape: 'lastPass-1' })
const overlay = atom({ plugin: 'ticksy', key: 'overlay' } as const, null as Overlay | null, { shape: 'overlay-1' })
const positions = atom({ plugin: 'ticksy', key: 'positions' } as const, null as Positions | null, { shape: 'positions-1' })
const agentView = atom({ plugin: 'ticksy', key: 'agent' } as const, null as AgentView | null, { shape: 'agent-1' })
const claude = atom({ plugin: 'ticksy', key: 'claude' } as const, { state: 'idle', at: 0 } as Claude, { shape: 'claude-1' })
const onboarding = atom({ plugin: 'ticksy', key: 'onboarding' } as const, FRESH_ONBOARDING, { shape: 'onboarding-1' })
const flash = atom({ plugin: 'ticksy', key: 'flash' } as const, null as Flash, { shape: 'flash-1' })
const armed = atom({ plugin: 'ticksy', key: 'armed' } as const, null as string | null, { shape: 'armed-1' })
const clockNow = atom({ plugin: 'ticksy', key: 'now' } as const, 0, { shape: 'now-1' })
const summary = atom({ plugin: 'ticksy', key: 'summary' } as const, null as Summary | null, { shape: 'summary-1' })

/** Drops keys whose value is undefined, so a state write is plain data. */
function plain<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T
}

function isMode(t: Tab): t is Mode {
  return t === 'for_you' || t === 'remix'
}

type Me = {
  profile?: { handle?: string | null; onboarding_status?: string | null } | null
  agent?: { stake_usd?: number | null } | null
  features?: { trading_mode?: string | null } | null
}

type AgentResponse = {
  agent?: Omit<AgentView, 'memory' | 'triggers' | 'events'> | null
  memory?: { nodes?: number; edges?: number } | null
  triggers?: AgentView['triggers'] | null
  events?: AgentView['events'] | null
}

// One writer per atom, typed by its value, so a change's literal fields keep their types.
const setPhase = ($: $, change: (value: Phase) => Phase) => update($, phase, change)
const setProfile = ($: $, change: (value: Profile) => Profile) => update($, profile, change)
const setTab = ($: $, change: (value: Tab) => Tab) => update($, tab, change)
const setStacks = ($: $, change: (value: Stacks) => Stacks) => update($, stacks, change)
const setCustoms = ($: $, change: (value: Record<string, Custom>) => Record<string, Custom>) => update($, customs, change)
const setHistories = ($: $, change: (value: Record<string, number[]>) => Record<string, number[]>) => update($, histories, change)
const setLastPass = ($: $, change: (value: LastPass) => LastPass) => update($, lastPass, change)
const setOverlay = ($: $, change: (value: Overlay | null) => Overlay | null) => update($, overlay, change)
const setPositions = ($: $, change: (value: Positions | null) => Positions | null) => update($, positions, change)
const setAgentView = ($: $, change: (value: AgentView | null) => AgentView | null) => update($, agentView, change)
const setClaude = ($: $, change: (value: Claude) => Claude) => update($, claude, change)
const setOnboarding = ($: $, change: (value: Onboarding) => Onboarding) => update($, onboarding, change)
const setFlash = ($: $, change: (value: Flash) => Flash) => update($, flash, change)
const setArmed = ($: $, change: (value: string | null) => string | null) => update($, armed, change)
const setClockNow = ($: $, change: (value: number) => number) => update($, clockNow, change)
const setSummary = ($: $, change: (value: Summary | null) => Summary | null) => update($, summary, change)

// What one load of the module keeps outside $.state: settings and the pacing of polls.
// register() fills it; a reload starts it over, which only resets the pacing.
const rt = {
  base: TICKSY_API,
  api: { base: TICKSY_API } as Api,
  autoOpen: true,
  closeWhenDone: false,
  last: { feed: 0, positions: 0, agent: 0, notes: 0, summary: 0, boot: 0, onboarding: 0, wallet: 0 },
  busy: new Set<string>(),
  bootRun: 0, // the boot that owns the phase; an older, replaced one writes nothing
  gone: new Set<string>(), // cards swiped here, kept out of a refresh that raced the swipe
  seenNotes: null as Set<string> | null,
  ticker: null as Timer | null,
  quoteTimer: null as Timer | null,
  fullscreen: null as boolean | null,
  grid: [] as string[][], // the panel's buttons and fields as last drawn, row by row (arrow keys)
  ring: undefined as string | undefined, // the element the panel's focus is on, as last moved
}

const accountKey = () => `account:${rt.base}`
const fundedKey = () => `funded:${rt.base}`

async function job(name: string, fn: () => Promise<void>): Promise<void> {
  if (rt.busy.has(name)) return
  rt.busy.add(name)
  try {
    await fn()
  } catch {
    // A failed poll shows up on the next one; nothing to do here.
  } finally {
    rt.busy.delete(name)
  }
}

async function say($: $, text: string, tone: 'ok' | 'warn' | 'error' = 'ok'): Promise<void> {
  await setFlash($, () => ({ text, tone }))
}

async function paneOpen($: $): Promise<boolean> {
  try {
    return (await $.ui.panes()).some(p => p.id === PANE && p.isPlaced)
  } catch {
    return false
  }
}

async function closePane($: $): Promise<void> {
  await $.ui.close({ id: PANE })
}

// ------------------------------------------------------------ account

async function loadAccount($: $): Promise<Account | null> {
  const saved = (await $.store.get(accountKey())) as Account | undefined
  if (saved && typeof saved.token === 'string') return saved
  // Reuse the terminal app's login when it points at the same API.
  try {
    const home = await $.env.get('HOME')
    if (!home) return null
    const raw = await $.fs.read(`${home}/.conduence/config.json`)
    const cfg = JSON.parse(String(raw)) as { token?: string; user_id?: string; handle?: string; api?: string }
    const cfgApi = (cfg.api || TICKSY_API).replace(/\/+$/, '')
    if (cfg.token && cfgApi === rt.base) {
      const account: Account = plain({ token: cfg.token, userId: cfg.user_id, handle: cfg.handle ?? null })
      await $.store.set(accountKey(), account)
      return account
    }
  } catch {
    // No terminal login on this machine.
  }
  return null
}

/**
 * Connect, then route to name, onboarding, funding or the stack. Any failure ends on
 * the offline screen with its reason (never a silent "Connecting…"), and a boot that is
 * still running after BOOT_STALE_MS can be replaced by a fresh one (see tick).
 */
async function boot($: $, force = false): Promise<void> {
  if (force) rt.busy.delete('boot')
  await job('boot', async () => {
    const run = (rt.bootRun += 1)
    rt.last.boot = await $.clock.now()
    try {
      await bootOnce($, run)
    } catch (err) {
      if (run === rt.bootRun) await setPhase($, () => ({ step: 'offline', message: `Could not start Ticksy: ${errorText(err)}` }))
    }
  })
}

async function bootOnce($: $, run: number): Promise<void> {
  {
    await setPhase($, () => ({ step: 'boot' }))
    let cfg: { missing_keys?: string[] }
    try {
      cfg = await call($, { base: rt.base }, 'GET', '/api/config')
    } catch (err) {
      await setPhase($, () => ({ step: 'offline', message: errorText(err) }))
      return
    }
    if (run !== rt.bootRun) return // a newer boot replaced this one
    const missing = (cfg.missing_keys ?? []).filter(k => k.startsWith('SUPABASE'))
    if (missing.length) {
      await setPhase($, () => ({ step: 'offline', message: `The Ticksy API at ${rt.base} has no database yet (${missing.join(', ')}).` }))
      return
    }
    const account = await loadAccount($)
    if (!account) {
      delete rt.api.token
      await setPhase($, () => ({ step: 'name' }))
      return
    }
    rt.api.token = account.token
    await enter($)
  }
}

/** With a token in hand: find where this account is and go there. */
async function enter($: $): Promise<void> {
  let me: Me
  try {
    me = await call($, rt.api, 'GET', '/api/me')
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) {
      await $.store.delete(accountKey())
      delete rt.api.token
      await setPhase($, () => ({ step: 'name', message: 'This server did not accept your saved login. Pick a name to start a new account.' }))
      return
    }
    await setPhase($, () => ({ step: 'offline', message: errorText(err) }))
    return
  }
  const prof = me.profile ?? {}
  await setProfile($, () =>
    plain({
      handle: prof.handle ?? null,
      tradingMode: me.features?.trading_mode ?? null,
      defaultStake: Number(me.agent?.stake_usd ?? 10) || 10,
    }),
  )
  if (prof.onboarding_status !== 'done') {
    await setPhase($, () => ({ step: 'onboarding' }))
    await startOnboarding($)
    return
  }
  if (!(await $.store.get(fundedKey()))) {
    await setPhase($, () => ({ step: 'fund' }))
    await loadWallet($)
    return
  }
  await setPhase($, () => ({ step: 'ready' }))
  await refreshFeeds($)
  void job('summary', () => refreshSummary($))
}

async function registerName($: $, name: string): Promise<void> {
  try {
    const reg = await call<{ token: string; user_id: string; handle?: string | null }>($, { base: rt.base }, 'POST', '/api/cli/register', {
      display_name: name.trim() || null,
    })
    await $.store.set(accountKey(), plain({ token: reg.token, userId: reg.user_id, handle: reg.handle ?? null }))
    rt.api.token = reg.token
    await enter($)
  } catch (err) {
    await setPhase($, () => ({ step: 'name', message: errorText(err) }))
  }
}

async function logout($: $): Promise<void> {
  await $.store.delete(accountKey())
  await $.store.delete(fundedKey())
  delete rt.api.token
  await setStacks($, () => ({ for_you: EMPTY_STACK, remix: EMPTY_STACK }))
  await setOverlay($, () => null)
  await setOnboarding($, () => FRESH_ONBOARDING)
  await setPhase($, () => ({ step: 'name' }))
  $.ui.status(undefined)
}

// ------------------------------------------------------------ stack

async function loadFeed($: $, mode: Mode): Promise<void> {
  const before = (await read($, stacks))[mode]
  const params: Record<string, string> = { mode }
  const focus = before.cards[0]?.event?.id
  if (mode === 'for_you' && focus) params.focus_event_id = focus
  let data: { cards?: Card[]; pending_events?: { headline?: string | null }[]; following?: number }
  try {
    data = await call($, rt.api, 'GET', '/api/feed', undefined, params)
  } catch (err) {
    await setStacks($, s => ({ ...s, [mode]: { ...s[mode], loaded: true, error: errorText(err) } }))
    return
  }
  let fresh = 0
  await setStacks($, s => {
    const now = s[mode]
    let cards = (data.cards ?? []).filter(c => !rt.gone.has(c.id))
    const top = now.cards[0]
    const same = top ? cards.find(c => c.id === top.id) : undefined
    if (same) cards = [same, ...cards.filter(c => c.id !== same.id)] // never yank the card you're looking at
    fresh = now.loaded ? cards.filter(c => !now.cards.some(o => o.id === c.id)).length : 0
    const pending = (data.pending_events ?? []).map(p => p.headline ?? '').filter(Boolean)
    return { ...s, [mode]: plain({ cards, loaded: true, pending, following: data.following ?? 0 }) }
  })
  if (mode === 'for_you' && fresh > 0) $.ui.toast(`Ticksy: ${fresh} new card${fresh > 1 ? 's' : ''} from the news`)
  await ensureHistory($, mode)
}

async function refreshFeeds($: $): Promise<void> {
  rt.last.feed = await $.clock.now()
  await Promise.all([job('feed:for_you', () => loadFeed($, 'for_you')), job('feed:remix', () => loadFeed($, 'remix'))])
}

async function ensureHistory($: $, mode: Mode): Promise<void> {
  const top = (await read($, stacks))[mode].cards[0]
  if (!top || (await read($, histories))[top.id]) return
  let prices: number[] = []
  try {
    prices = (await call<{ prices?: number[] }>($, rt.api, 'GET', `/api/cards/${top.id}/history`)).prices ?? []
  } catch {
    prices = []
  }
  await setHistories($, h => {
    const next = { ...h, [top.id]: prices }
    const keys = Object.keys(next)
    for (const k of keys.slice(0, Math.max(0, keys.length - 40))) delete next[k]
    return next
  })
}

async function topOf($: $, mode: Mode): Promise<Card | undefined> {
  return (await read($, stacks))[mode].cards[0]
}

async function dropCard($: $, mode: Mode, id: string): Promise<void> {
  rt.gone.add(id)
  await setStacks($, s => ({ ...s, [mode]: { ...s[mode], cards: s[mode].cards.filter(c => c.id !== id) } }))
}

async function pass($: $, mode: Mode): Promise<void> {
  const top = await topOf($, mode)
  if (!top) return
  await dropCard($, mode, top.id)
  await setLastPass($, () => ({ card: top, mode }))
  await setFlash($, () => null)
  try {
    await call($, rt.api, 'POST', `/api/cards/${top.id}/swipe`, { direction: 'left', mode })
  } catch (err) {
    await say($, errorText(err), 'error')
  }
  const after = await read($, stacks)
  if (mode === 'for_you' && after.for_you.cards.length === 0 && after.remix.cards.length > 0) {
    await setTab($, () => 'remix')
    await say($, 'For You is empty: switched to Remix.', 'warn')
  }
  await ensureHistory($, mode)
}

async function undo($: $): Promise<void> {
  const lp = await read($, lastPass)
  if (!lp) return
  await setLastPass($, () => null)
  try {
    await call($, rt.api, 'DELETE', `/api/cards/${lp.card.id}/swipe`)
  } catch (err) {
    await say($, errorText(err), 'error')
    return
  }
  rt.gone.delete(lp.card.id)
  await setStacks($, s => ({ ...s, [lp.mode]: { ...s[lp.mode], cards: [lp.card, ...s[lp.mode].cards.filter(c => c.id !== lp.card.id)] } }))
  await setTab($, () => lp.mode)
}

async function toggleSave($: $, mode: Mode): Promise<void> {
  const top = await topOf($, mode)
  if (!top) return
  try {
    await call($, rt.api, 'POST', `/api/cards/${top.id}/save`, { saved: !top.saved })
  } catch (err) {
    await say($, errorText(err), 'error')
    return
  }
  await setStacks($, s => ({
    ...s,
    [mode]: { ...s[mode], cards: s[mode].cards.map(c => (c.id === top.id ? { ...c, saved: !top.saved } : c)) },
  }))
}

async function follow($: $, userId: string, doFollow: boolean, handle?: string | null): Promise<boolean> {
  try {
    await call($, rt.api, doFollow ? 'POST' : 'DELETE', `/api/follow/${userId}`)
  } catch (err) {
    await say($, errorText(err), 'error')
    return false
  }
  await say($, `${doFollow ? 'Following' : 'Unfollowed'} @${handle ?? 'them'}`)
  return true
}

// ------------------------------------------------------------ quote

function stopQuoteTimer(): void {
  rt.quoteTimer?.cancel()
  rt.quoteTimer = null
}

async function trade($: $, mode: Mode): Promise<void> {
  const top = await topOf($, mode)
  if (!top) return
  await setOverlay($, () => ({ kind: 'quote', card: top, mode, status: 'loading' }))
  await fetchQuote($)
}

async function fetchQuote($: $): Promise<void> {
  const ov = await read($, overlay)
  if (ov?.kind !== 'quote') return
  const custom = (await read($, customs))[ov.card.id] ?? {}
  await setOverlay($, o => (o?.kind === 'quote' ? { kind: 'quote', card: o.card, mode: o.mode, status: 'loading' } : o))
  try {
    const quote = await call<Quote>($, rt.api, 'POST', `/api/cards/${ov.card.id}/quote`, { mode: ov.mode, ...custom })
    const deadline = (await $.clock.now()) + (quote.ttl_s ?? 20) * 1000
    await setOverlay($, o =>
      o?.kind === 'quote' && o.card.id === ov.card.id ? plain({ kind: 'quote', card: o.card, mode: o.mode, status: 'ready', quote, deadline }) : o,
    )
    await setClockNow($, () => deadline - (quote.ttl_s ?? 20) * 1000)
    stopQuoteTimer()
    rt.quoteTimer = $.clock.every(1000, () => {
      void job('quote-tick', async () => {
        const cur = await read($, overlay)
        if (cur?.kind !== 'quote' || cur.status !== 'ready') {
          stopQuoteTimer()
          return
        }
        const now = await $.clock.now()
        await setClockNow($, () => now)
        if (cur.deadline && now > cur.deadline + 1000) stopQuoteTimer()
      })
    })
  } catch (err) {
    await setOverlay($, o => (o?.kind === 'quote' ? { kind: 'quote', card: o.card, mode: o.mode, status: 'error', error: errorText(err) } : o))
  }
}

async function confirmQuote($: $): Promise<void> {
  const ov = await read($, overlay)
  if (ov?.kind !== 'quote' || ov.status !== 'ready' || !ov.quote) return
  if (ov.deadline && (await $.clock.now()) > ov.deadline) return
  const quote = ov.quote
  await setOverlay($, o => (o?.kind === 'quote' ? { ...o, status: 'placing' } : o))
  let pos: { status?: string }
  try {
    pos = (await call<{ position?: { status?: string } }>($, rt.api, 'POST', `/api/quotes/${quote.id}/confirm`)).position ?? {}
  } catch (err) {
    await setOverlay($, o => (o?.kind === 'quote' ? { ...o, status: 'ready', error: errorText(err) } : o))
    return
  }
  stopQuoteTimer()
  await dropCard($, ov.mode, ov.card.id)
  await setOverlay($, () => null)
  await setCustoms($, c => {
    const next = { ...c }
    delete next[ov.card.id]
    return next
  })
  const status = (pos.status ?? 'open').replace(/^\w/, ch => ch.toUpperCase())
  await say($, `✓ ${status}: ${ov.card.market.outcome} on ${ov.card.market.title.slice(0, 60)}. Your agent is learning from this trade.`)
  rt.last.positions = 0
  void job('summary', () => refreshSummary($))
  await ensureHistory($, ov.mode)
}

async function cancelQuote($: $): Promise<void> {
  const ov = await read($, overlay)
  stopQuoteTimer()
  await setOverlay($, () => null)
  if (ov?.kind === 'quote' && ov.quote && ov.status !== 'placing') {
    try {
      await call($, rt.api, 'POST', `/api/quotes/${ov.quote.id}/cancel`)
    } catch {
      // The quote expires on its own.
    }
  }
}

// ------------------------------------------------------------ edit

async function openEdit($: $, mode: Mode): Promise<void> {
  const top = await topOf($, mode)
  if (!top) return
  const custom = (await read($, customs))[top.id] ?? {}
  const n = F.numbers(top, custom, mode, (await read($, profile)).defaultStake)
  const num = (v: number) => String(Number(v.toFixed(2)))
  await setOverlay($, () => ({
    kind: 'edit',
    card: top,
    mode,
    draft: { entry: num(n.entry * 100), stake: num(n.stake), target: num(n.target * 100), stop: num(n.stop * 100), hours: num(n.hours) },
  }))
}

async function saveEdit($: $): Promise<void> {
  const ov = await read($, overlay)
  if (ov?.kind !== 'edit') return
  const custom = (await read($, customs))[ov.card.id] ?? {}
  const n = F.numbers(ov.card, custom, ov.mode, (await read($, profile)).defaultStake)
  const out: Custom = { ...custom }
  try {
    const d = ov.draft
    const entry = F.parsePrice(d.entry ?? '')
    if (ov.mode !== 'remix' && entry !== null && Math.abs(entry - n.entry) > 1e-9) out.entry_price = Number(entry.toFixed(4))
    const stake = F.parseNumber(d.stake ?? '')
    if (stake !== null && Math.abs(stake - n.stake) > 1e-9) out.stake_usd = Number(stake.toFixed(4))
    const target = F.parsePrice(d.target ?? '')
    if (target !== null && Math.abs(target - n.target) > 1e-9) out.target_price = Number(target.toFixed(4))
    const stop = F.parsePrice(d.stop ?? '')
    if (stop !== null && Math.abs(stop - n.stop) > 1e-9) out.stop_loss = Number(stop.toFixed(4))
    const h = F.parseNumber(d.hours ?? '')
    if (h !== null && Math.abs(h - n.hours) > 1e-9) out.time_limit_hours = Math.round(h)
  } catch {
    await setOverlay($, o => (o?.kind === 'edit' ? { ...o, error: 'Numbers only, e.g. 42 for 42¢.' } : o))
    return
  }
  await setCustoms($, c => ({ ...c, [ov.card.id]: out }))
  await setOverlay($, () => null)
}

async function resetEdit($: $): Promise<void> {
  const ov = await read($, overlay)
  if (ov?.kind !== 'edit') return
  await setCustoms($, c => {
    const next = { ...c }
    delete next[ov.card.id]
    return next
  })
  await setOverlay($, () => null)
}

// ------------------------------------------------------------ reasoning

function reasoningText(card: Card, data: { reasoning?: unknown; hedera?: Record<string, unknown> | null }): string {
  const out: string[] = []
  const ev = card.event ?? {}
  if (ev.headline) out.push(ev.url ? `**News:** [${ev.headline}](${ev.url})` : `**News:** ${ev.headline}`, '')
  const r = data.reasoning
  const show = (v: unknown): string => (v && typeof v === 'object' ? Object.entries(v).map(([k, x]) => `${k}: ${String(x)}`).join(', ') : String(v))
  if (r && typeof r === 'object' && !Array.isArray(r)) {
    for (const [key, value] of Object.entries(r)) {
      if (value === null || value === '' || (Array.isArray(value) && !value.length)) continue
      out.push(`### ${key.replace(/_/g, ' ').replace(/\b\w/g, ch => ch.toUpperCase())}`)
      if (Array.isArray(value)) value.forEach(item => out.push(`- ${show(item)}`))
      else if (value && typeof value === 'object') Object.entries(value).forEach(([k, v]) => out.push(`- ${k}: ${String(v)}`))
      else out.push(String(value))
      out.push('')
    }
  } else if (r) {
    out.push(String(r), '')
  }
  const h = data.hedera ?? {}
  out.push('### Hedera Consensus Service')
  if (h.topic_id) {
    const seqs = Array.isArray(h.sequence_numbers) ? h.sequence_numbers.join(', ') : '—'
    out.push(`Topic ${String(h.topic_id)} · messages ${seqs || '—'}`)
    if (typeof h.hashscan_url === 'string') out.push(`[Open on HashScan](${h.hashscan_url})`)
    out.push(`sha256 \`${String(h.sha256 ?? '—')}\``)
    const v = (h.verification ?? {}) as Record<string, unknown>
    if (Object.keys(v).length) {
      const ok = Boolean(v.ok || v.verified || v.match)
      out.push(ok ? '✓ The on-chain copy matches this reasoning.' : `✗ Could not verify: ${String(v.error ?? 'mismatch')}`)
    }
  } else {
    out.push(`${String(h.status ?? 'not published')} ${String(h.error ?? '')}`.trim())
  }
  return out.join('\n')
}

async function openReasoning($: $, mode: Mode): Promise<void> {
  const top = await topOf($, mode)
  if (!top) return
  await setOverlay($, () => ({ kind: 'reasoning', card: top }))
  try {
    const data = await call<{ reasoning?: unknown; hedera?: Record<string, unknown> | null }>($, rt.api, 'GET', `/api/cards/${top.id}/reasoning`, undefined, {
      verify: '1',
    })
    const text = reasoningText(top, data)
    await setOverlay($, o => (o?.kind === 'reasoning' && o.card.id === top.id ? { kind: 'reasoning', card: top, text } : o))
  } catch (err) {
    await setOverlay($, o => (o?.kind === 'reasoning' ? { kind: 'reasoning', card: o.card, error: errorText(err) } : o))
  }
}

// ------------------------------------------------------------ people, wallet, news

async function searchPeople($: $, q: string): Promise<void> {
  await setOverlay($, o => (o?.kind === 'people' ? { ...o, query: q } : { kind: 'people', query: q }))
  try {
    const people = (await call<{ people?: Person[] }>($, rt.api, 'GET', '/api/people', undefined, { q })).people ?? []
    await setOverlay($, o => (o?.kind === 'people' ? plain({ kind: 'people', query: o.query, people }) : o))
  } catch (err) {
    await setOverlay($, o => (o?.kind === 'people' ? { kind: 'people', query: o.query, error: errorText(err) } : o))
  }
}

async function toggleFollow($: $, person: Person): Promise<void> {
  if (!(await follow($, person.user_id, !person.following, person.handle))) return
  await setOverlay($, o =>
    o?.kind === 'people' && o.people
      ? { ...o, people: o.people.map(p => (p.user_id === person.user_id ? { ...p, following: !person.following } : p)) }
      : o,
  )
  rt.last.feed = 0
}

async function loadWallet($: $): Promise<void> {
  rt.last.wallet = await $.clock.now()
  let w: Wallet
  try {
    w = await call<Wallet>($, rt.api, 'GET', '/api/wallet')
  } catch (err) {
    await setOverlay($, () => ({ kind: 'wallet', error: errorText(err) }))
    return
  }
  if (!w.deposit_wallet && w.privy_configured && (!w.status || w.status === 'pending' || w.status === 'error')) {
    try {
      await call($, rt.api, 'POST', '/api/wallet/setup')
    } catch {
      // Shown as the wallet's own error on the next refresh.
    }
  }
  await setOverlay($, o => (o === null || o.kind === 'wallet' ? plain({ kind: 'wallet', wallet: w }) : o))
}

async function startSwiping($: $): Promise<void> {
  await $.store.set(fundedKey(), true)
  await setOverlay($, () => null)
  await setPhase($, () => ({ step: 'ready' }))
  await refreshFeeds($)
  void job('summary', () => refreshSummary($))
}

async function feedNews($: $, headline: string): Promise<void> {
  try {
    await call($, rt.api, 'POST', '/api/agent/simulate', headline.trim() ? { headline: headline.trim() } : {})
  } catch (err) {
    await setOverlay($, o => (o?.kind === 'news' ? { kind: 'news', error: errorText(err) } : o))
    return
  }
  await setOverlay($, () => null)
  await say($, 'Your agent is reading it. Cards land here in about a minute.')
}

// ------------------------------------------------------------ positions, agent, notes, status line

async function loadPositions($: $): Promise<void> {
  rt.last.positions = await $.clock.now()
  try {
    const data = await call<{ positions?: Position[]; summary?: Summary }>($, rt.api, 'GET', '/api/positions', undefined, { status: 'all' })
    await setPositions($, () => plain({ rows: data.positions ?? [], summary: data.summary ?? {} }))
  } catch (err) {
    await setPositions($, p => ({ rows: p?.rows ?? [], summary: p?.summary ?? {}, error: errorText(err) }))
  }
}

async function closePosition($: $, p: Position): Promise<void> {
  if ((await read($, armed)) !== p.id) {
    await setArmed($, () => p.id)
    await say($, `Press Close again to close ${p.outcome ?? ''} on ${(p.title ?? '').slice(0, 40)}.`, 'warn')
    return
  }
  await setArmed($, () => null)
  try {
    await call($, rt.api, 'POST', `/api/positions/${p.id}/close`)
    await say($, 'Position closed.')
  } catch (err) {
    await say($, errorText(err), 'error')
  }
  await loadPositions($)
  void job('summary', () => refreshSummary($))
}

async function loadAgent($: $): Promise<void> {
  rt.last.agent = await $.clock.now()
  try {
    const data = await call<AgentResponse>($, rt.api, 'GET', '/api/agent')
    const view: AgentView = {
      ...(data.agent ?? {}),
      memory: { nodes: data.memory?.nodes ?? 0, edges: data.memory?.edges ?? 0 },
      triggers: data.triggers ?? [],
      events: (data.events ?? []).slice(0, 8),
    }
    await setAgentView($, () => plain(view))
  } catch (err) {
    await setAgentView($, a => ({ ...(a ?? { memory: { nodes: 0, edges: 0 }, triggers: [], events: [] }), error: errorText(err) }))
  }
}

async function togglePause($: $): Promise<void> {
  const a = await read($, agentView)
  const status = a?.status === 'active' ? 'paused' : 'active'
  try {
    await call($, rt.api, 'PATCH', '/api/agent', { status })
    await say($, `Agent ${status}.`)
  } catch (err) {
    await say($, errorText(err), 'error')
  }
  await loadAgent($)
}

async function pollNotes($: $): Promise<void> {
  rt.last.notes = await $.clock.now()
  const data = await call<{ notifications?: { id: string; kind?: string; title?: string }[] }>($, rt.api, 'GET', '/api/notifications')
  const learned = (data.notifications ?? []).filter(n => n.kind === 'learned')
  if (rt.seenNotes === null) {
    rt.seenNotes = new Set(learned.map(n => n.id))
    return
  }
  for (const n of [...learned].reverse()) {
    if (!rt.seenNotes.has(n.id)) {
      rt.seenNotes.add(n.id)
      $.ui.toast(`Your agent learned: ${n.title ?? ''}`)
    }
  }
}

async function refreshSummary($: $): Promise<void> {
  rt.last.summary = await $.clock.now()
  const data = await call<{ summary?: Summary }>($, rt.api, 'GET', '/api/positions', undefined, { status: 'open' })
  const s = data.summary ?? {}
  await setSummary($, () => plain(s))
  const cards = (await read($, stacks)).for_you.cards.length
  $.ui.status(`Ticksy · ${cards} card${cards === 1 ? '' : 's'} · ${s.open ?? 0} open · ${F.usd(s.unrealized_pnl ?? 0, true)} · ${s.trading_mode ?? ''}`)
}

// ------------------------------------------------------------ onboarding

async function startOnboarding($: $): Promise<void> {
  const ob = await read($, onboarding)
  if (ob.categories.length && !ob.error) return
  await setOnboarding($, o => ({ ...o, loading: true }))
  try {
    const data = await call<{ categories?: Onboarding['categories'] }>($, rt.api, 'GET', '/api/onboarding/categories')
    await setOnboarding($, () => plain({ ...FRESH_ONBOARDING, categories: data.categories ?? [] }))
  } catch (err) {
    await setOnboarding($, o => ({ ...o, loading: false, error: errorText(err) }))
  }
}

function pathOf(ob: Onboarding): string[] {
  const slug = ob.chosen[ob.catIndex] ?? ''
  const cat = ob.categories.find(c => c.slug === slug)
  return [cat?.label ?? slug, ...ob.trail.map(t => t.label)]
}

async function loadTopics($: $): Promise<void> {
  const ob = await read($, onboarding)
  const slug = ob.chosen[ob.catIndex]
  if (!slug) return
  const tag = ob.trail[ob.trail.length - 1]?.slug ?? slug
  const path = pathOf(ob)
  await setOnboarding($, o => ({ ...o, loading: true, options: [] }))
  type Chip = { slug: string; label: string; event_count?: number; volume_24h?: number; examples?: string[] }
  type Ev = { slug?: string; title: string; volume_24h?: number; tags?: string[] }
  try {
    const data = await call<{ chips?: Chip[]; events?: Ev[] }>($, rt.api, 'GET', '/api/onboarding/topics', undefined, { tag })
    const options: TopicOption[] = []
    for (const chip of data.chips ?? []) {
      options.push({
        key: `tag:${chip.slug}`,
        label: chip.label,
        kind: 'tag',
        slug: chip.slug,
        category: slug,
        path: [...path, chip.label].slice(0, 6),
        tags: [chip.label],
        note: `${chip.event_count ?? 0} markets · $${F.compact(chip.volume_24h)} 24h`,
      })
    }
    for (const ev of data.events ?? []) {
      options.push({
        key: `event:${ev.slug ?? ev.title}`,
        label: ev.title.slice(0, 120),
        kind: 'event',
        slug: ev.slug ?? '',
        category: slug,
        path: path.slice(0, 6),
        tags: (ev.tags ?? []).slice(0, 8),
        note: `$${F.compact(ev.volume_24h)} 24h`,
      })
    }
    await setOnboarding($, o => plain({ ...o, loading: false, options, error: undefined }))
  } catch (err) {
    await setOnboarding($, o => ({ ...o, loading: false, error: errorText(err) }))
  }
}

function counts(ob: Onboarding): { topics: number; markets: number } {
  const picks = Object.values(ob.picks)
  const markets = picks.filter(t => t.kind === 'event').length
  return { topics: picks.length - markets, markets }
}

async function togglePick($: $, option: TopicOption): Promise<void> {
  const ob = await read($, onboarding)
  if (!ob.picks[option.key]) {
    const { topics, markets } = counts(ob)
    if ((option.kind === 'event' && markets >= MAX_MARKETS) || (option.kind !== 'event' && topics >= MAX_TOPICS)) {
      await say($, `Up to ${option.kind === 'event' ? MAX_MARKETS : MAX_TOPICS} of those.`, 'warn')
      return
    }
  }
  await setOnboarding($, o => {
    const picks = { ...o.picks }
    if (picks[option.key]) delete picks[option.key]
    else {
      const { key: _key, note: _note, ...topic } = option
      picks[option.key] = topic as Topic
    }
    return { ...o, picks }
  })
}

async function onboardingNext($: $): Promise<void> {
  const ob = await read($, onboarding)
  if (ob.stage === 'categories') {
    if (!ob.chosen.length) {
      await say($, 'Pick at least one category.', 'warn')
      return
    }
    await setOnboarding($, o => ({ ...o, stage: 'topics', catIndex: 0, trail: [], chosen: o.chosen.slice(0, 6) }))
    await setFlash($, () => null)
    await loadTopics($)
  } else if (ob.stage === 'topics') {
    if (ob.trail.length) {
      await setOnboarding($, o => ({ ...o, trail: o.trail.slice(0, -1) }))
      await loadTopics($)
    } else if (ob.catIndex + 1 < ob.chosen.length) {
      await setOnboarding($, o => ({ ...o, catIndex: o.catIndex + 1 }))
      await loadTopics($)
    } else {
      await setOnboarding($, o => ({ ...o, stage: 'stake' }))
    }
  } else if (ob.stage === 'stake') {
    const stake = Number(ob.stake || 10)
    const maxStake = Number(ob.maxStake || 50)
    if (!Number.isFinite(stake) || !Number.isFinite(maxStake) || stake <= 0) {
      await setOnboarding($, o => ({ ...o, error: 'Stake must be a number, e.g. 10.' }))
      return
    }
    try {
      await call($, rt.api, 'POST', '/api/onboarding/complete', {
        categories: ob.chosen,
        topics: Object.values(ob.picks),
        risk: { stake_usd: stake, max_stake_usd: Math.max(stake, maxStake) },
      })
    } catch (err) {
      await setOnboarding($, o => ({ ...o, error: errorText(err) }))
      return
    }
    rt.last.onboarding = 0
    await setOnboarding($, o => plain({ ...o, stage: 'building', steps: [], error: undefined }))
  } else if (ob.stage === 'done') {
    await setOnboarding($, () => FRESH_ONBOARDING)
    await enter($)
  }
}

async function pollOnboarding($: $): Promise<void> {
  rt.last.onboarding = await $.clock.now()
  const st = await call<{ status?: string; error?: string; steps?: Onboarding['steps'] }>($, rt.api, 'GET', '/api/onboarding/status')
  const steps = plain(st.steps ?? [])
  if (st.status === 'done') await setOnboarding($, o => ({ ...o, stage: 'done', steps }))
  else if (st.status === 'error') await setOnboarding($, o => ({ ...o, stage: 'stake', steps, error: `Building failed: ${st.error ?? ''}` }))
  else await setOnboarding($, o => ({ ...o, steps }))
}

// ------------------------------------------------------------ the clock

async function tick($: $): Promise<void> {
  const now = await $.clock.now()
  const ph = await read($, phase)
  const open = await paneOpen($)
  if (ph.step === 'offline') {
    if (open && now - rt.last.boot > 15_000) void boot($)
    return
  }
  // Still "Connecting…" long after the last boot began: something hung; start over.
  if (ph.step === 'boot') {
    if (now - rt.last.boot > BOOT_STALE_MS) void boot($, true)
    return
  }
  if (ph.step === 'onboarding') {
    const ob = await read($, onboarding)
    if (ob.stage === 'building' && now - rt.last.onboarding >= 2_000) void job('onboarding', () => pollOnboarding($))
    return
  }
  const ov = await read($, overlay)
  if (open && (ph.step === 'fund' || ov?.kind === 'wallet') && now - rt.last.wallet >= 6_000) void job('wallet', () => loadWallet($))
  if (ph.step !== 'ready') return
  if (open) {
    if (now - rt.last.feed >= 12_000) void refreshFeeds($)
    const t = await read($, tab)
    if (t === 'positions' && now - rt.last.positions >= 15_000) void job('positions', () => loadPositions($))
    if (t === 'agent' && now - rt.last.agent >= 10_000) void job('agent', () => loadAgent($))
    if (now - rt.last.notes >= 8_000) void job('notes', () => pollNotes($))
  }
  if (now - rt.last.summary >= 30_000) void job('summary', () => refreshSummary($))
}

async function switchTab($: $, to: Tab): Promise<void> {
  await setTab($, () => to)
  await setFlash($, () => null)
  if (to === 'positions') void job('positions', () => loadPositions($))
  if (to === 'agent') void job('agent', () => loadAgent($))
}

const TAB_KEYS: Record<string, Tab> = { '1': 'for_you', '2': 'remix', '3': 'positions', '4': 'agent' }
const TABS = Object.values(TAB_KEYS)

/** The tab a tab button's key (`tab:remix`) opens; undefined for any other element. */
const tabOf = (element: string | undefined): Tab | undefined => TABS.find(t => element === `tab:${t}`)

/**
 * A key from the arrow-key bar (hooks/keys.tsx), which holds the keyboard after a click:
 * the same actions the panel's buttons and their hotkeys run, plus ← / → and Enter.
 */
async function keyAction($: $, key: string): Promise<void> {
  const ov = await read($, overlay)
  if (ov?.kind === 'quote') {
    if (key === 'return' || key === 'y') await confirmQuote($)
    else if (key === 'left' || key === 'b' || key === 'backspace') await cancelQuote($)
    else if (key === 'r' && ov.status !== 'loading' && ov.status !== 'placing') await fetchQuote($)
    return
  }
  if (ov) return
  if (key === 'q') return closePane($)
  if (key === 'n') {
    await setOverlay($, () => ({ kind: 'news' }))
    return
  }
  if (key === 'f') return searchPeople($, '')
  if (key === 'w') {
    await setOverlay($, () => ({ kind: 'wallet' }))
    return loadWallet($)
  }
  const to = TAB_KEYS[key]
  if (to) return switchTab($, to)
  const t = await read($, tab)
  if (t === 'agent' && key === 'a') return togglePause($)
  if (!isMode(t)) return
  if (key === 'left' || key === 'p') return pass($, t)
  if (key === 'right' || key === 't') return trade($, t)
  if (key === 'e') return openEdit($, t)
  if (key === 'r') return openReasoning($, t)
  if (key === 's') return toggleSave($, t)
  if (key === 'u') return undo($)
}

export const register: Register = (on, options) => {
  const opts = (options ?? {}) as Record<string, unknown>
  rt.base = TICKSY_API
  rt.api = { base: rt.base }
  rt.autoOpen = opts.autoOpen !== false
  rt.closeWhenDone = opts.closeWhenDone === true

  // ------------------------------------------------------------ hooks

  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'ticksy',
      description: 'Open Ticksy: swipe Polymarket cards while Claude works',
      argumentHint: '[close | logout]',
    })
    rt.ticker?.cancel()
    rt.ticker = $.clock.every(2_000, () => {
      void job('tick', () => tick($))
    })
    void boot($)
    // After an update reloads the plugin, a panel that stayed open picks up the current look.
    if (await paneOpen($)) void $.ui.open({ id: PANE, title: 'Ticksy', backgroundColor: 'transparent' })
    return next(e)
  })

  on('command.run', { command: 'ticksy' }, async ($, e) => {
    const arg = e.args.trim().toLowerCase()
    rt.fullscreen = e.presentation.isFullscreen
    if (arg === 'close') {
      await closePane($)
      return { text: 'Ticksy closed.', isTextDisplayOnly: true }
    }
    if (arg === 'logout') {
      await logout($)
      return { text: 'Logged out of Ticksy on this machine.', isTextDisplayOnly: true }
    }
    const ph = await read($, phase)
    if (ph.step === 'offline' || ph.step === 'boot') void boot($, true)
    await $.ui.open({ id: PANE, title: 'Ticksy', focus: true, backgroundColor: 'transparent' })
    return { text: 'Ticksy is open. Esc gives the keys back to the prompt.', isTextDisplayOnly: true }
  })

  // Claude starts working: open the panel beside it.
  on('turn.start', async ($, e, next) => {
    if (e.agentId !== undefined) return next(e)
    const now = await $.clock.now()
    await setClaude($, () => ({ state: 'working', at: now }))
    const ph = await read($, phase)
    if (rt.autoOpen && ph.step !== 'offline' && rt.fullscreen !== false && !(await paneOpen($))) {
      // Transparent: the terminal's own background shows through, so the panel reads as part of it.
      void $.ui.open({ id: PANE, title: 'Ticksy', backgroundColor: 'transparent' })
    }
    return next(e)
  })

  // Claude is done: say so in the panel, or close it if the person asked for that.
  on('turn.complete', async ($, e, next) => {
    const out = await next(e)
    if (e.agentId === undefined) {
      const now = await $.clock.now()
      const stopped = e.reason === 'aborted'
      await setClaude($, () => ({ state: stopped ? 'idle' : 'done', at: now }))
      if (!stopped && (await paneOpen($))) {
        if (rt.closeWhenDone) await closePane($)
        else $.ui.toast('Claude finished. Back to work!')
      }
    }
    return out
  })

  // Claude stopped to ask permission: it waits on the person until they answer.
  // This hook only watches: the decision always goes on to Claude Code, even if the hook fails.
  on('classic.PermissionRequest', async ($, e, next) => {
    const now = await $.clock.now()
    await setClaude($, () => ({ state: 'needs-you', at: now }))
    if (await paneOpen($)) $.ui.toast('Claude needs your approval. Press Esc and answer it.')
    return next(e)
  }).catch(($, e, next) => next(e))

  // Once a tool runs again, the person has answered.
  on('tool.call', async ($, e, next) => {
    const out = await next(e)
    try {
      if ((await read($, claude)).state === 'needs-you') await setClaude($, c => ({ ...c, state: 'working' }))
    } catch {
      // The panel's banner only.
    }
    return out
  }).catch(($, e, next) => next(e))

  // Where the focus is, for the arrow keys below. A tab also opens as soon as the person
  // moves the focus onto it (Tab, a click), as it does under ← / →.
  on('ui.focus', { component: 'Pane', requestId: PANE }, async ($, e, next) => {
    const out = await next(e)
    try {
      if (out.deny !== undefined) return out
      rt.ring = e.element
      const to = e.origin.kind === 'person' ? tabOf(e.element) : undefined
      if (to && to !== (await read($, tab))) await switchTab($, to)
    } catch {
      // The tab only; the focus has already moved.
    }
    return out
  }).catch(($, e, next) => next(e))

  // The arrow keys, which the keybinding in the README puts on the scroll keys (why: the
  // top of nav.ts): the panel stays put and the focus moves. The wheel still scrolls,
  // and ↑ / ↓ with nowhere to go page through a long panel instead.
  on('ui.scroll', { component: 'Pane', requestId: PANE }, async ($, e, next) => {
    const key = e.origin.kind === 'person' && e.pointer === undefined ? arrowOf(e) : undefined
    if (!key) return next(e)
    const t = await read($, tab)
    const target = moveFocus(rt.grid, rt.ring, key.arrow, key.times, `tab:${t}`)
    const along = key.arrow === 'left' || key.arrow === 'right'
    if (target === undefined) return along ? {} : next(e)
    // Kept even if the move is refused, so the next press goes on from here.
    rt.ring = target
    await $.ui.focus({ requestId: PANE, key: target }).catch(() => undefined)
    const to = along ? tabOf(target) : undefined
    if (to && to !== t) await switchTab($, to)
    return {}
  }).catch(($, e, next) => next(e))

  // The card's surface module: a left or right click, or ← / → once it has the keys.
  // The card (a click) and the arrow-key bar (a key) post here from their surface modules.
  on('ui.message', async ($, e, next) => {
    const data = (e.data ?? {}) as { action?: string; id?: string; key?: string }
    if (data.action === 'key' && typeof data.key === 'string') {
      await keyAction($, data.key)
      return next(e)
    }
    const t = await read($, tab)
    if (isMode(t) && (await read($, overlay)) === null) {
      const top = await topOf($, t)
      if (top && top.id === data.id) {
        if (data.action === 'pass') await pass($, t)
        else if (data.action === 'trade') await trade($, t)
      }
    }
    return next(e)
  })

  // ------------------------------------------------------------ drawing

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const el: El = $.ui.resolve(e)
    const { Box, Text, Button, Input, Link, Markdown } = el
    if (e.viewport?.isFullscreen !== undefined) rt.fullscreen = e.viewport.isFullscreen
    // Without the keys the panel's focus is gone; the next arrow starts on the tab you're on.
    if (!e.props.isFocused) rt.ring = undefined
    const now = Math.max(await read($, clockNow), await $.clock.now())

    const ph = await read($, phase)
    const fl = await read($, flash)
    const cl = await read($, claude)

    const segs = (line: Line) =>
      line.length === 0 ? (
        <Text> </Text>
      ) : (
        <Text>
          {line.map(([text, code]) => {
            const parts = code.split(' ').filter(Boolean)
            const color = parts.find(p => !['b', 'd', 'i', 'inverse'].includes(p))
            return (
              <Text
                bold={parts.includes('b')}
                dimColor={parts.includes('d')}
                italic={parts.includes('i')}
                inverse={parts.includes('inverse')}
                {...(color ? { color } : {})}
              >
                {text}
              </Text>
            )
          })}
        </Text>
      )

    /**
     * An action as a key chip: the engine draws a plain Button with a hotkey as `p: Pass`,
     * so the key to press is always on screen, and a click works the same.
     */
    const act = (k: string, hot: string, label: string, onPress: () => unknown, opts: { color?: string; bold?: boolean; focus?: boolean } = {}) => (
      // The keyed Box is what the pointer hovers: the label underlines under the mouse.
      <Box key={`hover:${k}`}>
        <Button key={k} plain hotkey={hot} hover={{ underline: true }} {...(opts.focus ? { autoFocus: true as const } : {})} onPress={() => void onPress()}>
          <Text bold={opts.bold ?? false} {...(opts.color ? { color: opts.color } : {})}>
            {label}
          </Text>
        </Button>
      </Box>
    )
    const row = (...items: RenderChildren[]) => (
      <Box flexDirection="row" flexWrap="wrap" columnGap={3}>
        {items}
      </Box>
    )

    // -- Claude's state, on top of every screen
    const banner = (() => {
      if (cl.state === 'working') {
        const mins = Math.floor((now - cl.at) / 60_000)
        return <Text color="warning">⟳ Claude is working{mins > 0 ? ` · ${mins}m` : ''}</Text>
      }
      if (cl.state === 'needs-you') {
        return (
          <Text color="permission" bold>
            ! Claude needs your approval. Press Esc and answer it.
          </Text>
        )
      }
      if (cl.state === 'done') {
        return (
          <Box flexDirection="column">
            <Text color="success" bold>
              ✓ Claude finished. Back to work!
            </Text>
            {row(
              act('back', 'q', 'Back to Claude', () => closePane($), { color: 'success', bold: true }),
              act('keep', 'k', 'Keep playing', () => setClaude($, c => ({ ...c, state: 'idle' }))),
            )}
          </Box>
        )
      }
      return null
    })()

    const flashLine = fl ? (
      <Text color={fl.tone === 'error' ? 'error' : fl.tone === 'warn' ? 'warning' : 'success'}>{fl.text}</Text>
    ) : null

    // The arrow-key bar: one click on it and ← / → swipe (the panel's own focus ring keeps
    // the arrows otherwise). Only where the surface hands a region raw keys.
    const keysBar = (screen: 'card' | 'quote') => {
      if (e.surface !== 'terminal' && e.surface !== 'desktop') return null
      const { Client } = $.ui.resolve(e)
      return (
        <Box marginTop={1}>
          <Client key="keys" module="./keys.tsx" props={{ screen }} />
        </Box>
      )
    }

    // "Back to Claude" holds q while Claude's done banner shows.
    const exitButton = cl.state === 'done' ? null : act('exit', 'q', 'Close', () => closePane($))

    // One line on top: who you are and how you're doing.
    const prof = await read($, profile)
    const sum = await read($, summary)
    const tradeMode = sum?.trading_mode ?? prof.tradingMode
    const titleLine = (
      <Text>
        <Text bold color="claude">
          Ticksy
        </Text>
        <Text dimColor>
          {prof.handle ? `   @${prof.handle}` : ''}
          {sum ? `   ${sum.open ?? 0} open   ` : ''}
        </Text>
        {sum ? <Text color={(sum.unrealized_pnl ?? 0) >= 0 ? 'success' : 'error'}>{F.usd(sum.unrealized_pnl ?? 0, true)}</Text> : null}
        <Text dimColor>{tradeMode ? `   ${tradeMode}` : ''}</Text>
      </Text>
    )

    // How to drive it, at the bottom of every screen.
    const hint = (
      <Text dimColor>
        {e.props.isFocused
          ? 'Press the key beside an action, or click it  ·  Tab moves  ·  Esc back to Claude'
          : 'Click the panel to use the keys  ·  Esc back to Claude'}
      </Text>
    )

    // No borders or rules: sections are set apart by space alone, so the panel reads as
    // part of the terminal rather than a box beside it.
    // Every screen is drawn through here, so this is where the arrow keys learn its rows.
    const frame = (...body: RenderChildren[]) => {
      const tree = (
        <Box flexDirection="column" paddingX={1}>
          {titleLine}
          {banner ? <Box marginTop={1}>{banner}</Box> : null}
          {flashLine ? <Box marginTop={1}>{flashLine}</Box> : null}
          <Box flexDirection="column" marginTop={1}>
            {body}
          </Box>
          <Box marginTop={1}>{hint}</Box>
        </Box>
      )
      rt.grid = gridOf(tree)
      return tree
    }

    // -- before the stack: connecting, offline, name, onboarding, funding
    if (ph.step === 'boot') return frame(<Text dimColor>Connecting to Ticksy at {rt.base}…</Text>)

    if (ph.step === 'offline') {
      return frame(
        <Text color="error">{ph.message ?? `Can't reach the Ticksy API at ${rt.base}.`}</Text>,
        <Text dimColor>Check your connection. Ticksy tries again by itself every 15 s, or press Retry.</Text>,
        row(act('retry', 'r', 'Retry', () => boot($, true), { color: 'success', bold: true }), exitButton),
      )
    }

    if (ph.step === 'name') {
      return frame(
        <Text bold>Welcome to Ticksy</Text>,
        <Text>
          Your agent reads the news, finds Polymarket markets that move on it, and deals them to you as cards. Swipe while Claude works.
        </Text>,
        ph.message ? <Text color="error">{ph.message}</Text> : null,
        <Input
          key="name"
          label="What should people call you? (shown in Remix)"
          placeholder="your name"
          submitLabel="Start"
          autoFocus
          onSubmit={value => void registerName($, value)}
        />,
        exitButton,
      )
    }

    if (ph.step === 'onboarding') {
      const ob = await read($, onboarding)
      const { topics, markets } = counts(ob)
      if (ob.stage === 'categories') {
        return frame(
          <Text bold>1/3 · What do you follow?</Text>,
          <Text dimColor>Start broad; you narrow it down next. No sports or esports.</Text>,
          ob.loading ? <Text dimColor>Loading…</Text> : null,
          ob.error ? <Text color="error">{ob.error}</Text> : null,
          ...ob.categories.map((c, i) => {
            const picked = ob.chosen.includes(c.slug)
            return (
              <Button
                key={`cat:${c.slug}`}
                plain
                {...(i < 9 ? { hotkey: String(i + 1) } : {})}
                onPress={() =>
                  void setOnboarding($, o => ({
                    ...o,
                    chosen: o.chosen.includes(c.slug) ? o.chosen.filter(s => s !== c.slug) : [...o.chosen, c.slug],
                  }))
                }
              >
                <Text color={picked ? 'success' : undefined}>{picked ? '☑ ' : '☐ '}</Text>
                <Text bold={picked}>{c.label}</Text> <Text dimColor>{c.blurb ?? ''}</Text>
              </Button>
            )
          }),
          <Box marginTop={1}>
            {row(
              act('next', 'n', 'Next →', () => onboardingNext($), { color: 'success', bold: true }),
              ob.error ? act('retry', 'r', 'Retry', () => startOnboarding($)) : null,
            )}
          </Box>,
          <Text dimColor>Press a number to tick a category, then n.</Text>,
        )
      }
      if (ob.stage === 'topics') {
        return frame(
          <Text bold>
            2/3 · {pathOf(ob).join(' › ')} <Text dimColor>(category {ob.catIndex + 1} of {ob.chosen.length})</Text>
          </Text>,
          <Text dimColor>
            Topics become news triggers ({topics}/{MAX_TOPICS}) · markets go on a watchlist ({markets}/{MAX_MARKETS})
          </Text>,
          ob.loading ? <Text dimColor>Loading what's trading on Polymarket…</Text> : null,
          ob.error ? <Text color="error">{ob.error}</Text> : null,
          ...ob.options.map((opt, i) => (
            <Box key={`row:${opt.key}`} flexDirection="row" columnGap={1}>
              <Button key={`pick:${opt.key}`} plain {...(i < 9 ? { hotkey: String(i + 1) } : {})} onPress={() => void togglePick($, opt)}>
                <Text color={ob.picks[opt.key] ? 'success' : undefined}>{ob.picks[opt.key] ? '☑ ' : '☐ '}</Text>
                <Text dimColor>{opt.kind === 'tag' ? '[topic] ' : '[market] '}</Text>
                {opt.label} <Text dimColor>{opt.note}</Text>
              </Button>
              {opt.kind === 'tag' && ob.trail.length < 3 ? (
                <Button
                  key={`drill:${opt.key}`}
                  label="more ›"
                  onPress={() =>
                    void (async () => {
                      await setOnboarding($, o => ({ ...o, trail: [...o.trail, { slug: opt.slug, label: opt.label }] }))
                      await loadTopics($)
                    })()
                  }
                />
              ) : null}
            </Box>
          )),
          <Box marginTop={1}>
            {row(
              act('next', 'n', 'Next →', () => onboardingNext($), { color: 'success', bold: true }),
              ob.trail.length
                ? act('up', 'u', '‹ Up a level', async () => {
                    await setOnboarding($, o => ({ ...o, trail: o.trail.slice(0, -1) }))
                    await loadTopics($)
                  })
                : null,
            )}
          </Box>,
          <Text dimColor>Press a number to tick a topic or market · "more ›" narrows a topic · n when done.</Text>,
        )
      }
      if (ob.stage === 'stake') {
        return frame(
          <Text bold>
            3/3 · How much per trade? <Text dimColor>({topics} topics, {markets} markets picked)</Text>
          </Text>,
          <Text dimColor>Trades are paper (no real money) unless the server is set to live.</Text>,
          ob.error ? <Text color="error">{ob.error}</Text> : null,
          <Input
            key="stake"
            label="Default stake per trade ($)"
            value={ob.stake}
            onInput={value => void setOnboarding($, o => ({ ...o, stake: value }))}
            onSubmit={() => void onboardingNext($)}
          />,
          <Input
            key="max"
            label="Max stake per trade ($)"
            value={ob.maxStake}
            onInput={value => void setOnboarding($, o => ({ ...o, maxStake: value }))}
            onSubmit={() => void onboardingNext($)}
          />,
          <Button key="build" variant="primary" label="Build my agent" onPress={() => void onboardingNext($)} />,
          <Text dimColor>Type a number, Enter to build.</Text>,
        )
      }
      const icon = (s: string) => (s === 'done' ? '✓' : s === 'running' ? '●' : s === 'error' ? '✗' : '○')
      return frame(
        <Text bold color={ob.stage === 'done' ? 'success' : undefined}>
          {ob.stage === 'done' ? 'Your agent is live.' : 'Building your agent'}
        </Text>,
        ob.stage === 'building' ? <Text dimColor>Researching your topics, writing triggers, opening a wallet… (about a minute)</Text> : null,
        ...ob.steps.map(s => (
          <Text>
            <Text color={s.status === 'done' ? 'success' : s.status === 'error' ? 'error' : s.status === 'running' ? 'warning' : 'subtle'}>
              {icon(s.status)}
            </Text>{' '}
            {s.label} <Text dimColor>{s.detail ?? ''}</Text>
          </Text>
        )),
        ob.stage === 'done' ? act('go', 'g', 'See my first cards →', () => onboardingNext($), { color: 'success', bold: true, focus: true }) : null,
      )
    }

    const ov = await read($, overlay)

    const walletView = (w: Wallet | undefined, error: string | undefined) => {
      if (error) return <Text color="error">{error}</Text>
      if (!w) return <Text dimColor>Opening your wallet…</Text>
      const paper = w.trading_mode !== 'live'
      if (!w.deposit_wallet) {
        return (
          <Box flexDirection="column">
            <Text>{w.error ?? (w.privy_configured ? 'Creating your wallet…' : 'Wallets are not set up on this server.')}</Text>
            {paper ? <Text color="warning">Paper trading is on: you can swipe and trade without funding.</Text> : null}
          </Box>
        )
      }
      const address = w.deposit_wallet
      return (
        <Box flexDirection="column">
          <Text bold>{address}</Text>
          <Text dimColor>
            Send {w.collateral ?? 'pUSD'} on {w.network ?? 'Polygon'} to this address.
          </Text>
          <Text color={w.pusd_balance ? 'success' : 'subtle'}>Balance: {w.pusd_balance !== null && w.pusd_balance !== undefined ? F.usd(w.pusd_balance) : '—'}</Text>
          {paper ? <Text color="warning">Paper trading is on: trades are simulated until the server switches to live.</Text> : null}
          <Button
            key="copy"
            plain
            hotkey="c"
            onPress={press =>
              void (async () => {
                const res = await $.ui.copy({ text: address, surface: press.surface })
                await say($, res.isCopied ? 'Address copied.' : 'Could not copy here: select the address instead.', res.isCopied ? 'ok' : 'warn')
              })()
            }
          >
            Copy address
          </Button>
        </Box>
      )
    }

    if (ph.step === 'fund') {
      return frame(
        <Text bold>Fund your agent</Text>,
        walletView(ov?.kind === 'wallet' ? ov.wallet : undefined, ov?.kind === 'wallet' ? ov.error : undefined),
        <Box marginTop={1}>{row(act('start', 'g', 'Start swiping →', () => startSwiping($), { color: 'success', bold: true, focus: true }))}</Box>,
      )
    }

    // -- overlays: quote, edit, reasoning, people, wallet, news
    if (ov) {
      if (ov.kind === 'quote') {
        const q = ov.quote
        const expired = ov.status === 'ready' && ov.deadline !== undefined && now > ov.deadline
        const left = ov.deadline !== undefined ? Math.max(0, Math.ceil((ov.deadline - now) / 1000)) : 0
        return frame(
          <Box flexDirection="column" borderStyle="round" borderColor="success" paddingX={1}>
            <Text bold>
              {ov.card.market.title} · {ov.card.market.outcome}
            </Text>
            {ov.status === 'loading' ? <Text dimColor>Getting a live quote from the order book…</Text> : null}
            {ov.error ? <Text color="error">{ov.error}</Text> : null}
            {q && ov.status !== 'loading' ? (
              <Box flexDirection="column">
                <Text>
                  <Text dimColor>Order </Text>
                  {q.order_kind !== 'market' ? 'Limit' : 'Market'} buy · {q.outcome} · est. avg {F.cents(q.est_avg_price, 1)}
                </Text>
                <Text>
                  <Text dimColor>Stake </Text>${q.stake_usd.toFixed(2)} → ~{q.est_shares.toFixed(1)} shares
                </Text>
                <Text>
                  <Text dimColor>Take profit </Text>
                  <Text color="success">{F.cents(q.target_price)}</Text> win ≈ {F.usd(q.potential_profit, true)}
                </Text>
                <Text>
                  <Text dimColor>Stop loss </Text>
                  <Text color="error">{F.cents(q.stop_loss)}</Text> lose ≈ {F.usd(-Math.abs(q.loss_at_stop), true)}
                </Text>
                <Text>
                  <Text dimColor>Time limit </Text>
                  {F.hours(q.time_limit_hours)}
                </Text>
                {q.trading_mode !== 'live' ? (
                  <Text color="warning">Paper trade (no real money)</Text>
                ) : (
                  <Text color="error" bold>
                    LIVE order with your wallet
                  </Text>
                )}
              </Box>
            ) : null}
          </Box>,
          ov.status === 'placing' ? <Text>Placing the order…</Text> : null,
          ov.status !== 'loading' ? keysBar('quote') : null,
          ov.status === 'ready' && !expired ? (
            <Box marginTop={1}>
              {row(
                act('place', 'y', 'Place order', () => confirmQuote($), { color: 'success', bold: true, focus: true }),
                act('cancel', 'b', '‹ Back', () => cancelQuote($)),
                <Text dimColor>price held {left}s</Text>,
              )}
            </Box>
          ) : null,
          expired || ov.status === 'error' ? (
            <Box marginTop={1} flexDirection="column">
              {expired ? <Text color="warning">Quote expired.</Text> : null}
              {row(
                act('again', 'r', 'Get a fresh quote', () => fetchQuote($), { color: 'success', bold: true, focus: true }),
                act('cancel', 'b', '‹ Back', () => cancelQuote($)),
              )}
            </Box>
          ) : null,
        )
      }

      if (ov.kind === 'edit') {
        const field = (key: string, label: string) => (
          <Input
            key={`edit:${key}`}
            label={label}
            value={ov.draft[key] ?? ''}
            onInput={value => void setOverlay($, o => (o?.kind === 'edit' ? { ...o, draft: { ...o.draft, [key]: value } } : o))}
            onSubmit={() => void saveEdit($)}
          />
        )
        return frame(
          <Text bold>Your numbers</Text>,
          <Text dimColor>
            {ov.card.market.title} · now {F.cents(ov.card.prices.current)}
          </Text>,
          ov.mode !== 'remix' ? field('entry', 'Limit price (¢)') : null,
          field('stake', 'Stake ($)'),
          field('target', 'Take profit (¢)'),
          field('stop', 'Stop loss (¢)'),
          field('hours', 'Time limit (hours)'),
          ov.error ? <Text color="error">{ov.error}</Text> : null,
          <Box marginTop={1} flexDirection="row" columnGap={1}>
            <Button key="save" variant="primary" label="Save" onPress={() => void saveEdit($)} />
            <Button key="reset" label="Use the agent's numbers" onPress={() => void resetEdit($)} />
            <Button key="cancel" label="Back" onPress={() => void setOverlay($, () => null)} />
          </Box>,
          <Text dimColor>Type a number in any field, Enter saves · Tab moves between fields.</Text>,
        )
      }

      if (ov.kind === 'reasoning') {
        return frame(
          <Text bold>Why the agent picked this</Text>,
          <Text dimColor>{ov.card.market.title}</Text>,
          ov.error ? <Text color="error">{ov.error}</Text> : null,
          ov.text ? <Markdown key="why" text={ov.text} /> : ov.error ? null : <Text dimColor>Loading the reasoning and checking it against Hedera…</Text>,
          <Box marginTop={1}>{row(act('close', 'b', '‹ Back to the card', () => setOverlay($, () => null), { focus: true }))}</Box>,
        )
      }

      if (ov.kind === 'people') {
        return frame(
          <Text bold>People</Text>,
          <Text dimColor>Follow someone and their agent's picks show up in Remix.</Text>,
          <Input key="search" placeholder="search by name or @handle" value={ov.query} submitLabel="Search" onSubmit={value => void searchPeople($, value)} />,
          ov.error ? <Text color="error">{ov.error}</Text> : null,
          ov.people === undefined && !ov.error ? <Text dimColor>Searching…</Text> : null,
          ov.people && ov.people.length === 0 ? <Text dimColor>Nobody matches that yet.</Text> : null,
          ...(ov.people ?? []).slice(0, 12).map(p => (
            <Box key={`person:${p.user_id}`} flexDirection="row" columnGap={1}>
              <Button key={`follow:${p.user_id}`} label={p.following ? 'Unfollow' : 'Follow'} onPress={() => void toggleFollow($, p)} />
              <Text>
                {p.display_name ?? '—'} <Text dimColor>@{p.handle ?? ''} · {p.stats.followers} followers · {p.stats.picks} picks</Text>
              </Text>
            </Box>
          )),
          <Box marginTop={1}>
            <Button key="close" label="Back" onPress={() => void setOverlay($, () => null)} />
          </Box>,
        )
      }

      if (ov.kind === 'wallet') {
        return frame(
          <Text bold>Wallet</Text>,
          walletView(ov.wallet, ov.error),
          <Box marginTop={1}>{row(act('back-overlay', 'b', '‹ Back', () => setOverlay($, () => null)))}</Box>,
        )
      }

      return frame(
        <Text bold>Feed your agent a headline</Text>,
        <Text dimColor>Type a headline, or leave it blank for the freshest story on your topics.</Text>,
        ov.error ? <Text color="error">{ov.error}</Text> : null,
        <Input key="headline" placeholder="e.g. Fed signals a cut in December" submitLabel="Send" autoFocus onSubmit={value => void feedNews($, value)} />,
        <Box marginTop={1}>
          <Button key="cancel" label="Back" onPress={() => void setOverlay($, () => null)} />
        </Box>,
      )
    }

    // -- the main screen: tabs, then the active tab
    const t = await read($, tab)
    const st = await read($, stacks)
    const tabs: [Tab, string, string][] = [
      ['for_you', `For You${st.for_you.cards.length ? ` ${st.for_you.cards.length}` : ''}`, '1'],
      ['remix', `Remix${st.remix.cards.length ? ` ${st.remix.cards.length}` : ''}`, '2'],
      ['positions', 'Positions', '3'],
      ['agent', 'Agent', '4'],
    ]
    // Tabs: the one you're on is bold and underlined in the accent color, the rest dim.
    const header = (
      <Box flexDirection="row" flexWrap="wrap" columnGap={3} marginBottom={1}>
        {tabs.map(([id, label, hot]) => (
          <Box key={`hover:tab:${id}`}>
            <Button key={`tab:${id}`} plain hotkey={hot} hover={{ underline: true }} onPress={() => void switchTab($, id)}>
              <Text {...(t === id ? { bold: true, underline: true, color: 'claude' } : { dimColor: true })}>{label}</Text>
            </Button>
          </Box>
        ))}
      </Box>
    )
    // Everything that isn't about the card in front of you.
    const tools = (
      <Box marginTop={1}>
        {row(
          act('news', 'n', 'Feed a headline', () => setOverlay($, () => ({ kind: 'news' }))),
          act('people', 'f', 'Find people', () => searchPeople($, '')),
          act('wallet', 'w', 'Wallet', async () => {
            await setOverlay($, () => ({ kind: 'wallet' }))
            await loadWallet($)
          }),
          exitButton,
        )}
      </Box>
    )

    if (isMode(t)) {
      const mode = t
      const stack = st[mode]
      const top = stack.cards[0]
      const lp = await read($, lastPass)
      if (!stack.loaded) return frame(header, <Text dimColor>Dealing cards…</Text>, tools)
      if (!top) {
        const empty =
          mode === 'remix' ? (
            <Box flexDirection="column" rowGap={1}>
              <Text bold>Remix is empty.</Text>
              <Text>
                Remix deals you picks from the agents of people you follow{stack.following ? ` (you follow ${stack.following})` : ''}.
              </Text>
              <Text dimColor>Press f to find people to follow.</Text>
            </Box>
          ) : (
            <Box flexDirection="column" rowGap={1}>
              <Text bold>You're all caught up.</Text>
              {stack.pending.length ? <Text dimColor>Your agent is reading: {stack.pending.slice(0, 2).join('; ')}</Text> : null}
              <Text>New cards land here as the news breaks. This panel checks every few seconds.</Text>
              <Text dimColor>Meanwhile: 2 shows friends' picks · n feeds your agent a headline · f finds people to follow.</Text>
            </Box>
          )
        return frame(
          header,
          stack.error ? <Text color="error">{stack.error}</Text> : null,
          empty,
          lp ? <Box marginTop={1}>{row(act('undo', 'u', '↶ Undo pass', () => undo($)))}</Box> : null,
          tools,
        )
      }

      const custom = (await read($, customs))[top.id] ?? {}
      const history = (await read($, histories))[top.id] ?? []
      const eid = top.event?.id
      const group = stack.cards.filter(c => c.event?.id === eid)
      const total = Number(top.group?.size ?? group.length)
      const position: [number, number] | null = group.length < 2 && !top.group ? null : [Math.max(0, total - group.length), total]
      const title = F.cardTitle(top, mode, now, position)
      const lines = F.cardLines(top, { mode, custom, defaultStake: prof.defaultStake, history, now })

      let cardView
      if (e.surface === 'terminal' || e.surface === 'desktop') {
        const { Client } = $.ui.resolve(e)
        cardView = <Client key="card" module="./card.tsx" props={{ id: top.id, title, lines }} />
      } else {
        cardView = (
          <Box flexDirection="column" borderStyle="round" borderColor="subtle" paddingX={1}>
            <Text dimColor>{title}</Text>
            {lines.map(segs)}
          </Box>
        )
      }

      const ev = top.event ?? {}
      const who = top.suggested_by
      return frame(
        header,
        stack.error ? <Text color="error">{stack.error}</Text> : null,
        cardView,
        keysBar('card'),
        ev.headline ? (
          <Box flexDirection="row" columnGap={1}>
            <Text dimColor>News:</Text>
            {ev.url ? <Link href={ev.url} label={ev.headline} /> : <Text>{ev.headline}</Text>}
          </Box>
        ) : null,
        // The two moves first and loudest, then everything else you can do with this card.
        <Box marginTop={1} flexDirection="column">
          {row(
            act('pass', 'p', '← Pass', () => pass($, mode), { color: 'error', bold: true }),
            act('trade', 't', 'Trade →', () => trade($, mode), { color: 'success', bold: true }),
          )}
          {row(
            act('edit', 'e', 'Edit numbers', () => openEdit($, mode)),
            act('why', 'r', 'Why this?', () => openReasoning($, mode)),
            act('save', 's', top.saved ? 'Saved ★' : 'Save', () => toggleSave($, mode)),
            lp ? act('undo', 'u', '↶ Undo pass', () => undo($)) : null,
            mode === 'remix' && who?.user_id ? act('follow-author', 'o', `Follow @${who.handle ?? ''}`, () => follow($, who.user_id ?? '', true, who.handle)) : null,
          )}
        </Box>,
        <Box marginTop={1} flexDirection="row" flexWrap="wrap" columnGap={3}>
          <Text dimColor>{stack.cards.length} in stack</Text>
          {top.market.url ? <Link href={top.market.url} label="Open on Polymarket ↗" /> : null}
        </Box>,
        tools,
      )
    }

    if (t === 'positions') {
      const data = await read($, positions)
      const armedId = await read($, armed)
      if (!data) return frame(header, <Text dimColor>Loading your positions…</Text>, tools)
      const s = data.summary
      const rows = data.rows.slice(0, 15)
      return frame(
        header,
        <Text>
          <Text bold>{s.open ?? 0} open</Text> · unrealized {F.usd(s.unrealized_pnl ?? 0, true)} · realized {F.usd(s.realized_pnl ?? 0, true)}
          {s.win_rate !== null && s.win_rate !== undefined ? ` · win rate ${Math.round(s.win_rate * 100)}%` : ''}
          <Text dimColor> · {s.trading_mode ?? ''}</Text>
        </Text>,
        data.error ? <Text color="error">{data.error}</Text> : null,
        rows.length === 0 ? <Text dimColor>No positions yet. Trade a card to open one.</Text> : null,
        ...rows.map((p: Position) => {
          const live = ['open', 'closing'].includes(p.status)
          const pnl = live ? p.unrealized_pnl : p.realized_pnl
          const closable = ['open', 'pending', 'closing'].includes(p.status)
          return (
            <Box key={`pos:${p.id}`} flexDirection="column" marginTop={1}>
              <Text>
                <Text bold>{p.outcome ?? ''}</Text> {(p.title ?? p.condition_id ?? '').slice(0, 80)}
              </Text>
              <Box flexDirection="row" flexWrap="wrap" columnGap={1}>
                <Text dimColor>
                  {p.status} · {F.cents(p.entry_price ?? p.avg_price)} → {F.cents(p.last_price ?? p.exit_price)} · TP {F.cents(p.target_price)} / SL{' '}
                  {F.cents(p.stop_loss)} · {F.usd(p.stake_usd)} · {F.ago(p.created_at, now)}
                </Text>
                <Text color={(pnl ?? 0) >= 0 ? 'success' : 'error'}>{pnl !== null && pnl !== undefined ? F.usd(pnl, true) : '—'}</Text>
                {closable ? (
                  <Button key={`close:${p.id}`} label={armedId === p.id ? 'Confirm close' : 'Close'} onPress={() => void closePosition($, p)} />
                ) : null}
              </Box>
            </Box>
          )
        }),
        tools,
      )
    }

    const a = await read($, agentView)
    if (!a) return frame(header, <Text dimColor>Loading your agent…</Text>, tools)
    const active = a.status === 'active'
    return frame(
      header,
      a.error ? <Text color="error">{a.error}</Text> : null,
      <Text>
        <Text bold>{a.name ?? 'Your agent'}</Text> <Text color={active ? 'success' : 'warning'}>{active ? '● active' : '❚❚ paused'}</Text>
      </Text>,
      <Text dimColor>
        stake ${a.stake_usd ?? '—'} · max ${a.max_stake_usd ?? '—'} · memory {a.memory.nodes} nodes / {a.memory.edges} links
      </Text>,
      a.thesis ? (
        <Text>
          <Text bold color="suggestion">
            Thesis{' '}
          </Text>
          <Text italic>{a.thesis}</Text>
        </Text>
      ) : null,
      a.preferences ? (
        <Box flexDirection="column" marginTop={1}>
          <Text bold color="suggestion">
            What it learned from your trades
          </Text>
          <Text>{a.preferences}</Text>
        </Box>
      ) : null,
      <Box marginTop={1}>
        <Text bold color="suggestion">
          News triggers
        </Text>
      </Box>,
      ...a.triggers.map(tr => (
        <Text dimColor={!tr.enabled}>
          {tr.enabled ? '● ' : '○ '}
          {tr.name ?? ''} <Text dimColor>{tr.topic ?? ''}</Text>
        </Text>
      )),
      <Box marginTop={1}>
        <Text bold color="suggestion">
          Recent news it read
        </Text>
      </Box>,
      ...a.events.map(ev => (
        <Text>
          <Text dimColor>{ev.status === 'matched' ? '✓' : ev.status === 'no_match' ? '·' : ev.status === 'error' ? '✗' : '…'} </Text>
          {(ev.headline ?? '').slice(0, 90)}
          <Text dimColor> {ev.cards ? `${ev.cards} cards` : (ev.no_match_reason ?? ev.status ?? '')}</Text>
        </Text>
      )),
      <Box marginTop={1}>{row(act('pause', 'a', active ? '❚❚ Pause agent' : '▶ Resume agent', () => togglePause($), { color: active ? 'warning' : 'success' }))}</Box>,
      tools,
    )
  })
}
