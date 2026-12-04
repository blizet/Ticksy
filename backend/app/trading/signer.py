"""A Polymarket SDK signer whose key lives in Privy (ported from Conduence).

The SDK only touches ``address``, ``sign_typed_data(full_message=...)`` and
``sign_message(signable)`` on the Deposit Wallet path. Both signing methods
reduce to: hash locally, have Privy sign the 32-byte digest, normalize to low-s,
and refuse anything that does not recover to the wallet's address.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


class SigningError(Exception):
    pass


def flip_v(v: int) -> int:
    if v not in (27, 28):
        raise SigningError(f"recovery id {v} is not 27 or 28")
    return 55 - v


@dataclass(frozen=True)
class Signed:
    signature: Any  # HexBytes: the SDK does "0x" + signature.hex()


def digest_of(signable: Any) -> bytes:
    from eth_account.messages import _hash_eip191_message

    return _hash_eip191_message(signable)


def digest_of_typed_data(full_message: dict[str, Any]) -> bytes:
    from eth_account.messages import encode_typed_data

    return digest_of(encode_typed_data(full_message=full_message))


def split_signature(raw: str) -> tuple[int, int, int]:
    text = str(raw or "").strip()
    if text[:2].lower() == "0x":
        text = text[2:]
    try:
        data = bytes.fromhex(text)
    except ValueError as exc:
        raise SigningError("non-hex signature") from exc
    if len(data) != 65:
        raise SigningError(f"expected 65 bytes, got {len(data)}")
    r = int.from_bytes(data[:32], "big")
    s = int.from_bytes(data[32:64], "big")
    v = data[64]
    if v in (0, 1):
        v += 27
    if v not in (27, 28):
        raise SigningError(f"unexpected recovery id {v}")
    return r, s, v


class PrivySigner:
    def __init__(self, client: Any, *, wallet_id: str, address: str) -> None:
        from eth_utils.address import to_checksum_address

        self._client = client
        self._wallet_id = str(wallet_id)
        self._address = str(to_checksum_address(address))

    @property
    def address(self) -> str:
        return self._address

    @property
    def wallet_id(self) -> str:
        return self._wallet_id

    def close(self) -> None:
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

    def _sign_digest(self, digest: bytes) -> Signed:
        from eth_account import Account
        from hexbytes import HexBytes

        r, s, v = split_signature(self._client.secp256k1_sign(self._wallet_id, digest))
        # Low-s first: a high-s signature with a flipped v still recovers correctly.
        if s * 2 > SECP256K1_N:
            s, v = SECP256K1_N - s, flip_v(v)
        for candidate in (v, flip_v(v)):
            packed = r.to_bytes(32, "big") + s.to_bytes(32, "big") + bytes([candidate])
            try:
                recovered = Account._recover_hash(digest, signature=packed)
            except Exception:  # noqa: BLE001
                continue
            if str(recovered) == self._address:
                return Signed(HexBytes(packed))
        raise SigningError(f"Privy signature does not recover to {self._address}; refusing to submit")

    def sign_typed_data(self, *, full_message: dict[str, Any]) -> Signed:
        return self._sign_digest(digest_of_typed_data(full_message))

    def sign_message(self, signable: Any) -> Signed:
        return self._sign_digest(digest_of(signable))

    def sign_transaction(self, transaction: Any) -> Any:
        raise SigningError("sign_transaction is the raw-EOA path; a Deposit Wallet never reaches it")
