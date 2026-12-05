# Ticksy

**Swipe-to-trade prediction markets, driven by an agent that reads the news for you.**

Ticksy is a mobile-first app for [Polymarket](https://polymarket.com). You tell it what you care about, an agent watches the news on your behalf, and it turns breaking events into a stack of market cards you can swipe on: right to take a quote, left to pass. Every swipe teaches the agent what you like.

> Hackathon project. Currently focused on Polymarket only (no sports / esports).

## One ideology

> **"Entry toh koi bhi bata dega, bhai. Exit with profit, woh Ticksy karwayega."**
> *(Anyone can tell you when to get in, even an agent. Getting out with profit is the part Ticksy exists to deliver.)*

Everyone can recommend when to enter a market, and our agent does too. But the whole product is built on one belief: **the agent's real job is helping you exit with profit.** That is why every card carries a target price, take-profit, stop-loss and a time limit.

## The idea

1. **Onboarding picks your interests.** You start with broad topics (geopolitics, politics, economics, crypto) and narrow down as you go, e.g. *Geopolitics → Iran–Israel*.
2. **The agent builds itself around your choices.** From the onboarding form it automatically creates:
   - an **agent** that tracks your topics,
   - **triggers** for each specific topic you picked (modelled on templates like *Geopolitics – Conflict & Diplomacy Watch*, *US Politics & Elections Pulse*, *Trade, Sanctions & Tech-Policy Shock*), plus the *Geopolitics – Conflict & Diplomacy Watch* trigger itself, which every agent carries and can't switch off on its own,
   - a **memory** built by fetching news and articles (Firecrawl) and reasoning about how they relate.
3. **Events become cards.** Only a NewsLiquid trigger wakes the agent. When news fires one, the agent suggests 3–4 Polymarket markets for that event, ranked by how well the news lines up with the market movement and how confident the agent is.
4. **You swipe.** Right = generate a quote at the current price. Left = skip. Swipes update your memory, which shapes future recommendations.

## Home screen

| Mode | What it does |
| --- | --- |
| **Generalized swiping** | Cards recommended from your preferences. Each card shows three prices: the agent's suggested **entry**, the **current** price and the **target** price. |
| **Remix swiping** | Shown when your queue is empty: markets that the people you follow are being suggested, which you can enter at the current price. |

## Card layout

1. Polymarket title + save button
2. Smart-money activity
3. Agent quote and current price (one column) · take-profit, stop-loss and time limit (other column)
4. Customisation controls for those values: the quote re-prices with your changes
5. Link to the agent's reasoning, stored on Hedera

## Queue behaviour

The card stack is **LIFO**: the newest event's markets always sit on top, because fresh events carry the best prices. If you are mid-way through resolving another event's markets, finish those first, then the latest ones appear. The stack auto-refreshes.

## Swipe while Claude works

Ticksy also runs as a panel inside Claude Code. It opens beside the chat when you send Claude a prompt, and tells you when Claude finishes or needs your approval:

```
/plugin install ticksy --marketplace blizet/Ticksy
```

See [`claude-plugin/README.md`](claude-plugin/README.md).

## Planned stack

- **Frontend:** Next.js (mobile-first web app)
- **Backend:** Python / FastAPI, Supabase for storage
- **Agent:** LLM reasoning over news + market data, Firecrawl for retrieval
- **Markets:** Polymarket
- **Reasoning proofs:** Hedera

## Status

Early skeleton. Frontend and backend land next, step by step.
