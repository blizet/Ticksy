# Ticksy for Claude Code

A panel inside Claude Code where you swipe Polymarket cards while Claude works. It opens beside the chat when you send Claude a prompt. It tells you when Claude finishes or needs your approval.

It talks to the same API as the terminal app in `cli/`, so your account, cards and positions are the same in both.

## Install

At the Claude Code prompt:

```
/plugin install ticksy --marketplace blizet/Ticksy
```

Answer `y` to add the marketplace, then pick a scope. Then point it at your API: run `/config`, find **ticksy**, and set **Ticksy API address** (for example `https://api.your-host.com`). The default is `http://127.0.0.1:5000`, a backend running on your own machine.

To try it from a checkout without installing, start Claude Code with the folder loaded:

```bash
claude --plugin-dir ./claude-plugin
```

## Using it

Send Claude any prompt and the panel opens on the right. You can also open it yourself with `/ticksy`.

| Do this | To |
| --- | --- |
| Left-click the card, or `h` / `←` | Pass |
| Right-click the card, or `l` / `→` | Get a live quote, then **Place order** |
| `e` | Set your own entry, stake, take profit, stop loss and time limit |
| `r` | Read why the agent picked it, checked against Hedera |
| `s` / `z` | Save the card / undo the last pass |
| `n` | Give your agent a headline |
| `f` / `w` | Find people to follow (fills Remix) / open your wallet |
| `1`–`4` | For You · Remix · Positions · Agent |
| `q` or **Exit** | Close the panel |
| `Esc` | Give the keys back to the prompt (the panel stays open) |

Keys work after you click the panel. Clicks work without that.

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
| Ticksy API address | `http://127.0.0.1:5000` | Where the backend runs |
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
| `types/index.d.ts` | The state the panel keeps for the session |

Bump `version` in `plugin.json` when you ship a change, so installed copies pick it up with `claude plugin update ticksy`.
