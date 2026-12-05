# conduence: swipe markets while your agent codes

`conduence` turns the news into Polymarket trades in a second terminal. Your agent reads the headlines, picks 3–4 markets that move on each story and deals them to you as cards. Left-click to pass. Right-click to get a live quote, then press Enter to place the order. Trades are paper trades unless the server is set to live.

## Install and run

```bash
pip install -e ./cli            # or: pipx install -e ./cli
conduence
```

There is nothing to configure: every install talks to the hosted Ticksy API, and you join by creating an account. The first run asks for a display name. It saves this terminal's token in `~/.conduence/config.json`. Then it takes you through onboarding:

1. **Categories.** Pick broad areas; sports and esports aren't offered.
2. **Topics and markets.** Up to 5 topics (🏷) become news triggers, and up to 10 markets (📈) go on a watchlist. Press `d` to drill into a topic.
3. **Stake.** Set your default stake and your maximum stake.

Next comes the **Fund** screen, which shows a QR code for your Privy deposit wallet (pUSD on Polygon) and its live balance. In paper mode you can skip it with Enter. Press `w` to reopen it later.

## Keys

| | |
| --- | --- |
| left-click, `←`, `h` | pass (`z` undoes the last pass) |
| right-click, `→`, `l` | quote → `Enter` confirms, `Esc` cancels |
| `e` / `u` | set your own entry, stake, take profit, stop loss and time limit / reset them |
| `r` | read the agent's full reasoning and check it against Hedera HCS |
| `s` / `m` | save the card / open the market on Polymarket |
| `n` | give your agent a headline (leave it blank for the latest story on your topics) |
| `/`, `f` | find people to follow / follow the author of a Remix card |
| `1`–`4` | For You · Remix · Positions (`x x` closes one) · Agent (`p` pauses it) |
| `q` | quit |

The For You stack is last in, first out. Cards from the newest story go on top, and a story you've started stays on top until you've swiped all its cards. New cards arrive about every 12 s. When For You is empty, your passes switch you over to **Remix**, which shows picks from the agents of people you follow.

## Claude Code integration

```bash
conduence hook install      # adds UserPromptSubmit/Stop hooks to ~/.claude/settings.json (backed up first)
```

When Claude Code starts working, Conduence opens beside it in a split pane (inside tmux or Windows Terminal). The banner shows "coding agent working". When Claude Code finishes, the terminal bell rings and a "back to work" toast appears. Undo it with `conduence hook uninstall`. To stop the automatic split pane, set `"no_autopen": true` in `~/.conduence/config.json`.

## Other commands

```bash
conduence status            # one line: open positions, P&L, cards waiting (for prompts and status bars)
conduence logout
```

For backend development only: `conduence --api http://127.0.0.1:5000` (or `CONDUENCE_API=...`) points the app at a local API, which it then starts for you.
