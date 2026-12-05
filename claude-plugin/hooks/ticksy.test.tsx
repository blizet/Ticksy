// Runs the panel against a fake Ticksy API: `claude plugin test claude-plugin`.
import { expect, mock, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'
import type { On } from 'claude-code'
import { TICKSY_API as API } from './endpoint'
import { arrowOf, gridOf, moveFocus } from './nav'
import { cardNews, plainQuote } from './format'

const PANE = {
  plugin: 'ticksy',
  component: 'Pane',
  requestId: 'ticksy',
  props: {
    title: 'Ticksy',
    isFocused: false,
    bodyColumns: 60,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 },
    view: {},
  },
} as const

const CARD = {
  id: 'c1',
  market: { title: 'Will Iran and Israel agree to a ceasefire by Dec 31?', outcome: 'Yes', end_date: null, url: 'https://polymarket.com/event/x' },
  prices: { agent_entry: 0.4, current: 0.41, target: 0.52, stop_loss: 0.33 },
  event: {
    id: 'e1',
    headline: 'Talks moved to Cairo',
    url: 'https://example.com/news',
    source: 'Reuters',
    trigger: 'Geopolitics – Conflict & Diplomacy Watch',
    received_at: null,
  },
  confidence: 0.78,
  quote: 'Both sides confirm.',
  saved: false,
  stake_usd: 10,
  time_limit_hours: 72,
  smart_money: { lean: 'Yes', lean_strength: 0.64, summary: 'Large wallets are buying' },
}
const CARD2 = { ...CARD, id: 'c2', market: { ...CARD.market, title: 'Will oil close above $90 this week?' } }

const QUOTE = {
  id: 'q1',
  order_kind: 'market',
  outcome: 'Yes',
  est_avg_price: 0.41,
  est_shares: 24.4,
  stake_usd: 10,
  target_price: 0.52,
  stop_loss: 0.33,
  potential_profit: 2.68,
  loss_at_stop: 1.95,
  time_limit_hours: 72,
  ttl_s: 20,
  trading_mode: 'paper',
}

type Call = { method: string; path: string; query: string; body?: unknown }
type Route = (body: unknown, query: URLSearchParams) => unknown

/** Answers $.http.fetch from a table of `METHOD /path` routes and records each call. */
function fakeApi(on: On, routes: Record<string, Route>): Call[] {
  const calls: Call[] = []
  on('http.fetch', (_$, e) => {
    const url = new URL(e.url)
    const method = e.init?.method ?? 'GET'
    const body = typeof e.init?.body === 'string' ? JSON.parse(e.init.body) : undefined
    calls.push({ method, path: url.pathname, query: url.search, body })
    const route = routes[`${method} ${url.pathname}`]
    if (!route) return { value: { status: 404, ok: false, headers: {}, text: JSON.stringify({ detail: `no route ${method} ${url.pathname}` }) } }
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify(route(body, url.searchParams) ?? {}) } }
  })
  return calls
}

const READY: Record<string, Route> = {
  'GET /api/config': () => ({ missing_keys: [] }),
  'GET /api/me': () => ({ profile: { handle: 'sam', onboarding_status: 'done' }, agent: { stake_usd: 10 }, features: { trading_mode: 'paper' } }),
  'GET /api/feed': (_b, q) => ({ cards: q.get('mode') === 'remix' ? [] : [CARD, CARD2], pending_events: [], following: 0 }),
  'GET /api/cards/c1/history': () => ({ prices: [0.36, 0.38, 0.41] }),
  'GET /api/cards/c2/history': () => ({ prices: [] }),
  'POST /api/cards/c1/swipe': () => ({}),
  'POST /api/cards/c1/quote': () => QUOTE,
  'POST /api/quotes/q1/confirm': () => ({ position: { status: 'open' } }),
  'GET /api/positions': () => ({ positions: [], summary: { open: 1, unrealized_pnl: 0, trading_mode: 'paper' } }),
  'GET /api/notifications': () => ({ notifications: [] }),
}

