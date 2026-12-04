"""Create the Hedera topic that agent reasoning is published to.

    python -m scripts.create_hcs_topic

Needs HEDERA_ACCOUNT_ID and HEDERA_PRIVATE_KEY (testnet by default). Put the
printed id in backend/.env as HEDERA_TOPIC_ID.
"""
from __future__ import annotations

import sys

from app.config import get_settings
from app.hedera import create_topic_sync, topic_url


def main() -> int:
    s = get_settings()
    if not (s.hedera_account_id and s.hedera_private_key):
        print("Set HEDERA_ACCOUNT_ID and HEDERA_PRIVATE_KEY in backend/.env first.", file=sys.stderr)
        return 1
    topic_id = create_topic_sync("Conduence agent reasoning (v1)")
    print(f"HEDERA_TOPIC_ID={topic_id}")
    print(f"HashScan: {topic_url(topic_id)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
