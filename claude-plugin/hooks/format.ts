// Number, time and card formatting, ported from cli/conduence/fmt.py and card.py.
import type { Card, Custom, Mode } from '../types'

/** One run of text and its style: "b" bold, "d" dim, "i" italic, plus a color (a theme key). */
export type Seg = [string, string]
export type Line = Seg[]

const BLOCKS = '▁▂▃▄▅▆▇█'

export function cents(price: number | null | undefined, digits = 0): string {
  if (price === null || price === undefined) return '—'
  const value = price * 100
  return `${value.toFixed(value < 10 && digits === 0 ? 1 : digits)}¢`
}

export function usd(value: number | null | undefined, signed = false): string {
  if (value === null || value === undefined) return '—'
  const sign = signed ? (value >= 0 ? '+' : '−') : value < 0 ? '−' : ''
  const [whole = '0', frac = '00'] = Math.abs(value).toFixed(2).split('.')
  return `${sign}$${whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',')}.${frac}`
}

export function compact(value: number | null | undefined): string {
  const v = value ?? 0
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`
  if (v >= 1e3) return `${(v / 1e3).toFixed(1)}k`
  return v.toFixed(0)
}

export function pct(price: number, entry: number): string {
  if (!entry) return ''
  const p = (price / entry - 1) * 100
  return `${p >= 0 ? '+' : '−'}${Math.abs(p).toFixed(0)}%`
}

function parse(iso: string | null | undefined): number | null {
  if (!iso) return null
  const t = Date.parse(iso)
  return Number.isNaN(t) ? null : t
}

export function ago(iso: string | null | undefined, now: number): string {
  const when = parse(iso)
  if (when === null) return ''
  const s = Math.max(0, (now - when) / 1000)
  if (s < 60) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)}m ago`
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`
  return `${Math.floor(s / 86400)}d ago`
}

export function hours(h: number | null | undefined): string {
  if (!h) return '—'
  if (h < 48) return `${Math.floor(h)}h`
  const days = h / 24
  return days === Math.floor(days) ? `${days.toFixed(0)}d` : `${days.toFixed(1)}d`
}

/** A time limit in words: "36 hours", "30 days". */
export function duration(h: number | null | undefined): string {
  if (!h) return '—'
  if (h < 48) {
    const n = Math.round(h)
    return `${n} hour${n === 1 ? '' : 's'}`
  }
  const days = h / 24
  return `${days === Math.floor(days) ? days.toFixed(0) : days.toFixed(1)} days`
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

export function ends(iso: string | null | undefined, now: number): string {
  const when = parse(iso)
  if (when === null) return ''
  const h = (when - now) / 3_600_000
  if (h <= 0) return 'awaiting result'
  if (h < 48) return `ends in ${h.toFixed(0)}h`
  if (h < 24 * 60) return `ends in ${(h / 24).toFixed(0)} days`
  const d = new Date(when)
  return `ends ${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`
}

export function sparkline(values: number[], width = 32): string {
  if (values.length < 2) return ''
  const step = Math.max(1, Math.floor(values.length / width))
  const pts = values.filter((_, i) => i % step === 0).slice(-width)
  const lo = Math.min(...pts)
  const hi = Math.max(...pts)
  const span = hi - lo || 1
  return pts.map(v => BLOCKS[Math.min(BLOCKS.length - 1, Math.floor(((v - lo) / span) * (BLOCKS.length - 1)))]).join('')
}

/** Accept 42, 42c, 42¢ or 0.42 and return a 0-1 price. */
export function parsePrice(text: string): number | null {
  const raw = text.trim().toLowerCase().replace(/[¢c]+$/, '').trim()
  if (!raw) return null
  const value = Number(raw)
  if (!Number.isFinite(value)) throw new Error('not a number')
  return value > 1 ? value / 100 : value
}

export function parseNumber(text: string): number | null {
  const raw = text.trim().replace(/^\$/, '').replace(/[hH]$/, '').trim()
  if (!raw) return null
  const value = Number(raw)
  if (!Number.isFinite(value)) throw new Error('not a number')
  return value
}

export type Numbers = { current: number; entry: number; stake: number; target: number; stop: number; hours: number }

/** What a right swipe trades with: the person's edits over the agent's numbers. */
export function numbers(card: Card, custom: Custom, mode: Mode, defaultStake: number): Numbers {
  const p = card.prices
  const current = p.current ?? p.agent_entry ?? 0.5
  return {
    current,
    entry: mode === 'remix' ? current : (custom.entry_price ?? current),
    stake: custom.stake_usd ?? (mode === 'remix' ? defaultStake : (card.stake_usd ?? defaultStake)),
    target: custom.target_price ?? p.target ?? Math.min(0.99, current + 0.1),
    stop: custom.stop_loss ?? p.stop_loss ?? Math.max(0.01, current - 0.1),
    hours: custom.time_limit_hours ?? card.time_limit_hours ?? 72,
  }
}

export function cardTitle(card: Card, mode: Mode, now: number, position: [number, number] | null): string {
  const who = card.suggested_by
  const ev = card.event ?? {}
  let top =
    mode === 'for_you' || !who
      ? `${ev.source || 'News'} · ${ago(ev.received_at, now)}`
      : `${who.display_name || `@${who.handle ?? ''}`}'s agent`
  if (position) {
    const [done, total] = position
    top += `  ${'●'.repeat(done + 1)}${'○'.repeat(Math.max(0, total - done - 1))} ${done + 1} of ${total}`
  }
  return top
}

/** The story behind the card, drawn at its top: the headline (linked) and the trigger that fired. */
export type News = { headline: string; url: string | null; via: string | null }

export function cardNews(card: Card): News | null {
  const ev = card.event ?? {}
  if (!ev.headline) return null
  return { headline: ev.headline, url: ev.url ?? null, via: ev.trigger ? `NewsLiquid trigger: ${ev.trigger}` : null }
}

/** Evidence tags the agent cites by ("[ev-18]") mean nothing on a card. */
export const plainQuote = (text: string): string => text.replace(/\s*\[[a-z]{1,6}-?\d+\]/gi, '').trim()

const LABEL_WIDTH = 13
const label = (text: string): Seg => [text.padEnd(LABEL_WIDTH), 'd']
const heading = (text: string): Line => [[text.toUpperCase(), 'b d']]

function smartMoney(card: Card, outcome: string): Line[] {
  const sm = card.smart_money
  if (!sm || !(sm.lean || sm.summary)) return [[['No smart-money signal on this market yet.', 'd']]]
  const lean = sm.lean ?? null
  const strength = sm.lean_strength ?? 0
  const withPick = lean !== null && lean.toLowerCase() === outcome.toLowerCase()
  const color = withPick ? 'success' : 'error'
  const filled = Math.round(strength * 12)
  const out: Line[] = [
    lean
      ? [
          [`${(strength * 100).toFixed(0)}% on ${lean}  `, 'b'],
          ['█'.repeat(filled), color],
          ['░'.repeat(12 - filled), 'd'],
          [withPick ? '  with this pick' : '  against this pick', `b ${color}`],
        ]
      : [['No clear lean', 'b']],
  ]
  if (sm.summary) out.push([[sm.summary, 'd']])
  const net = sm.flow_24h?.net_usd?.[outcome]
  if (net) out.push([[`24h net flow ${net >= 0 ? '+' : '−'}$${compact(Math.abs(net))} on ${outcome}`, 'd']])
  return out
}

/** The card body as styled lines, drawn by the card's surface module or straight into the pane. */
export function cardLines(
  card: Card,
  opts: { mode: Mode; custom: Custom; defaultStake: number; history: number[]; now: number },
): Line[] {
  const { mode, custom, now } = opts
  const m = card.market
  const p = card.prices
  const n = numbers(card, custom, mode, opts.defaultStake)
  const outcome = m.outcome
  const yes = outcome.toLowerCase() !== 'no'
  const lines: Line[] = []

  // The market, then the trade in one line: side, price, stake.
  lines.push([[m.title, 'b'], [card.saved ? '  ★ saved' : '', 'warning']])
  const limit = mode === 'for_you' && n.entry < n.current - 1e-9
  lines.push([
    [` BUY ${outcome.toUpperCase()} `, `b inverse ${yes ? 'success' : 'error'}`],
    [limit ? `  limit ${cents(n.entry)}` : `  at ${cents(n.current)}`, 'b'],
    ['  ·  ', 'd'],
    [`${usd(n.stake)} stake`, 'b'],
  ])
  const facts = [ends(m.end_date, now)]
  if (card.confidence !== null && card.confidence !== undefined) facts.push(`${(card.confidence * 100).toFixed(0)}% confident`)
  const shown = facts.filter(Boolean)
  if (shown.length) lines.push([[shown.join('  ·  '), 'd']])
  lines.push([])

  lines.push(heading('Smart money'), ...smartMoney(card, outcome), [])

  const who = card.suggested_by
  lines.push(heading(mode === 'remix' && who?.handle ? `@${who.handle}'s pick` : "Agent's call"))
  if (card.quote) lines.push([[`“${plainQuote(card.quote)}”`, 'i']], [])
  lines.push([
    label(mode === 'remix' ? 'Picked at' : 'Agent entry'),
    [cents(p.agent_entry), 'b'],
    ['     Now ', 'd'],
    [cents(p.current), 'b suggestion'],
    ['     Target ', 'd'],
    [cents(p.target), 'b success'],
  ])
  if (opts.history.length > 1) {
    const first = opts.history[0] ?? 0
    const last = opts.history[opts.history.length - 1] ?? 0
    lines.push([
      label('Last 24h'),
      [sparkline(opts.history, 24), last >= first ? 'success' : 'error'],
      [`  ${cents(first)} → ${cents(last)}`, 'd'],
    ])
  }
  lines.push([])

  const customExit = custom.target_price !== undefined || custom.stop_loss !== undefined || custom.time_limit_hours !== undefined
  lines.push(heading(`Exit plan${customExit ? ' (yours)' : ''}`))
  lines.push([label('Take profit'), [cents(n.target), 'b success'], [`  ${pct(n.target, n.entry)}`, 'd']])
  lines.push([label('Stop loss'), [cents(n.stop), 'b error'], [`  ${pct(n.stop, n.entry)}`, 'd']])
  lines.push([label('Time limit'), [duration(n.hours), 'b']])

  const bits: string[] = []
  if (custom.entry_price !== undefined) bits.push(`limit ${cents(custom.entry_price)}`)
  if (custom.stake_usd !== undefined) bits.push(`stake $${custom.stake_usd}`)
  if (custom.target_price !== undefined) bits.push(`TP ${cents(custom.target_price)}`)
  if (custom.stop_loss !== undefined) bits.push(`SL ${cents(custom.stop_loss)}`)
  if (custom.time_limit_hours !== undefined) bits.push(`time ${hours(custom.time_limit_hours)}`)
  if (bits.length) lines.push([], [[`✎ Your numbers: ${bits.join(' · ')}`, 'suggestion']])

  const h = card.hedera ?? {}
  if (h.status === 'published' && h.topic_id) {
    const seq = h.sequence_numbers?.[0]
    lines.push([], [['⛓ Reasoning anchored on Hedera', 'success'], [` · topic ${h.topic_id} · msg #${seq ?? '?'}`, 'd']])
  } else if (h.status === 'pending') {
    lines.push([], [['⛓ Anchoring reasoning on Hedera…', 'warning']])
  }
  return lines
}