/** The engine beneath the plugin, as a session in a wide fullscreen terminal would answer it. */
function engine(on: On, signedIn: boolean) {
  mock.store(on, signedIn ? { [`account:${API}`]: { token: 't1' }, [`funded:${API}`]: true } : {})
  mock.env(on, {})
  const clock = mock.clock(on, { now: 1_000_000 })
  const opened: string[] = []
  const backgrounds: (string | undefined)[] = []
  const open = new Set<string>()
  on('command.register', () => ({ value: { command: 'ticksy' } }))
  on('ui.open', (_$, e) => {
    opened.push(e.id)
    backgrounds.push(e.backgroundColor)
    open.add(e.id)
    return { value: { isPlaced: true } }
  })
  on('ui.close', (_$, e) => {
    open.delete(e.id)
    return { value: undefined }
  })
  on('ui.panes', () => ({ value: [...open].map(id => ({ id, title: 'Ticksy', isShown: true, isFocused: false, isPlaced: true })) }))
  on('session.start', (_$, e) => ({ cwd: e.cwd }))
  on('ui.status', () => ({ value: undefined }))
  on('ui.toast', () => ({ value: undefined }))
  /** Starts the session and lets the panel's first load finish. */
  const start = async ($: Engine) => {
    await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
    await clock.advance(1)
  }
  return { clock, opened, backgrounds, start }
}

test('without a reachable API the panel says so and offers a retry', async ($, on) => {
  const { start } = engine(on, false)
  on('http.fetch', () => ({ value: { status: 502, ok: false, headers: {}, text: '' } }))
  await start($)

  for (const surface of ['terminal', 'desktop', 'vscode'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /Request failed \(502\)/ }))?.text).toContain('502')
    expect(await ui.find({ key: 'retry' })).toBeDefined()
    await ui.unmount()
  }
})

test('a first request that never answers does not leave the panel on Connecting', async ($, on) => {
  const { clock, start } = engine(on, false)
  let configCalls = 0
  on('http.fetch', (_$, e) => {
    if (new URL(e.url).pathname !== '/api/config') return { value: { status: 404, ok: false, headers: {}, text: '' } }
    configCalls += 1
    if (configCalls === 1) return new Promise(() => {}) // the first one hangs for good
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ missing_keys: [] }) } }
  })
  await start($)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Connecting to Ticksy/ }))).toBeDefined()
  await clock.advance(25_000)
  expect(configCalls).toBe(2)
  expect(await ui.find({ key: 'name' })).toBeDefined()
  await ui.unmount()
})

test('a new person is asked for a name, and the account is created', async ($, on) => {
  const { start } = engine(on, false)
  const calls = fakeApi(on, {
    ...READY,
    'POST /api/cli/register': () => ({ token: 't9', user_id: 'u9', handle: 'robin' }),
  })
  await start($)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ key: 'name' })).toBeDefined()
  await ui.input({ key: 'name', text: 'Robin' })
  expect(calls).toContainEqual(expect.objectContaining({ method: 'POST', path: '/api/cli/register', body: { display_name: 'Robin' } }))
  // Funding comes next for a new account.
  expect(await ui.find({ key: 'start' })).toBeDefined()
  await ui.unmount()
})

test('the top card shows on every surface, and Pass sends a left swipe', async ($, on) => {
  const { start } = engine(on, true)
  const calls = fakeApi(on, READY)
  await start($)

  // The terminal and the desktop app draw the card in a Client that hears clicks.
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await ui.find({ type: 'Client', key: 'card' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /ceasefire/, in: 'card' })).toBeDefined()
    await ui.unmount()
  }
  // VS Code's panel and mobile have no Client: the card is drawn as text, with buttons.
  for (const surface of ['vscode', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await ui.find({ type: 'Text', text: /ceasefire/ })).toBeDefined()
    expect(await ui.find({ key: 'trade' })).toBeDefined()
    await ui.unmount()
  }

  const ui = await $.ui.mount({ ...PANE, surface: 'vscode' })
  await ui.press({ key: 'pass' })
  expect(calls).toContainEqual(expect.objectContaining({ method: 'POST', path: '/api/cards/c1/swipe', body: { direction: 'left', mode: 'for_you' } }))
  expect(await ui.find({ type: 'Text', text: /oil close above/ })).toBeDefined()
  expect(await ui.find({ key: 'undo' })).toBeDefined()
  await ui.unmount()
})

