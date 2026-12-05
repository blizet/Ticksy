"""Environment-driven settings. Read once; tests reset with ``get_settings.cache_clear()``."""
from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

BACKEND_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND_ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(float(_env(name) or default))
    except ValueError:
        return default


def _bool(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


# Every agent-facing tool the main unified-mcp serves (its TOOL_MANIFEST minus server_only rows).
DEFAULT_TOOL_CATALOG: tuple[str, ...] = (
    "find_markets", "get_market_snapshot", "get_event_bundle", "websearch", "list_news_types",
    "scan_smart_activity", "get_smart_money_context", "get_wallet_overview", "get_crypto_holdings",
    "get_crypto_holding_changes", "search_companies", "get_company_info", "get_company_report_text",
    "search_news_advanced", "get_news_by_signal", "get_twitter_user", "get_twitter_tweet_by_id",
    "twitter_websearch",
)


@dataclass(frozen=True)
class Settings:
    supabase_url: str
    supabase_service_role_key: str
    supabase_jwt_secret: str

    azure_endpoint: str
    azure_api_key: str
    llm_model: str
    llm_reasoning_effort: str
    llm_timeout_s: float
    llm_max_completion_tokens: int

    firecrawl_api_key: str

    newsliquid_app_token: str
    newsliquid_api_base: str
    six551_token: str
    newsliquid_wss_url: str

    hedera_network: str
    hedera_account_id: str
    hedera_private_key: str
    hedera_key_type: str
    hedera_topic_id: str

    privy_app_id: str
    privy_app_secret: str
    privy_authorization_key: str
    privy_owner_quorum_id: str

    builder_api_key: str
    builder_secret: str
    builder_passphrase: str
    polygon_rpc_url: str

    trading_env: str
    trading_kill_switch: bool
    max_stake_usd: float
    default_stake_usd: float
    quote_ttl_s: int

    enable_news_wss: bool
    enable_watcher: bool
    watcher_interval_s: float
    enable_simulate: bool

    # Fleet mode: the main Conduence event-dispatcher + orchestrator-worker images run the
    # research and book workers; this API is their control plane.
    worker_mode_raw: str
    event_dispatcher_url: str
    event_dispatcher_auth_token: str
    wake_auth_token: str
    blaxel_workspace: str
    blaxel_gateway_token: str
    zep_api_key: str
    fleet_tool_catalog: tuple[str, ...]

    @property
    def fleet_configured(self) -> bool:
        return bool(self.event_dispatcher_url and self.event_dispatcher_auth_token and self.wake_auth_token)

    @property
    def fleet_mode(self) -> bool:
        """True when the main images run the workers; False runs the in-process harness."""
        if self.worker_mode_raw == "local":
            return False
        if self.worker_mode_raw == "fleet":
            return True
        return self.fleet_configured

    @property
    def zep_ready(self) -> bool:
        return bool(self.zep_api_key)

    @property
    def live_trading(self) -> bool:
        return self.trading_env == "live"

    @property
    def trading_mode(self) -> str:
        return "live" if self.live_trading else "paper"

    @property
    def llm_ready(self) -> bool:
        return bool(self.azure_endpoint and self.azure_api_key)

    @property
    def db_ready(self) -> bool:
        return bool(self.supabase_url and self.supabase_service_role_key)

    @property
    def newsliquid_ready(self) -> bool:
        return bool(self.newsliquid_app_token)

    @property
    def wss_ready(self) -> bool:
        return bool(self.six551_token)

    @property
    def hedera_ready(self) -> bool:
        return bool(self.hedera_account_id and self.hedera_private_key and self.hedera_topic_id)

    @property
    def privy_ready(self) -> bool:
        return bool(self.privy_app_id and self.privy_app_secret and self.privy_authorization_key)

    @property
    def builder_ready(self) -> bool:
        return bool(self.builder_api_key and self.builder_secret and self.builder_passphrase)

    def missing_required(self) -> list[str]:
        required = {
            "SUPABASE_URL": self.supabase_url,
            "SUPABASE_SERVICE_ROLE_KEY": self.supabase_service_role_key,
            "AZURE_AI_FOUNDRY_ENDPOINT": self.azure_endpoint,
            "AZURE_AI_FOUNDRY_API_KEY": self.azure_api_key,
        }
        if self.fleet_mode:
            required.update(
                {
                    "EVENT_DISPATCHER_URL": self.event_dispatcher_url,
                    "EVENT_DISPATCHER_AUTH_TOKEN": self.event_dispatcher_auth_token,
                    "CONDUENCE_WAKE_AUTH_TOKEN": self.wake_auth_token,
                    "ZEP_API_KEY": self.zep_api_key,
                }
            )
        if self.live_trading:
            required.update(
                {
                    "PRIVY_APP_ID": self.privy_app_id,
                    "PRIVY_APP_SECRET": self.privy_app_secret,
                    "PRIVY_AUTHORIZATION_KEY": self.privy_authorization_key,
                    "POLYMARKET_BUILDER_API_KEY": self.builder_api_key,
                    "POLYMARKET_BUILDER_SECRET": self.builder_secret,
                    "POLYMARKET_BUILDER_PASSPHRASE": self.builder_passphrase,
                }
            )
        return [name for name, value in required.items() if not value]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    trading_env = _env("TRADING_ENV", "paper").lower()
    return Settings(
        supabase_url=_env("SUPABASE_URL").rstrip("/"),
        supabase_service_role_key=_env("SUPABASE_SERVICE_ROLE_KEY"),
        supabase_jwt_secret=_env("SUPABASE_JWT_SECRET"),
        azure_endpoint=_env("AZURE_AI_FOUNDRY_ENDPOINT").rstrip("/"),
        azure_api_key=_env("AZURE_AI_FOUNDRY_API_KEY"),
        llm_model=_env("LLM_MODEL", "gpt-6-sol"),
        llm_reasoning_effort=_env("LLM_REASONING_EFFORT", "high").lower(),
        llm_timeout_s=_float("LLM_TIMEOUT_S", 240.0),
        llm_max_completion_tokens=_int("LLM_MAX_COMPLETION_TOKENS", 16000),
        firecrawl_api_key=_env("FIRECRAWL_API_KEY"),
        newsliquid_app_token=_env("NEWSLIQUID_APP_TOKEN"),
        newsliquid_api_base=_env("NEWSLIQUID_API_BASE", "https://ai.6551.io").rstrip("/"),
        six551_token=_env("SIX551_TOKEN"),
        newsliquid_wss_url=_env("NEWSLIQUID_WSS_URL", "wss://ai.6551.io/open/news_wss"),
        hedera_network=_env("HEDERA_NETWORK", "testnet").lower(),
        hedera_account_id=_env("HEDERA_ACCOUNT_ID"),
        hedera_private_key=_env("HEDERA_PRIVATE_KEY"),
        hedera_key_type=_env("HEDERA_KEY_TYPE").lower(),
        hedera_topic_id=_env("HEDERA_TOPIC_ID"),
        privy_app_id=_env("PRIVY_APP_ID"),
        privy_app_secret=_env("PRIVY_APP_SECRET"),
        privy_authorization_key=_env("PRIVY_AUTHORIZATION_KEY"),
        privy_owner_quorum_id=_env("PRIVY_OWNER_QUORUM_ID"),
        builder_api_key=_env("POLYMARKET_BUILDER_API_KEY"),
        builder_secret=_env("POLYMARKET_BUILDER_SECRET"),
        builder_passphrase=_env("POLYMARKET_BUILDER_PASSPHRASE"),
        polygon_rpc_url=_env("POLYGON_RPC_URL", "https://polygon-rpc.com"),
        trading_env="live" if trading_env == "live" else "paper",
        trading_kill_switch=_bool("TRADING_KILL_SWITCH", False),
        max_stake_usd=_float("MAX_STAKE_USD", 50.0),
        default_stake_usd=_float("DEFAULT_STAKE_USD", 10.0),
        quote_ttl_s=_int("QUOTE_TTL_S", 20),
        enable_news_wss=_bool("ENABLE_NEWS_WSS", True),
        enable_watcher=_bool("ENABLE_WATCHER", True),
        watcher_interval_s=_float("WATCHER_INTERVAL_S", 20.0),
        enable_simulate=_bool("ENABLE_SIMULATE", True),
        worker_mode_raw=_env("WORKER_MODE", "auto").lower(),
        event_dispatcher_url=_env("EVENT_DISPATCHER_URL").rstrip("/"),
        event_dispatcher_auth_token=_env("EVENT_DISPATCHER_AUTH_TOKEN") or _env("INGESTION_AUTH_TOKEN"),
        wake_auth_token=_env("CONDUENCE_WAKE_AUTH_TOKEN"),
        blaxel_workspace=_env("BL_WORKSPACE"),
        blaxel_gateway_token=_env("MCP_GATEWAY_TOKEN") or _env("BL_API_KEY"),
        zep_api_key=_env("ZEP_API_KEY"),
        fleet_tool_catalog=tuple(t for t in _env("FLEET_TOOL_CATALOG").replace(" ", "").split(",") if t) or DEFAULT_TOOL_CATALOG,
    )
