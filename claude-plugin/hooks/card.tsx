// The top card of the stack, drawn where the surface hands us the pointer
// (the terminal and the desktop app). Left-click passes, right-click trades;
// once a click has given it the keys, ← / p pass and → / t trade.
import type { ClientModule } from 'claude-code'

type Seg = [string, string]

type News = { headline: string; url: string | null; via: string | null }

type Props = {
  id: string
  title: string
  news?: News | null
  lines: Seg[][]
}

type State = { hover: boolean }

/**
 * The news link's row in the region: the top border, the title, then the link. Both of
 * the rows above it are one line each (truncated), so this row never moves. A left-click
 * there is for the link, not a pass.
 */
const LINK_ROW = 2

/** "b d i inverse <color>" → Text props, leaving out what is not set. */
function style(code: string) {
  const parts = code.split(' ').filter(Boolean)
  const color = parts.find(p => !['b', 'd', 'i', 'inverse'].includes(p))
  return {
    bold: parts.includes('b'),
    dimColor: parts.includes('d'),
    italic: parts.includes('i'),
    inverse: parts.includes('inverse'),
    ...(color ? { color } : {}),
  }
}

const Card: ClientModule<Props, State> = (props, surface) => {
  const { Box, Text, Link } = surface.elements
  const hover = surface.state?.hover ?? false
  const news = props.news ?? null

  surface.onPointer(ev => {
    if (ev.type === 'enter') surface.setState({ hover: true })
    else if (ev.type === 'leave') surface.setState({ hover: false })
    else if (ev.type === 'down' && ev.button === 'left') {
      if (news?.url && ev.y === LINK_ROW) return
      surface.post({ action: 'pass', id: props.id })
    } else if (ev.type === 'down' && ev.button === 'right') surface.post({ action: 'trade', id: props.id })
  })
  surface.onKey(ev => {
    if (ev.key === 'left' || ev.key === 'p' || ev.key === 'h') surface.post({ action: 'pass', id: props.id })
    else if (ev.key === 'right' || ev.key === 't' || ev.key === 'l') surface.post({ action: 'trade', id: props.id })
  })

  return (
    <Box flexDirection="column" borderStyle="round" borderColor={hover ? 'suggestion' : 'subtle'} paddingX={1}>
      <Text dimColor wrap="truncate-end">
        {props.title}
      </Text>
      {news ? (
        <Box flexDirection="column">
          {news.url ? (
            <Text wrap="truncate-end">
              <Link href={news.url} label={`📰 ${news.headline} ↗`} />
            </Text>
          ) : (
            <Text bold wrap="truncate-end">
              📰 {news.headline}
            </Text>
          )}
          {news.via ? (
            <Text dimColor wrap="truncate-end">
              {news.via}
            </Text>
          ) : null}
          <Text> </Text>
        </Box>
      ) : null}
      {props.lines.map(line =>
        line.length === 0 ? (
          <Text> </Text>
        ) : (
          <Text>
            {line.map(([text, code]) => (
              <Text {...style(code)}>{text}</Text>
            ))}
          </Text>
        ),
      )}
      <Text> </Text>
      <Text>
        <Text color="error">◀ left-click pass</Text>
        <Text dimColor>   </Text>
        <Text color="success">right-click trade ▶</Text>
      </Text>
    </Box>
  )
}

export default Card