test('a right-click on the card gets a quote, and Place order confirms it', async ($, on) => {
  const { start } = engine(on, true)
  const calls = fakeApi(on, READY)
  await start($)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  await ui.pointer({ type: 'down', x: 3, y: 2, button: 'right', in: 'card' })
  expect(calls).toContainEqual(expect.objectContaining({ method: 'POST', path: '/api/cards/c1/quote' }))
  expect(await ui.find({ type: 'Text', text: /Paper trade/ })).toBeDefined()

  await ui.press({ key: 'place' })
  expect(calls).toContainEqual(expect.objectContaining({ method: 'POST', path: '/api/quotes/q1/confirm' }))
  expect(await ui.find({ type: 'Text', text: /Open: Yes on Will Iran/ })).toBeDefined()
  // The traded card left the stack.
  expect(await ui.find({ type: 'Text', text: /oil close above/, in: 'card' })).toBeDefined()
  await ui.unmount()
})

test('the panel opens when Claude starts, and says when Claude is done', async ($, on) => {
  const { opened, start } = engine(on, true)
  fakeApi(on, READY)
  on('turn.start', (_$, e) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: 'All done.' }))
  await start($)

  await $.turn.start({ text: 'fix the failing test', turnId: 't1' })
  expect(opened).toContain('ticksy')
  let ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Claude is working/ })).toBeDefined()
  await ui.unmount()

  await $.turn.complete({ answer: 'All done.', durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })
  ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Claude finished/ })).toBeDefined()
  await ui.press({ key: 'keep' })
  expect(await ui.find({ type: 'Text', text: /Claude finished/ })).toBeUndefined()
  await ui.unmount()
})

test('the panel says when Claude is waiting for approval, and clears it once a tool runs', async ($, on) => {
  const { start } = engine(on, true)
  fakeApi(on, READY)
  on('tool.call', () => ({ result: {} }))
  on('classic.PermissionRequest', () => ({}))
  await start($)

  await $.classic.PermissionRequest({ tool_name: 'Bash', tool_input: { command: 'npm publish' } })
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /needs your approval/ })).toBeDefined()

  await $.tool.call({ tool: 'Bash', command: 'npm publish' })
  expect(await ui.find({ type: 'Text', text: /needs your approval/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /Claude is working/ })).toBeDefined()
  await ui.unmount()
})

test('the panel opens on the terminal\'s own background, and every action shows its key', async ($, on) => {
  const { backgrounds, start } = engine(on, true)
  fakeApi(on, READY)
  on('turn.start', (_$, e) => ({ turnId: e.turnId }))
  await start($)

  await $.turn.start({ text: 'refactor the parser', turnId: 't2' })
  expect(backgrounds).toEqual(['transparent'])

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const drawn = JSON.stringify(await ui.drawn())
  for (const [key, hotkey] of [['tab:for_you', '1'], ['tab:agent', '4'], ['pass', 'p'], ['trade', 't'], ['edit', 'e'], ['why', 'r'], ['exit', 'q']]) {
    expect(drawn).toContain(`"key":"${key}"`)
    expect(drawn).toContain(`"hotkey":"${hotkey}"`)
  }
  // Only NewsLiquid wakes the agent: there is no way to feed it a headline.
  expect(drawn).not.toContain('"key":"news"')
  expect(drawn).not.toContain('Feed a headline')
  // The bottom line says how to drive it.
  expect(await ui.find({ type: 'Text', text: /Esc back to Claude/ })).toBeDefined()
  await ui.unmount()
})

