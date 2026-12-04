"""Unit tests for the pure pieces: ranking, stack order, quote math, payloads, chunking, signing."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import feed, hedera
from app.agent.matcher import candidate_lines, distinctive_query, entity_queries, stake_for, validate_pick
from app.newsliquid.payload import build_strategy_payload, clean_sources, event_fields, stable_event_id
from app.polymarket import smart_money, umbrella
from app.polymarket.clob import Book, estimate_buy, estimate_sell, parse_book
from app.trading import privy, signer
from app.trading.quotes import Overrides, QuoteError, build_quote, round_to_tick
from app.trading.watcher import decide


# -- reverse umbrella --------------------------------------------------------

def _event(title, volume, *labels):
    return {"title": title, "volume24hr": volume, "tags": [{"label": l, "slug": l.lower().replace(" ", "-")} for l in labels]}


def test_rank_subtopics_orders_by_volume_and_drops_nested_and_generic():
    events = [
        _event("A", 900, "Geopolitics", "Iran", "U.S. x Iran", "Featured"),
        _event("B", 800, "Geopolitics", "Iran", "U.S. x Iran"),
        _event("C", 500, "Geopolitics", "Ukraine", "Russia"),
        _event("D", 400, "Geopolitics", "Ukraine", "Russia", "Earn 3.25%"),
        _event("E", 300, "Geopolitics", "Taiwan"),  # one event: not a topic yet
        _event("F", 9999, "Sports", "NBA", "Iran"),  # sports events are ignored entirely
    ]
    chips = umbrella.rank_subtopics(events, parent="geopolitics")
    labels = [c["label"] for c in chips]
    assert labels[0] == "Iran"
    assert "U.S. x Iran" not in labels  # nested inside Iran
    assert "Ukraine" in labels and "Russia" in labels
    assert "Featured" not in labels and "Earn 3.25%" not in labels and "Taiwan" not in labels
    assert chips[0]["volume_24h"] == 1700  # the sports event did not count


def test_drill_down_excludes_parent_so_nested_topics_surface():
    events = [
        _event("A", 900, "Iran", "U.S. x Iran", "Middle East"),
        _event("B", 800, "Iran", "U.S. x Iran", "Middle East"),
    ]
    labels = [c["label"] for c in umbrella.rank_subtopics(events, parent="iran", exclude={"geopolitics"})]
    assert "U.S. x Iran" in labels


# -- LIFO stack ----------------------------------------------------------------

def _card(cid, event, rank, received):
    return {"id": cid, "event_id": event, "rank": rank, "events": {"received_at": received}}


def test_lifo_newest_event_on_top_ranked_within_group():
    cards = [
        _card("a1", "old", 0, "2026-12-01T10:00:00+00:00"),
        _card("a2", "old", 1, "2026-12-01T10:00:00+00:00"),
        _card("b2", "new", 1, "2026-12-02T10:00:00+00:00"),
        _card("b1", "new", 0, "2026-12-02T10:00:00+00:00"),
    ]
    out = feed.order_lifo(cards, swiped=set())
    assert [c["id"] for c in out] == ["b1", "b2", "a1", "a2"]
    assert out[0]["_group"]["size"] == 2


def test_lifo_finishes_a_partly_swiped_group_before_newer_events():
    cards = [
        _card("a1", "old", 0, "2026-12-01T10:00:00+00:00"),
        _card("a2", "old", 1, "2026-12-01T10:00:00+00:00"),
        _card("b1", "new", 0, "2026-12-02T10:00:00+00:00"),
    ]
    out = feed.order_lifo(cards, swiped={"a1"})
    assert [c["id"] for c in out] == ["a2", "b1"]
    assert out[0]["_group"]["position"] == 1 and out[0]["_group"]["in_progress"]


def test_lifo_focus_keeps_the_card_on_screen_in_front():
    cards = [
        _card("a1", "old", 0, "2026-12-01T10:00:00+00:00"),
        _card("b1", "new", 0, "2026-12-02T10:00:00+00:00"),
    ]
    assert [c["id"] for c in feed.order_lifo(cards, set(), focus_event_id="old")] == ["a1", "b1"]


def test_dedupe_markets_keeps_newest_and_respects_exclusions():
    cards = [
        {"id": "1", "condition_id": "c", "outcome": "Yes", "created_at": "2026-12-01"},
        {"id": "2", "condition_id": "c", "outcome": "Yes", "created_at": "2026-12-02"},
        {"id": "3", "condition_id": "d", "outcome": "No", "created_at": "2026-12-02"},
    ]
    out = feed.dedupe_markets(cards, exclude={("d", "No")})
    assert [c["id"] for c in out] == ["2"]


# -- books and quotes ----------------------------------------------------------

def _book(asks, bids=((0.40, 100),), tick=0.01, min_size=5):
    return Book(token_id="t", asks=list(asks), bids=list(bids), tick_size=tick, min_order_size=min_size)


def test_parse_book_sorts_best_first():
    raw = {"asset_id": "t", "bids": [{"price": "0.1", "size": "5"}, {"price": "0.3", "size": "5"}],
           "asks": [{"price": "0.9", "size": "5"}, {"price": "0.5", "size": "5"}], "tick_size": "0.01"}
    book = parse_book(raw)
    assert book.best_bid == 0.3 and book.best_ask == 0.5


def test_estimate_buy_walks_levels():
    est = estimate_buy(_book([(0.50, 10), (0.60, 100)]), 11.0)
    assert est.complete and est.worst_price == 0.60
    assert est.shares == pytest.approx(10 + 6 / 0.60)
    assert estimate_sell(_book([], bids=[(0.4, 10)]), 5).avg_price == 0.4


CARD = {"stake_usd": 10, "target_price": 0.7, "stop_loss": 0.35, "time_limit_hours": 48, "tick_size": 0.01,
        "min_size": 5, "end_date": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()}


def test_market_quote_at_current_ask_with_slippage_cap():
    q = build_quote(card=CARD, book=_book([(0.50, 1000)]), overrides=Overrides(), max_stake_usd=50)
    assert q.order_kind == "market" and q.entry_price == 0.50
    assert q.max_price == 0.52 and q.est_shares == 20.0 and not q.customized
    assert q.potential_profit == pytest.approx(20 * 0.7 - 10)


def test_custom_entry_below_ask_becomes_limit_order():
    q = build_quote(card=CARD, book=_book([(0.50, 1000)]), overrides=Overrides(entry_price=0.455), max_stake_usd=50)
    assert q.order_kind == "limit" and q.entry_price == 0.45 and q.customized


def test_quote_rejects_bad_exits_and_small_limit_orders():
    with pytest.raises(QuoteError) as stop:
        build_quote(card=CARD, book=_book([(0.50, 1000)]), overrides=Overrides(stop_loss=0.55), max_stake_usd=50)
    assert stop.value.field == "stop_loss"
    with pytest.raises(QuoteError) as tp:
        build_quote(card=CARD, book=_book([(0.80, 1000)]), overrides=Overrides(), max_stake_usd=50)
    assert tp.value.field == "target_price"
    with pytest.raises(QuoteError) as size:
        build_quote(card=CARD, book=_book([(0.50, 1000)]), overrides=Overrides(entry_price=0.45, stake_usd=1), max_stake_usd=50)
    assert size.value.code == "min_size"
    with pytest.raises(QuoteError) as hours:
        build_quote(card=CARD, book=_book([(0.50, 1000)]), overrides=Overrides(time_limit_hours=24 * 20), max_stake_usd=50)
    assert hours.value.field == "time_limit_hours"
    with pytest.raises(QuoteError):
        build_quote(card=CARD, book=_book([]), overrides=Overrides(), max_stake_usd=50)


def test_round_to_tick():
    assert round_to_tick(0.4567, 0.01) == 0.46
    assert round_to_tick(0.4567, 0.001, "down") == 0.456


# -- watcher exits -----------------------------------------------------------

def test_watcher_decides_tp_sl_and_time_limit():
    now = datetime.now(timezone.utc)
    pos = {"target_price": 0.7, "stop_loss": 0.35, "expires_at": (now + timedelta(hours=1)).isoformat(), "tp_order_id": None}
    assert decide(pos, _book([], bids=[(0.71, 10)]), now) == "take_profit"
    assert decide(pos, _book([], bids=[(0.34, 10)]), now) == "stop_loss"
    assert decide(pos, _book([], bids=[(0.50, 10)]), now) is None
    assert decide(pos, _book([], bids=[(0.50, 10)]), now + timedelta(hours=2)) == "time_limit"
    assert decide({**pos, "tp_order_id": "x"}, _book([], bids=[(0.71, 10)]), now) is None  # resting TP handles it


# -- matcher helpers ------------------------------------------------------------

MARKET = {"condition_id": "0xc", "question": "Will X happen?", "outcomes": ["Yes", "No"], "token_ids": ["t-yes", "t-no"],
          "prices": [0.4, 0.6], "best_bid": 0.39, "best_ask": 0.41, "tick_size": 0.01, "volume_24h": 1000, "liquidity": 5000,
          "end_date": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(), "event_title": "X"}


def test_validate_pick_maps_outcome_and_repairs_exits():
    pick = {"outcome": "no", "agent_entry": 0.9, "target_price": 0.5, "stop_loss": 0.95, "time_limit_hours": 999,
            "confidence": 0.8, "relevance": 0.9}
    out = validate_pick(pick, MARKET, ask=0.61, base_stake=10, max_stake=50)
    assert out["token_id"] == "t-no" and out["outcome"] == "No"
    assert out["agent_entry"] == 0.63  # capped at ask + 2c
    assert out["stop_loss"] < out["agent_entry"] < out["target_price"] <= 0.99
    assert out["time_limit_hours"] <= 72
    assert out["stake_usd"] == stake_for(0.8, 10, 50)
    assert validate_pick({**pick, "outcome": "Maybe"}, MARKET, ask=0.6, base_stake=10, max_stake=50) is None


def test_candidate_lines_show_both_sides():
    text, keyed = candidate_lines([MARKET])
    assert "[c1]" in text and "Yes 0.4 bid 0.390/ask 0.410" in text and "No 0.6 bid 0.590/ask 0.610" in text
    assert keyed["c1"] is MARKET


def test_queries_pick_distinctive_words():
    assert distinctive_query("Breaking: Iran says talks with the U.S. collapse over enrichment") == "Iran talks U.S collapse enrichment"
    assert "Strait of Hormuz" in entity_queries("Tankers diverted from the Strait of Hormuz after IRGC drills")


# -- smart money ---------------------------------------------------------------

def test_smart_money_summary_counts_leaderboard_holders():
    board = {"0xa": {"rank": 3, "name": "whale", "pnl": 1e6, "volume": 1}, "0xb": {"rank": 9, "name": "", "pnl": 5e5, "volume": 1}}
    holders = [{"token_id": "t", "holders": [
        {"proxy_wallet": "0xA", "amount": 1000, "outcome_index": 0},
        {"proxy_wallet": "0xB", "amount": 500, "outcome_index": 1},
        {"proxy_wallet": "0xC", "amount": 9999, "outcome_index": 1},
    ]}]
    now = datetime.now(timezone.utc).timestamp()
    trades = [{"proxy_wallet": "0xa", "side": "BUY", "size": 100, "price": 0.5, "timestamp": now - 60, "outcome_index": 0}]
    out = smart_money.summarize(["Yes", "No"], holders, trades, board, now=now)
    assert out["lean"] == "Yes" and out["lean_strength"] == pytest.approx(0.67, abs=0.01)
    assert out["sides"][0]["top"][0]["name"] == "whale"
    assert out["flow_24h"]["by_outcome"]["Yes"]["buy_usd"] == 50 and out["flow_24h"]["smart_trades"] == 1


# -- NewsLiquid --------------------------------------------------------------

def test_strategy_payload_from_template_form():
    form = {"news_types": ["reuters", "BBC", "Nope"], "intervalSeconds": 10, "condition_groups": [
        {"id": "core", "logic": "and", "items": [
            {"type": "metric", "metric": "news_score", "operator": ">=", "value": 140},
            {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": ["Iran", "Hormuz"]}]},
        {"id": "empty", "items": [{"type": "metric", "metric": "news_score", "value": 50}]},
    ]}
    body = build_strategy_payload(name="Hormuz watch", description="d", form=form)
    assert body["scope"]["items"][0]["values"] == ["Reuters", "BBC"]
    assert body["intervalSeconds"] == 30 and body["visibility"] == "private"
    groups = body["conditions"]["groups"]
    assert len(groups) == 1 and groups[0]["items"][0]["value"] == 100
    assert clean_sources("CNN, ft ,  bogus") == ["CNN", "FT"]


def test_event_identity_is_stable_and_fields_extracted():
    params = {"id": 42, "text": "Iran closes Hormuz\nmore", "summary": "s", "link": "https://x", "strategy": {"id": 7}}
    assert stable_event_id(params) == stable_event_id(dict(params))
    assert stable_event_id(params).startswith("nl-7-")
    fields = event_fields(params)
    assert fields["headline"] == "Iran closes Hormuz" and fields["url"] == "https://x"


# -- Hedera chunking ---------------------------------------------------------

def test_hcs_envelopes_round_trip_under_message_limit():
    doc = {"rationale": "x" * 9000, "n": [1, 2, 3], "nested": {"é": "ü"}}
    digest, messages = hedera.envelope_chunks("card-1", doc)
    assert all(len(m.encode()) < 1024 for m in messages)
    import json

    rebuilt, check = hedera.reassemble([json.loads(m) for m in reversed(messages)])
    assert rebuilt == doc and check == digest == hedera.reasoning_sha256(doc)
    broken = [json.loads(m) for m in messages][:-1] if len(messages) > 1 else []
    if broken:
        with pytest.raises(hedera.HederaError):
            hedera.reassemble(broken)


# -- Privy canonicalization and the signer -------------------------------------

def test_canonicalize_rejects_floats_and_sorts_keys():
    assert privy.canonicalize({"b": 1, "a": "é"}) == '{"a":"é","b":1}'
    with pytest.raises(privy.PrivyError):
        privy.canonicalize({"x": 0.5})
    with pytest.raises(privy.PrivyError):
        privy.canonicalize({"x": 2**60})


def test_authorization_signature_verifies():
    import base64

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    loaded = privy.load_authorization_key("wallet-auth:" + base64.b64encode(der).decode())
    payload = privy.build_authorization_payload(method="post", url="https://api.privy.io/v1/wallets/x/rpc/", body={"a": "1"},
                                                headers={"privy-app-id": "app"})
    assert payload["url"].endswith("/rpc") and payload["method"] == "POST"
    sig = base64.b64decode(privy.sign_authorization(payload, loaded))
    key.public_key().verify(sig, privy.canonicalize(payload).encode(), ec.ECDSA(hashes.SHA256()))
    with pytest.raises(privy.PrivyError):
        privy.build_authorization_payload(method="POST", url="u", body={}, headers={"authorization": "x"})


class _FakePrivy:
    """Signs digests with a local key, sometimes returning the malleable high-s twin."""

    def __init__(self, account, high_s=False):
        self.account = account
        self.high_s = high_s

    def secp256k1_sign(self, wallet_id, digest):
        signed = self.account.unsafe_sign_hash(digest)
        r, s, v = signed.r, signed.s, signed.v
        if self.high_s:
            s, v = signer.SECP256K1_N - s, signer.flip_v(v)
        return "0x" + r.to_bytes(32, "big").hex() + s.to_bytes(32, "big").hex() + bytes([v]).hex()


@pytest.mark.parametrize("high_s", [False, True])
def test_privy_signer_matches_local_typed_data_signature(high_s):
    from eth_account import Account

    account = Account.create()
    typed = {
        "types": {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "chainId", "type": "uint256"}],
                  "Order": [{"name": "tokenId", "type": "uint256"}, {"name": "side", "type": "uint8"}]},
        "primaryType": "Order",
        "domain": {"name": "Test", "chainId": 137},
        "message": {"tokenId": 2**250 + 7, "side": 0},
    }
    s = signer.PrivySigner(_FakePrivy(account, high_s), wallet_id="w", address=account.address)
    produced = s.sign_typed_data(full_message=typed).signature
    expected = account.sign_typed_data(full_message=typed).signature
    assert bytes(produced) == bytes(expected)
    with pytest.raises(signer.SigningError):
        signer.PrivySigner(_FakePrivy(Account.create()), wallet_id="w", address=account.address).sign_typed_data(full_message=typed)
