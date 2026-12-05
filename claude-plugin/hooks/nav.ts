// The panel's arrow keys: its rows of buttons, which arrow a scroll key stands for, and
// where each arrow takes the focus. Plain functions, so the tests can run them on a drawing.
//
// Claude Code's own focus in a panel walks one line through every button, and no hook is
// told which key moved it. So the keybinding in the README puts the arrows on the scroll
// keys, which the `ui.scroll` hook does hear, each with its own size of step: ← / → on
// Home / End (by ∓contentRows), ↑ / ↓ on PgUp / PgDn (by ∓bodyRows). The hook keeps the
// panel where it is and moves the focus itself: ← / → along a row, wrapping round at the
// ends, ↑ / ↓ to the row above or below.

export type Arrow = 'left' | 'right' | 'up' | 'down'

/**
 * The panel's buttons and fields, row by row as drawn: the ones inside one
 * `Box flexDirection="row"` make a row; any other stands on its own row.
 */
export function gridOf(tree: unknown): string[][] {
  const rows: { owner: object | null; keys: string[] }[] = []
  const walk = (node: unknown, owner: object | null): void => {
    if (!node || typeof node !== 'object') return
    if (Array.isArray(node)) {
      for (const child of node) walk(child, owner)
      return
    }
    const el = node as { type?: unknown; props?: Record<string, unknown>; children?: unknown }
    if (el.type === 'Button' || el.type === 'Input' || el.type === 'Select') {
      const key = el.props?.key
      if (typeof key !== 'string') return
      const last = rows[rows.length - 1]
      if (owner !== null && last?.owner === owner) last.keys.push(key)
      else rows.push({ owner, keys: [key] })
      return
    }
    if (el.type !== 'Box') return
    const direction = el.props?.flexDirection
    walk(el.children, direction === 'row' ? el : direction === 'column' ? null : owner)
  }
  walk(tree, null)
  return rows.map(r => r.keys)
}

/**
 * Which arrow a scroll key stands for, and how many times it was pressed (presses that
 * come while the last is still being handled arrive summed); undefined for anything else:
 * a single row (↑ / ↓ without the keybinding), a plugin's scroll.
 */
export function arrowOf(e: { by: number; bodyRows: number; contentRows: number }): { arrow: Arrow; times: number } | undefined {
  const { by, bodyRows, contentRows } = e
  const size = Math.abs(by)
  const as = (unit: number, along: boolean) => ({
    arrow: (along ? (by < 0 ? 'left' : 'right') : by < 0 ? 'up' : 'down') as Arrow,
    times: size / unit,
  })
  if (size === 0) return undefined
  // An inline panel whose rows all fit has bodyRows === contentRows: ← / → win.
  if (size === contentRows) return as(contentRows, true)
  if (size === bodyRows) return as(bodyRows, false)
  if (contentRows > 1 && size % contentRows === 0) return as(contentRows, true)
  if (bodyRows > 1 && size % bodyRows === 0) return as(bodyRows, false)
  return undefined
}

/**
 * Where the focus goes from `from`: ← / → along its row, wrapping round; ↑ / ↓ to the
 * row above or below, onto the tab you're on when that row is the tabs, else the same
 * place along the row. With no focus yet, it starts on `start`. Undefined: nowhere to go.
 */
export function moveFocus(grid: string[][], from: string | undefined, arrow: Arrow, times: number, start: string): string | undefined {
  const r = from === undefined ? -1 : grid.findIndex(row => row.includes(from))
  const row = grid[r]
  if (from === undefined || row === undefined) return grid.some(row => row.includes(start)) ? start : grid[0]?.[0]
  const c = row.indexOf(from)
  if (arrow === 'left' || arrow === 'right') {
    if (row.length < 2) return undefined
    const step = arrow === 'right' ? times : -times
    return row[(((c + step) % row.length) + row.length) % row.length]
  }
  const to = Math.min(grid.length - 1, Math.max(0, r + (arrow === 'down' ? times : -times)))
  const target = grid[to]
  if (to === r || target === undefined) return undefined
  return target.includes(start) ? start : target[Math.min(c, target.length - 1)]
}