test('after a click on the arrow-key bar, ← passes, → quotes and Enter places the order', async ($, on) => {
  const { start } = engine(on, true)
  const calls = fakeApi(on, {
    ...READY,
    'POST /api/cards/c2/swipe': () => ({}),
    'POST /api/cards/c2/quote': () => ({ ...QUOTE, id: 'q2' }),
    'POST /api/quotes/q2/confirm': () => ({ position: { status: 'open' } }),
  })
  await start($)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Client', key: 'keys' })).toBeDefined()
  // A click on the bar only takes the keys: no swipe.
  await ui.pointer({ type: 'down', x: 2, y: 0, button: 'left', in: 'keys' })
  expect(calls.filter(c => c.path.endsWith('/swipe'))).toHaveLength(0)

  await ui.key({ key: 'left', in: 'keys' })
  expect(calls).toContainEqual(expect.objectContaining({ method: 'POST', path: '/api/cards/c1/swipe', body: { direction: 'left', mode: 'for_you' } }))
  expect(await ui.find({ type: 'Text', text: /oil close above/, in: 'card' })).toBeDefined()

  await ui.key({ key: 'right', in: 'keys' })
  expect(calls).toContainEqual(expect.objectContaining({ method: 'POST', path: '/api/cards/c2/quote' }))
  // The bar stays on the quote screen, so Enter confirms without the mouse.
  await ui.key({ key: 'return', in: 'keys' })
  expect(calls).toContainEqual(expect.objectContaining({ method: 'POST', path: '/api/quotes/q2/confirm' }))
  await ui.unmount()
})

/**
 * The arrow keys as the README's keybinding sends them: ← / → as Home / End (by ∓contentRows),
 * ↑ / ↓ as PgUp / PgDn (by ∓bodyRows), in a docked panel 40 rows tall with a drawing of 20.
 * The test kit has no focus to move, so a test reads where the focus would go off the
 * drawing (gridOf, moveFocus) and what the panel does with it (the tab, a scroll let through).
 */
function arrows($: Engine, on: On) {
  const scrolled: number[] = []
  on('ui.scroll', (_$, e) => {
    scrolled.push(e.by)
    return {}
  })
  const scroll = (by: number, extra: object = {}) =>
    $.ui.scroll({ component: 'Pane', requestId: 'ticksy', offset: 0, by, bodyRows: 40, contentRows: 20, origin: { kind: 'person' }, ...extra })
  const press = (arrow: 'left' | 'right' | 'up' | 'down') => scroll({ left: -20, right: 20, up: -40, down: 40 }[arrow])
  return { scrolled, scroll, press }
}

const FOCUSED = { ...PANE, props: { ...PANE.props, isFocused: true } }

test('the arrow keys are told apart by the size of their step', () => {
  const size = { bodyRows: 40, contentRows: 20 }
  expect(arrowOf({ ...size, by: 20 })).toEqual({ arrow: 'right', times: 1 })
  expect(arrowOf({ ...size, by: -20 })).toEqual({ arrow: 'left', times: 1 })
  expect(arrowOf({ ...size, by: 40 })).toEqual({ arrow: 'down', times: 1 })
  expect(arrowOf({ ...size, by: -40 })).toEqual({ arrow: 'up', times: 1 })
  // Presses that came while the last was handled arrive summed.
  expect(arrowOf({ ...size, by: 60 })).toEqual({ arrow: 'right', times: 3 })
  // One row (↑ / ↓ without the keybinding) is not an arrow of ours.
  expect(arrowOf({ ...size, by: -1 })).toBeUndefined()
  // An inline panel whose rows all fit: the sizes match, and ← / → win.
  expect(arrowOf({ bodyRows: 12, contentRows: 12, by: -12 })).toEqual({ arrow: 'left', times: 1 })
})

test('← / → switch tabs along the tab row and come round at the ends', async ($, on) => {
  const { start } = engine(on, true)
  fakeApi(on, { ...READY, 'GET /api/agent': () => ({ agent: { name: 'Scout', status: 'active' }, triggers: [], events: [] }) })
  const { scrolled, press } = arrows($, on)
  await start($)

  const ui = await $.ui.mount({ ...FOCUSED, surface: 'terminal' })
  const on_ = async () => {
    for (const [label, name] of [[/^For You/, 'For You'], [/^Remix/, 'Remix'], [/^Positions/, 'Positions'], [/^Agent/, 'Agent']] as const) {
      if ((await ui.find({ type: 'Text', text: label }))?.props.underline === true) return name
    }
    return undefined
  }

  // With no focus yet, the first arrow lands on the tab you're on.
  await press('right')
  expect(await on_()).toBe('For You')
  const seen: (string | undefined)[] = []
  for (let i = 0; i < 4; i++) {
    await press('right')
    seen.push(await on_())
  }
  // After Agent comes For You again, and the other way round.
  expect(seen).toEqual(['Remix', 'Positions', 'Agent', 'For You'])
  await press('left')
  expect(await on_()).toBe('Agent')
  await press('left')
  expect(await on_()).toBe('Positions')
  // The panel itself never scrolled.
  expect(scrolled).toEqual([])
  await ui.unmount()
})

