# Running the main Conduence workers for this app

This app reuses the main Conduence images unchanged: event-dispatcher, orchestrator-worker and unified-mcp. That gives it the same research worker and the same book worker as the main application. This API, and with it this Supabase project, takes over as their control plane. **No image is rebuilt.** You deploy new *instances* of the same images that point at this project and this API.

```
NewsLiquid ── strategy.triggered ──▶ event-dispatcher (new instance, reads THIS Supabase)
                                         │  envelope = config snapshot + open book + capability token
                                         ▼
                         orchestrator-worker sandboxes (template image unchanged, new pool "swipe-pool")
                           research wake ── tools ──▶ unified-mcp
                           book wake (every trigger, when anything is held)
                                         │
             POST /api/internal/trading/paper-intents      enter → swipe card; exit/adjust → position
             POST /api/internal/orchestrator-runs/{id}     run report → card reasoning → Hedera
                                         ▼
                              this API (control plane) ──▶ Zep (memory), Supabase, Polymarket
```

## What changed for the new Supabase

The dispatcher **reads** four tables and never writes:
- `trigger_sandbox_routes`
- `agent_registry`
- `agent_configs`
- `agent_markets`

`supabase/migrations/0002_fleet.sql` creates them with main's column names, types and CHECKs, plus main's three route RPCs, copied verbatim. The worker reads nothing from Supabase; it only gets the envelope. So the only Supabase change the images see is the project URL in the dispatcher's env.

This API writes those tables:

| When | What is written | Code |
|---|---|---|
| Onboarding, pause/resume, stake or trigger edits | Agent config and routes | `app/fleet/provision.py` |
| Every position open, close or revision | The `agent_markets` mirror, plus a push of the book to the dispatcher | `app/fleet/book.py` |

## The research worker

The research worker runs exactly as in main.
- Each agent is configured with:
  - `model: gpt-6-sol`, `reasoning_effort: high`;
  - `memory_temperature: high` (memory guides but never refuses, so it trades outside memory);
  - `trading_mode: paper`.
- In paper mode the worker sends its entries to `paper-intents`, and we turn each one into a swipe card. Nothing is booked, so the worker's book only ever holds trades the user approved.
- Prices come in YES terms, and exit thresholds are on the held side. Both are converted for the card.
- The card stake is the worker's Kelly stake, capped at the user's max stake.
- **Limit:** the image hardcodes `MAX_ENTRIES_PER_WAKE = 3`, so each event yields **up to 3** cards. Four would need a new worker image.

## The book worker

The book worker also runs as in main. The dispatcher starts a book review with every accepted trigger whenever the agent's book is not empty, so all held positions are re-analysed on every incoming trigger. Its decisions arrive at `paper-intents`:
- **exit:** the position is closed now. A paper position gets a book fill; a live one is sold FAK.
- **adjust:** take-profit, stop-loss, thesis and conviction are revised.
  - A live take-profit order is cancelled and placed again at the new level.
  - Every revision is kept in `positions.revisions`. Main overwrites instead.
  - The user is notified.

The deterministic watcher stays on as a safety net, the way main's stop watcher does for live positions. It handles entry fills, the card's take-profit, stop-loss and time limit, and resolution.

## Memory (Zep)

Memory follows main's layout:
- **One graph per agent:** the Zep user is `sb-<user>-orchestrator-graph-<graph>`, with thread `<zep user>-memory`.
- **Same Zep project as main:** its ontology is already set.

What gets written there:
- **Onboarding research:** the thesis and topic notes, as `source: "thesis"` and `"teaching"`.
- **Each confirmed right swipe:** Shape turns the trade into a first-person teaching.
- **A preference profile**, refreshed after each trade from the user's last 15 trades. It is also written into the agent's mandate (`user_prompt`).

The worker pins every teaching into every stage of every wake.

## Deploy

Shared secrets must be identical everywhere they appear:

| Secret | Where |
|---|---|
| `CONDUENCE_WAKE_AUTH_TOKEN` | This API, the dispatcher, the workers (as `WAKE_AUTH_TOKEN`) |
| `EVENT_DISPATCHER_AUTH_TOKEN` | This API, the dispatcher, the workers |
| `CONDUENCE_MCP_SIGNING_SECRET` | The dispatcher, the workers, unified-mcp |

1. **Supabase:** run `0001_init.sql`, then `0002_fleet.sql`, on the new project.
2. **Public URL for this API.** Blaxel sandboxes call it as `CONTROL_PLANE_URL`, so `127.0.0.1` will not work. Either deploy it, or tunnel it for a demo.
3. **unified-mcp:** deploy `blaxel/unified-mcp` from the main repo under a new name, e.g. `conduence-swipe-mcp`, by editing only `name` in `blaxel.toml`.
   - Env: `PREDEXON_API_KEY`, `SIX551_TOKEN`, `EXA_API_KEY`, `CONDUENCE_MCP_SIGNING_SECRET`.
   - Reusing main's deployment also works, but then this fleet must share main's signing secret.
4. **event-dispatcher:** deploy `blaxel/event-dispatcher` under a new name, e.g. `conduence-swipe-dispatcher`, editing only `name`.
   - Env, values for this app:

     | Var | Value |
     |---|---|
     | `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | The new project |
     | `CONTROL_PLANE_URL` | This API's public URL |
     | `EVENT_DISPATCHER_URL` | Its own URL |
     | `SIX551_TOKEN` | The 6551 account that owns `NEWSLIQUID_APP_TOKEN`'s strategies |
     | `SANDBOX_POOL_NAME_PREFIX` | `swipe-pool` |

   - Env, shared and Blaxel:
     - `EVENT_DISPATCHER_AUTH_TOKEN`, `CONDUENCE_WAKE_AUTH_TOKEN`, `CONDUENCE_MCP_SIGNING_SECRET`
     - `BL_WORKSPACE`, `SELF_HEARTBEAT_TOKEN`
     - `SANDBOX_POOL_SIZE`, `SANDBOX_BOOK_POOL_SIZE`
5. **Worker pool:** from the main repo, run `python .agents/ops/provision_sandbox_pool.py --env-file <swipe-fleet.env>`.
   - The env file holds the same pool vars, plus:
     - `SANDBOX_POOL_IMAGE`: the existing `conduence-orchestrator` template
     - `UNIFIED_MCP_URL`
     - `AZURE_AI_FOUNDRY_ENDPOINT`, `AZURE_AI_FOUNDRY_API_KEY`
     - `ZEP_API_KEY`
     - `CONTROL_PLANE_URL`
     - `EVENT_DISPATCHER_URL`
   - The `swipe-pool` prefix keeps these sandboxes apart from main's `orch-pool`.
6. **This API:** fill in the "Workers" block of `.env` (see `.env.example`) and restart.
   - `GET /api/config` lists anything missing.
   - New users are provisioned during onboarding. Existing users can be provisioned with `python -c "import asyncio; from app.fleet import provision; asyncio.run(provision.sync('<user_id>'))"`.

## Local mode

Without the dispatcher values, or with `WORKER_MODE=local`, everything runs in this process instead:
- the NewsLiquid socket;
- the in-process research harness (a port of main's harness);
- the watcher.

This mode is for offline development. Memory still goes to Zep when `ZEP_API_KEY` is set.
