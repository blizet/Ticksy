# Conduence mobile API (hackathon build)

A slim FastAPI service behind the `conduence` terminal app (`../cli`). Onboarding builds each user an agent: NewsLiquid triggers, a news-researched memory and a Privy wallet. When a trigger fires, the agent (`gpt-6-sol`, high reasoning effort) picks 3–4 Polymarket markets. They land on top of the user's swipe stack (LIFO). A right swipe returns a live quote, and confirming it places the order. The reasoning behind every card is published to Hedera HCS.

## Setup

```bash
cd backend
python -m venv .venv && .venv/Scripts/activate      # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                                 # then fill it in
```

1. **Supabase.** Create a new project. Run `supabase/migrations/0001_init.sql` in the SQL editor. Put the URL and service-role key in `.env`. Terminals get their own account from `POST /api/cli/register` (turn it off with `ALLOW_CLI_REGISTER=0`).
2. **LLM.** `AZURE_AI_FOUNDRY_ENDPOINT` and `AZURE_AI_FOUNDRY_API_KEY` must be set. Onboarding refuses to start without them.
3. **One-time scripts.** Optional, but each one unlocks a feature:
   ```bash
   python -m scripts.create_hcs_topic          # prints HEDERA_TOPIC_ID
   python -m scripts.create_privy_key_quorum   # prints PRIVY_OWNER_QUORUM_ID
   python -m scripts.seed_demo_users --no-llm  # demo traders for People and Remix
   ```
4. **Run.** `pip install -e ../cli`, then `conduence`. It starts this API on `127.0.0.1:5000` by itself. To run the API by hand, use `uvicorn app.main:app --port 5000 --reload`. See [../cli/README.md](../cli/README.md).

`GET /api/config` lists any missing required keys. 

## The agent: one model, two workers

Every model call uses `LLM_MODEL` (`gpt-6-sol`) at `LLM_REASONING_EFFORT` (`high`). See [app/agent/workers.py](app/agent/workers.py).

**Research worker** ([app/agent/research/](app/agent/research/)) follows the Conduence wake harness: Load Context, then Reasoning, then Decision, then Commit. The model plans tool calls: `find_markets`, `tag_markets`, `market_snapshot`, `smart_money`, `search_news` and `search_memory`. Code checks each plan before it runs. It drops follow-ups on market ids no tool returned, URL queries and calls already made in the wake. Budgets cap model calls, tool calls and time. Code validates every number before a card exists, and a market no tool surfaced can never become a card. It has two kinds of wake:

- **News wake** (a trigger fires). A fixed first sweep searches the headline. Then the model looks for more markets, reasons (and can ask for more context up to 2 times), decides and commits 3–4 cards. Memory is loose context. A card the news moves but memory never mentions is allowed at full stake. Memory-linked cards 2 or 3 links away get 0.75× or 0.5× stake.
- **Right-swipe wake** (you confirm a trade). The model researches the trade's storyline and rewrites memory: it updates nodes and their weights, adds cause-and-effect links, lowers stale nodes, revises the thesis and records your trading preferences. It compares your take profit and stop loss with the agent's. It ends with a one-line "learned" notification. Swipes made while a wake is running are learned from together in the next wake. Passes and scrolling never reach memory.

**Book worker** ([app/trading/watcher.py](app/trading/watcher.py)) prices open positions. It exits on take profit, stop loss, time limit or resolution, and never opens a position.

Each wake's audit (stages, budget used, dropped calls) is stored in `agent_runs.output`. News wakes also put it in the card's reasoning on Hedera.

## Without the optional keys

| Missing | Effect |
| --- | --- |
| `FIRECRAWL_API_KEY` | Memory is built without articles. First events come from market movers. Simulate needs a typed headline. |
| `NEWSLIQUID_APP_TOKEN` / `SIX551_TOKEN` | Triggers are saved as `unconfigured` and no live events arrive. Use **Simulate**. |
| `HEDERA_*` | Cards show reasoning with `hcs_status = unconfigured`. |
| `PRIVY_*` | No wallets are created. Paper trading still works. |

## Trading safety

- `TRADING_ENV=paper` (the default) simulates fills against the live CLOB order book. `live` sends real orders from the user's Privy wallet. Live mode needs pUSD on Polygon and the Builder keys.
- `TRADING_KILL_SWITCH=1` refuses every new quote and order.
- `MAX_STAKE_USD` caps every trade. Quotes expire after `QUOTE_TTL_S` seconds.
- Exits:
  - Take profit rests on the book as a GTC sell when the size allows. Otherwise the watcher handles it.
  - The watcher (every `WATCHER_INTERVAL_S` seconds) enforces the stop loss and time limit with FAK sells.

## Tests

```bash
pytest
```