test('↑ / ↓ move between the rows as drawn, onto the tab you\'re on at the top', async ($, on) => {
  const { start } = engine(on, true)
  fakeApi(on, READY)
  await start($)

  const ui = await $.ui.mount({ ...FOCUSED, surface: 'terminal' })
  const grid = gridOf(await ui.drawn())
  expect(grid).toEqual([
    ['tab:for_you', 'tab:remix', 'tab:positions', 'tab:agent'],
    ['pass', 'trade'],
    ['edit', 'why', 'save'],
    ['exit'],
  ])
  const go = (from: string | undefined, arrow: 'left' | 'right' | 'up' | 'down') => moveFocus(grid, from, arrow, 1, 'tab:for_you')

  expect(go(undefined, 'down')).toBe('tab:for_you')
  expect(go('tab:remix', 'down')).toBe('trade')
  expect(go('trade', 'right')).toBe('pass')
  expect(go('trade', 'down')).toBe('why')
  expect(go('save', 'down')).toBe('exit')
  expect(go('why', 'down')).toBe('exit')
  expect(go('exit', 'up')).toBe('edit')
  expect(go('trade', 'up')).toBe('tab:for_you')
  // Nothing above the top row or below the bottom one.
  expect(go('tab:remix', 'up')).toBeUndefined()
  expect(go('exit', 'down')).toBeUndefined()
  await ui.unmount()
})

test('↑ with nowhere to go pages the panel; the wheel and one-row ↑ / ↓ scroll as ever', async ($, on) => {
  const { start } = engine(on, true)
  fakeApi(on, READY)
  const { scrolled, scroll, press } = arrows($, on)
  await start($)

  const ui = await $.ui.mount({ ...FOCUSED, surface: 'terminal' })
  await press('right') // onto For You, in the top row
  await press('up')
  expect(scrolled).toEqual([-40])
  await scroll(3, { pointer: { column: 4, row: 6 } })
  await scroll(-1)
  expect(scrolled).toEqual([-40, 3, -1])
  await ui.unmount()
})

test('with Claude done, ↑ from the tabs reaches Back to Claude and Keep playing', async ($, on) => {
  const { start } = engine(on, true)
  fakeApi(on, READY)
  on('turn.start', (_$, e) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: 'All done.' }))
  await start($)
  await $.turn.start({ text: 'fix the failing test', turnId: 't1' })
  await $.turn.complete({ answer: 'All done.', durationMs: 1000, isAborted: false, turnId: 't1', reason: 'answer' })

  const ui = await $.ui.mount({ ...FOCUSED, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Claude finished/ })).toBeDefined()
  const grid = gridOf(await ui.drawn())
  expect(grid[0]).toEqual(['back', 'keep'])
  expect(moveFocus(grid, 'tab:for_you', 'up', 1, 'tab:for_you')).toBe('back')
  expect(moveFocus(grid, 'back', 'right', 1, 'tab:for_you')).toBe('keep')
  expect(moveFocus(grid, 'keep', 'right', 1, 'tab:for_you')).toBe('back')
  expect(moveFocus(grid, 'keep', 'down', 1, 'tab:for_you')).toBe('tab:for_you')
  await ui.unmount()
})

test('moving the focus onto a tab (Tab, a click) opens it; the plugin\'s own focus does not', async ($, on) => {
  const { start } = engine(on, true)
  const calls = fakeApi(on, READY)
  // The engine beneath: the ring lands wherever it is sent.
  on('ui.focus', { plugin: '*' }, () => ({}))
  await start($)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  // The tab you're on is drawn underlined.
  const isOn = async (label: RegExp) => (await ui.find({ type: 'Text', text: label }))?.props.underline === true
  expect(await isOn(/^For You/)).toBe(true)

  const move = (element: string, origin: { kind: 'person' } | { kind: 'plugin'; name: string } = { kind: 'person' }) =>
    $.ui.focus({ component: 'Pane', requestId: 'ticksy', plugin: 'ticksy', element, origin })

  await move('tab:remix')
  expect(await isOn(/^Remix/)).toBe(true)
  await move('tab:positions')
  expect(await isOn(/^Positions/)).toBe(true)
  expect(calls).toContainEqual(expect.objectContaining({ method: 'GET', path: '/api/positions' }))

  // Past the tab row the tab stays as it was.
  await move('exit')
  expect(await isOn(/^Positions/)).toBe(true)
  // A plugin moving the ring (autoFocus, $.ui.focus) is not the person choosing a tab.
  await move('tab:agent', { kind: 'plugin', name: 'ticksy' })
  expect(await isOn(/^Positions/)).toBe(true)
  await ui.unmount()
})

