// Runs the panel against a fake Ticksy API: `claude plugin test claude-plugin`.
import { expect, mock, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'
import type { On } from 'claude-code'
import { TICKSY_API as API } from './endpoint'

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
  event: { id: 'e1', headline: 'Talks moved to Cairo', url: 'https://example.com/news', source: 'Reuters', received_at: null },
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
  for (const [key, hotkey] of [['tab:for_you', '1'], ['tab:agent', '4'], ['pass', 'p'], ['trade', 't'], ['edit', 'e'], ['why', 'r'], ['news', 'n'], ['exit', 'q']]) {
    expect(drawn).toContain(`"key":"${key}"`)
    expect(drawn).toContain(`"hotkey":"${hotkey}"`)
  }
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

test('moving the focus onto a tab (← / →, Tab) opens it; the plugin\'s own focus does not', async ($, on) => {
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
  await move('news')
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
