// The top card of the stack, drawn where the surface hands us the pointer
// (the terminal and the desktop app). Left-click passes, right-click trades;
// once a click has given it the keys, ← / p pass and → / t trade.
import type { ClientModule } from 'claude-code'

type Seg = [string, string]

type Props = {
  id: string
  title: string
  lines: Seg[][]
}

type State = { hover: boolean }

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
  const { Box, Text } = surface.elements
  const hover = surface.state?.hover ?? false

  surface.onPointer(ev => {
    if (ev.type === 'enter') surface.setState({ hover: true })
    else if (ev.type === 'leave') surface.setState({ hover: false })
    else if (ev.type === 'down' && ev.button === 'left') surface.post({ action: 'pass', id: props.id })
    else if (ev.type === 'down' && ev.button === 'right') surface.post({ action: 'trade', id: props.id })
  })
  surface.onKey(ev => {
    if (ev.key === 'left' || ev.key === 'p' || ev.key === 'h') surface.post({ action: 'pass', id: props.id })
    else if (ev.key === 'right' || ev.key === 't' || ev.key === 'l') surface.post({ action: 'trade', id: props.id })
  })

  return (
    <Box flexDirection="column" borderStyle="round" borderColor={hover ? 'suggestion' : 'subtle'} paddingX={1}>
      <Text dimColor>{props.title}</Text>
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
