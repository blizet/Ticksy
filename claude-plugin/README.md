# Ticksy for Claude Code

A panel inside Claude Code where you swipe Polymarket cards while Claude works. It opens beside the chat when you send Claude a prompt. It tells you when Claude finishes or needs your approval.

It talks to the same API as the terminal app in `cli/`, so your account, cards and positions are the same in both.

## Install

At the Claude Code prompt:

```
/plugin install ticksy --marketplace blizet/Ticksy
```

Answer `y` to add the marketplace, then pick a scope. There is nothing to configure: the panel talks to the hosted Ticksy API, and the first time it opens you create your account by picking a name.

To try it from a checkout without installing, start Claude Code with the folder loaded:

```bash
claude --plugin-dir ./claude-plugin
```

## Using it

Send Claude any prompt and the panel opens on the right. You can also open it yourself with `/ticksy`.

Every action shows its key beside it (`p: ← Pass`). Press the key or click the action.

| Key | Does |
| --- | --- |
| `p`, or left-click the card | Pass |
| `t`, or right-click the card | Get a live quote, then `y` (or Enter) to place the order, `b` to go back |
| `e` | Set your own entry, stake, take profit, stop loss and time limit |
| `r` | Read why the agent picked it, checked against Hedera |
| `s` / `u` | Save the card / undo the last pass |
| `n` | Give your agent a headline |
| `f` / `w` | Find people to follow (fills Remix) / open your wallet |
| `1`–`4` | For You · Remix · Positions · Agent |
| `←` / `→` · `↑` / `↓` | Move along a row (round past the ends) · between rows (needs the keybinding below) |
| `a` | Pause or resume your agent (Agent tab) |
| `q` | Close the panel |
| `Esc` | Give the keys back to the prompt (the panel stays open) |

Keys work once you click the panel; clicks work any time.

**Arrow keys.** `←` / `→` move along a row and come round at the ends (Agent → For You); on the tab row they switch tabs. `↑` / `↓` move to the row above or below: from the tabs, `↑` reaches **Back to Claude** / **Keep playing** when Claude is done, and coming back up onto the tabs lands on the tab you're on.

Claude Code moves a panel's focus in one line and doesn't tell a plugin which key moved it, and a plugin can't bind keys. So the arrows go on the panel's scroll keys, which Ticksy reads (each has its own size of step) and turns into moves. Add this to `~/.claude/keybindings.json` (merge it into the `bindings` list if the file already exists):

```json
{
  "$schema": "https://www.schemastore.org/claude-code-keybindings.json",
  "bindings": [
    { "context": "Pane", "bindings": { "left": "pane:top", "right": "pane:bottom", "up": "pane:pageUp", "down": "pane:pageDown" } }
  ]
}
```

What that changes:

- The binding applies to every plugin's panel. In a panel other than Ticksy's, the arrows page and jump to the top and bottom.
- In Ticksy's panel, PgUp, PgDn, Home and End move like `↑`, `↓`, `←` and `→`. With nowhere to go up or down, `↑` / `↓` page through a long panel instead. The mouse wheel scrolls as before.
- In an inline panel (Claude Code not in fullscreen) whose content fits, `↑` / `↓` act like `←` / `→`. The two steps are the same size there, so Ticksy can't tell them apart.
- Typing in a field is unaffected. Once you click the arrow-key bar, the arrows go to the bar.

Tab and Shift+Tab still walk every button in order, and a tab also opens when Tab or a click puts the focus on it.

**Arrow keys on the card.** Inside a panel, Claude Code keeps the arrow keys for moving between buttons. To swipe with them, click the **⌨ Arrow keys** bar under the card once: then `←` passes, `→` trades, Enter places the order on the quote screen, and the letter keys above keep working. `Esc` hands the keys back. The bar shows in the terminal and the desktop app, which report raw keys to it.

The top of the panel shows what Claude is doing:

- **Claude is working**, with the minutes so far.
- **Claude needs your approval.** Press `Esc` and answer it. Claude waits until you do.
- **Claude finished. Back to work!** Choose **Back to Claude** (closes the panel) or **Keep playing**.

The status line under the prompt shows your cards, open positions and P&L.

The first time, the panel asks for a name, walks you through picking topics and a stake, and shows your deposit wallet. Trades are paper trades unless the server runs with `TRADING_ENV=live`.

### Commands

| | |
| --- | --- |
| `/ticksy` | Open the panel |
| `/ticksy close` | Close it |
| `/ticksy logout` | Forget this machine's Ticksy login |

### Settings (`/config` → ticksy)

| Setting | Default | |
| --- | --- | --- |
| Open while Claude works | on | Open the panel each time you send a prompt |
| Close when Claude finishes | off | Close it by itself at the end of Claude's turn |

## Where it shows

- **Terminal** (including VS Code's built-in terminal): the panel docks beside the chat in Claude Code's fullscreen layout once the terminal is at least 110 columns wide. It opens by itself from 144 columns; below that, open it with `/ticksy`. Left- and right-clicks on the card work here.
- **Claude Code desktop app**: the same, with clicks.
- **VS Code extension's chat panel and mobile**: no clicks on the card. Use the **Pass** and **Trade** buttons.

If you already use the terminal app (`conduence`) against the same API, the panel signs in with that account.

## Development

```bash
claude plugin validate claude-plugin   # checks the manifest and the hooks module
claude plugin test claude-plugin       # runs hooks/ticksy.test.tsx against a fake API
```

| File | What it holds |
| --- | --- |
| `.claude-plugin/plugin.json` | Name, version and the settings above |
| `hooks/register.tsx` | The hooks: Claude's turn and approval events, `/ticksy`, polling, and the panel's drawing |
| `hooks/card.tsx` | The card, drawn where the surface reports clicks and keys |
| `hooks/api.ts` | The API client |
| `hooks/format.ts` | Prices, times and the card's lines (ported from `cli/conduence/fmt.py` and `card.py`) |
| `hooks/nav.ts` | The arrow keys: the panel's rows of buttons, and where each arrow moves the focus |
| `types/index.d.ts` | The state the panel keeps for the session |

Bump `version` in `plugin.json` when you ship a change, so installed copies pick it up with `claude plugin update ticksy`.
