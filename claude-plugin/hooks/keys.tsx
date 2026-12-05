// The arrow-key bar under the card. A docked panel's own focus ring keeps the arrow
// keys for walking its buttons; a Client region instead gets every key once a click
// gives it the focus. So one click here turns on ← / → swiping (and the letter keys)
// until Esc hands the keys back. Each key goes to the hooks module as { action: 'key' }.
import type { ClientModule } from 'claude-code'

type Props = { screen: 'card' | 'quote' }
type State = { hover: boolean }

const Keys: ClientModule<Props, State> = (props, surface) => {
  const { Text } = surface.elements
  const hover = surface.state?.hover ?? false

  surface.onPointer(ev => {
    if (ev.type === 'enter') surface.setState({ hover: true })
    else if (ev.type === 'leave') surface.setState({ hover: false })
    // A click only takes the keys; it never passes or trades a card.
  })
  surface.onKey(ev => {
    if (ev.ctrl || ev.meta) return
    surface.post({ action: 'key', key: ev.key })
  })

  const text =
    props.screen === 'quote'
      ? '⌨  Arrow keys: Enter place order · ← back · r fresh quote  (click here first)'
      : '⌨  Arrow keys: ← pass · → trade · letters as shown  (click here first, Esc to stop)'
  return (
    <Text {...(hover ? { color: 'claude', bold: true } : { dimColor: true })}>
      {text}
    </Text>
  )
}

export default Keys
