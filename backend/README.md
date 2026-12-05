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

## The agent: one model, two workers, and Shape for memory

Every model call uses `LLM_MODEL` (`gpt-6-sol`) at `LLM_REASONING_EFFORT` (`high`). See [app/agent/workers.py](app/agent/workers.py).

**Research worker** ([app/agent/research/](app/agent/research/)) runs when a NewsLiquid trigger fires, and at no other time: onboarding sends no stories, and there is no endpoint to feed it a headline. Every agent has the compulsory *Geopolitics – Conflict & Diplomacy Watch* trigger next to the ones written for its topics ([app/agent/triggers.py](app/agent/triggers.py)). The API adds it to any agent missing it at startup, and refuses to switch it off on its own. Each card links the article NewsLiquid fired on and names the trigger. It follows the Conduence wake harness: Load Context, then Reasoning, then Decision, then Commit.

- A fixed first search on the headline runs. Then the model plans its own tool calls: `find_markets`, `tag_markets`, `market_snapshot`, `smart_money`, `search_news` and `search_memory`.
- Before running a plan, code drops follow-ups on market ids no tool returned, URL queries and calls already made in the wake. Budgets cap model calls, tool calls and time.
- Code validates every number before a card exists. A market no tool returned can never become a card.
- Memory is loose context. A card the news moves but memory never mentions keeps its full stake. Memory-linked cards 2 or 3 links away get 0.75× or 0.5× stake.

**Book worker** ([app/trading/watcher.py](app/trading/watcher.py)) prices open positions. It exits on take profit, stop loss, time limit or resolution, and never opens a position.

**Shape** ([app/agent/shape.py](app/agent/shape.py)) is the backend model that updates memory, modelled on Conduence's Shape mode memory distiller. When you confirm a right swipe, it reads the card's reasoning and decision, plus your own take profit or stop loss when you changed them. Then it:

1. Extracts the card's main topic and one short delta statement (no thesis rewrite, no invented facts).
2. Merges that into your existing memory:
   - If the topic is already a node, its weight goes up and the statement is added to its teachings. The node's summary is never rewritten.
   - Otherwise it creates a new node.
   - It links the topic to up to 3 related nodes you already have.

Shape needs no sandbox, no tools and no wake, and it never learns from the same card twice. If the model is down, it saves a plain statement taken from the card. Passes and scrolling never reach memory. News wakes read the latest teachings as part of each node's summary.

Each run is logged in `agent_runs`. News wakes also put their audit in the card's reasoning on Hedera.

## Deployment (AWS)

The API runs as a single container on an AWS Lightsail container service. It has to be one replica, because the watcher and the Hedera publisher must run only once. The service gets a built-in HTTPS URL.

- **Live URL:** https://conduence-api.xh10jb5s0mn06.us-east-1.cs.amazonlightsail.com
- **Redeploy:** from `backend/`, run `bash deploy/aws_lightsail.sh`. It builds the image, pushes it to ECR and rolls out a new revision. The container's environment is `backend/.env`, and no values are printed.
- **Connect a terminal:** `conduence --api <url>`, or set `CONDUENCE_API=<url>`.

## Workers

By default the research and book workers are the **main Conduence images**: the event-dispatcher plus orchestrator-worker sandboxes. This API acts as their control plane, and memory lives in Zep. Without the dispatcher settings everything runs in this process instead (local mode). [FLEET.md](FLEET.md) covers how it fits together and how to deploy it.

## Without the optional keys

| Missing | Effect |
| --- | --- |
| `FIRECRAWL_API_KEY` | Memory is built without articles. |
| `NEWSLIQUID_APP_TOKEN` / `SIX551_TOKEN` | Triggers are saved as `unconfigured`. Nothing wakes the agent, so no cards arrive. |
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
