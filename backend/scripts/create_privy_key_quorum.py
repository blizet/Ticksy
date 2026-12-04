"""Create the Privy key quorum that owns every user wallet.

    python -m scripts.create_privy_key_quorum

The quorum holds the public half of PRIVY_AUTHORIZATION_KEY, so this server
can sign for wallets it creates. Put the printed id in backend/.env as
PRIVY_OWNER_QUORUM_ID. (Without one, wallets are owned by the key directly.)
"""
from __future__ import annotations

import sys

from app.config import get_settings
from app.trading.privy import PrivyClient, public_key_b64


def main() -> int:
    s = get_settings()
    if not s.privy_ready:
        print("Set PRIVY_APP_ID, PRIVY_APP_SECRET and PRIVY_AUTHORIZATION_KEY first.", file=sys.stderr)
        return 1
    client = PrivyClient(app_id=s.privy_app_id, app_secret=s.privy_app_secret, authorization_key=s.privy_authorization_key)
    try:
        quorum = client.create_key_quorum(
            public_keys=[public_key_b64(s.privy_authorization_key)], display_name="conduence-mobile-owner"
        )
    finally:
        client.close()
    print(f"PRIVY_OWNER_QUORUM_ID={quorum.get('id')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
