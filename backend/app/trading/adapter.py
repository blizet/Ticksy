"""The only module that imports polymarket-client trading callables.

``polymarket-client==0.5.0`` has no signer parameter: ``AsyncSecureClient._create``
calls ``Account.from_key(private_key)``. We swap ``Account`` in that one module
for a dispatcher that hands back a registered ``PrivySigner`` for an opaque
handle and falls through to the real ``from_key`` for anything else (ported
from Conduence's ``polymarket_adapter``).
"""
from __future__ import annotations

import dataclasses
import logging
import uuid
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any

from app.config import get_settings

logger = logging.getLogger(__name__)

_SIGNERS: dict[str, Any] = {}
_SEAM_INSTALLED = False


def _seam_target_exists() -> bool:
    from polymarket.clients.async_secure import AsyncSecureClient

    create = getattr(AsyncSecureClient._create, "__func__", AsyncSecureClient._create)
    return "Account" in create.__code__.co_names


def install_signer_seam() -> None:
    global _SEAM_INSTALLED
    if _SEAM_INSTALLED:
        return
    from polymarket.clients import async_secure

    if not _seam_target_exists():
        raise RuntimeError("polymarket-client changed: the external-signer seam no longer applies")
    real_account = async_secure.Account

    class _SignerDispatchingAccount:
        @staticmethod
        def from_key(key: Any) -> Any:
            signer = _SIGNERS.get(key) if isinstance(key, str) else None
            return signer if signer is not None else real_account.from_key(key)

        def __getattr__(self, name: str) -> Any:  # pragma: no cover - passthrough
            return getattr(real_account, name)

    async_secure.Account = _SignerDispatchingAccount()
    _SEAM_INSTALLED = True


def sdk_environment() -> Any:
    """PRODUCTION with the Polygon RPC from POLYGON_RPC_URL.

    The SDK default (polygon.drpc.org free tier) rejects the 15-call approval
    batch that Deposit Wallet setup sends.
    """
    from polymarket._internal.environment import get_environment_config, with_environment_config
    from polymarket.environments import PRODUCTION

    config = get_environment_config(PRODUCTION)
    url = get_settings().polygon_rpc_url
    if not url or url == config.rpc_url:
        return PRODUCTION
    return with_environment_config(PRODUCTION, config=dataclasses.replace(config, rpc_url=url))


def builder_api_key() -> Any:
    from polymarket.auth import BuilderApiKey

    s = get_settings()
    if not s.builder_ready:
        raise RuntimeError("Polymarket Builder API key is not configured")
    return BuilderApiKey(key=s.builder_api_key, secret=s.builder_secret, passphrase=s.builder_passphrase)


def shares_str(value: float) -> str:
    return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_DOWN))


def usd_str(value: float) -> str:
    return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_DOWN))


def price_str(value: float, tick: float = 0.001) -> str:
    places = max(2, len(str(Decimal(str(tick))).split(".")[-1]))
    return str(Decimal(str(value)).quantize(Decimal(1).scaleb(-places)))


@dataclass
class OrderResult:
    ok: bool
    order_id: str | None = None
    status: str = ""
    filled_shares: float = 0.0
    avg_price: float | None = None
    error_code: str | None = None
    message: str = ""


def _result(response: Any, side: str) -> OrderResult:
    if not getattr(response, "ok", False):
        return OrderResult(
            ok=False, error_code=str(getattr(response, "code", "unknown")), message=str(getattr(response, "message", ""))
        )
    status = str(response.status)
    making = float(response.making_amount or 0)
    taking = float(response.taking_amount or 0)
    matched = status == "matched" or bool(response.trade_ids)
    filled, avg = 0.0, None
    if matched and making > 0 and taking > 0:
        # BUY: we give dollars (making), receive shares (taking). SELL: the reverse.
        filled, notional = (taking, making) if side == "BUY" else (making, taking)
        avg = notional / filled
    return OrderResult(ok=True, order_id=str(response.order_id), status=status, filled_shares=filled, avg_price=avg)