test('without raw keys (VS Code panel, mobile) there is no arrow-key bar, only the buttons', async ($, on) => {
  const { start } = engine(on, true)
  fakeApi(on, READY)
  await start($)
  for (const surface of ['vscode', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await ui.find({ key: 'keys' })).toBeUndefined()
    expect(await ui.find({ key: 'pass' })).toBeDefined()
    await ui.unmount()
  }
})

const AGENT = {
  agent: { name: 'Desk', status: 'active', stake_usd: 10, max_stake_usd: 50 },
  memory: { nodes: 3, edges: 1 },
  triggers: [
    { name: 'Geopolitics – Conflict & Diplomacy Watch', topic: 'Geopolitics', enabled: true, required: true, form: {} },
    { name: 'Iran Strike Watch', topic: 'Iran', enabled: true, required: false, form: {} },
  ],
  events: [],
}

test('Find people sits on Remix and the wallet on the Agent tab, neither on For You', async ($, on) => {
  const { start } = engine(on, true)
  fakeApi(on, { ...READY, 'GET /api/agent': () => AGENT })
  await start($)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ key: 'people' })).toBeUndefined()
  expect(await ui.find({ key: 'wallet' })).toBeUndefined()
  await ui.press({ key: 'tab:remix' })
  expect(await ui.find({ key: 'people' })).toBeDefined()
  expect(await ui.find({ key: 'wallet' })).toBeUndefined()
  await ui.press({ key: 'tab:agent' })
  expect(await ui.find({ key: 'wallet' })).toBeDefined()
  expect(await ui.find({ key: 'people' })).toBeUndefined()
  // The compulsory geopolitics trigger says so.
  expect(await ui.find({ type: 'Text', text: /required/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /Only these NewsLiquid triggers wake your agent/ })).toBeDefined()
  await ui.unmount()
})

test('the card opens with its news, linked, and the trigger that fired; a left-click on the link is no pass', async ($, on) => {
  const { start } = engine(on, true)
  const calls = fakeApi(on, READY)
  await start($)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  const drawn = JSON.stringify(await ui.drawn())
  expect(drawn).toContain('NewsLiquid trigger: Geopolitics – Conflict & Diplomacy Watch')
  expect(drawn).toContain('https://example.com/news')
  expect(drawn).not.toContain('"text":"News:"') // no longer a line under the card
  const swipes = () => calls.filter(c => c.path === '/api/cards/c1/swipe').length
  await ui.pointer({ type: 'down', x: 4, y: 2, button: 'left', in: 'card' })
  expect(swipes()).toBe(0)
  await ui.pointer({ type: 'down', x: 4, y: 8, button: 'left', in: 'card' })
  expect(swipes()).toBe(1)
  await ui.unmount()

  // Without a Client (VS Code's panel), the same news heads the card.
  const plain = await $.ui.mount({ ...PANE, surface: 'vscode' })
  expect(await plain.find({ type: 'Text', text: /NewsLiquid trigger: Geopolitics/ })).toBeDefined()
  await plain.unmount()
})

test('the agent\'s quote drops its evidence tags; a card without a trigger names none', () => {
  expect(plainQuote('Lisnard must win, including a runoff [ev-18].')).toBe('Lisnard must win, including a runoff.')
  expect(plainQuote('Both sides confirm [ev-3] [e12]')).toBe('Both sides confirm')
  expect(cardNews({ ...CARD, event: { headline: 'Strike reported', url: null } })).toEqual({ headline: 'Strike reported', url: null, via: null })
  expect(cardNews({ ...CARD, event: null })).toBeNull()
})