def venue_refusal(exc: BaseException) -> str | None:
    """A reason when the venue refused outright (nothing exists to reconcile)."""
    from polymarket.errors import (
        InsufficientAllowanceError,
        InsufficientLiquidityError,
        RequestRejectedError,
        UserInputError,
    )

    reason = str(exc) or type(exc).__name__
    if isinstance(exc, (UserInputError, InsufficientAllowanceError, InsufficientLiquidityError)):
        return reason
    if isinstance(exc, RequestRejectedError) and exc.status in {400, 403, 422} and "duplicat" not in reason.lower():
        return reason
    return None


class TradingClient:
    """An authenticated Deposit Wallet session for one user."""

    def __init__(self, secure: Any, signer: Any) -> None:
        self._secure = secure
        self._signer = signer

    @classmethod
    async def create(cls, signer: Any) -> TradingClient:
        from polymarket import AsyncSecureClient

        install_signer_seam()
        handle = f"conduence-signer:{uuid.uuid4().hex}"
        _SIGNERS[handle] = signer
        try:
            secure = await AsyncSecureClient.create(
                private_key=handle, wallet=None, api_key=builder_api_key(), environment=sdk_environment()
            )
            await secure.__aenter__()
            return cls(secure, signer)
        except BaseException:
            close = getattr(signer, "close", None)
            if callable(close):
                close()
            raise
        finally:
            _SIGNERS.pop(handle, None)

    @property
    def wallet_address(self) -> str:
        return str(self._secure.wallet)

    async def setup_trading_approvals(self) -> str:
        """Deploys the Deposit Wallet if needed and approves pUSD/CTF for both exchanges (gasless)."""
        handle = await self._secure.setup_trading_approvals()
        wait = getattr(handle, "wait", None)
        if callable(wait):
            try:
                await wait()
            except TypeError:
                pass
        return self.wallet_address

    async def buy_market(self, *, token_id: str, amount_usd: float, max_price: float, tick: float) -> OrderResult:
        response = await self._secure.place_market_order(
            token_id=token_id,
            side="BUY",
            amount=usd_str(amount_usd),
            max_price=price_str(max_price, tick),
            order_type="FAK",
        )
        return _result(response, "BUY")

    async def buy_limit(self, *, token_id: str, price: float, shares: float, tick: float) -> OrderResult:
        response = await self._secure.place_limit_order(
            token_id=token_id, price=price_str(price, tick), size=shares_str(shares), side="BUY"
        )
        return _result(response, "BUY")

    async def sell_limit(self, *, token_id: str, price: float, shares: float, tick: float) -> OrderResult:
        response = await self._secure.place_limit_order(
            token_id=token_id, price=price_str(price, tick), size=shares_str(shares), side="SELL"
        )
        return _result(response, "SELL")

    async def sell_market(self, *, token_id: str, shares: float, min_price: float | None = None, tick: float = 0.01) -> OrderResult:
        kwargs: dict[str, Any] = {"token_id": token_id, "side": "SELL", "shares": shares_str(shares), "order_type": "FAK"}
        if min_price:
            kwargs["min_price"] = price_str(min_price, tick)
        response = await self._secure.place_market_order(**kwargs)
        return _result(response, "SELL")

    async def order(self, order_id: str) -> dict[str, Any]:
        order = await self._secure.get_order(order_id=order_id)
        return {
            "status": str(order.status).lower(),
            "size_matched": float(order.size_matched or 0),
            "original_size": float(order.original_size or 0),
            "price": float(order.price or 0),
        }

    async def cancel(self, order_id: str) -> None:
        await self._secure.cancel_order(order_id=order_id)

    async def redeem(self, condition_id: str) -> str:
        handle = await self._secure.redeem_positions(condition_id=condition_id)
        outcome = await handle.wait()
        return str(getattr(outcome, "transaction_hash", "") or "")

    async def aclose(self) -> None:
        try:
            await self._secure.__aexit__(None, None, None)
        finally:
            close = getattr(self._signer, "close", None)
            if callable(close):
                close()
