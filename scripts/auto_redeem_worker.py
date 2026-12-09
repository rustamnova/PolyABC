#!/usr/bin/env python3
"""Execute one confirmed, gasless Polymarket redemption.

This worker runs in a separate virtual environment so the official unified
Polymarket SDK cannot disturb the trading bot's pinned CLOB dependencies.
"""

import argparse
import asyncio
import json
import os

from dotenv import load_dotenv
from polymarket import AsyncSecureClient, RelayerApiKey


async def redeem(condition_id: str) -> dict:
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

    required = (
        "POLY_PRIVATE_KEY",
        "POLY_ADDRESS",
        "RELAYER_API_KEY",
        "RELAYER_API_KEY_ADDRESS",
    )
    missing = [name for name in required if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"missing required settings: {', '.join(missing)}")

    client = await AsyncSecureClient.create(
        private_key=os.environ["POLY_PRIVATE_KEY"],
        wallet=os.environ["POLY_ADDRESS"],
        api_key=RelayerApiKey(
            key=os.environ["RELAYER_API_KEY"],
            address=os.environ["RELAYER_API_KEY_ADDRESS"],
        ),
    )
    try:
        transaction = await client.redeem_positions(
            condition_id=condition_id,
            metadata="PolyABC automatic redemption",
        )
        outcome = await transaction.wait()
        return {
            "ok": True,
            "condition_id": condition_id,
            "transaction_hash": str(
                getattr(outcome, "transaction_hash", "") or ""
            ),
            "transaction_id": str(
                getattr(outcome, "transaction_id", "") or ""
            ),
        }
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--condition-id", required=True)
    args = parser.parse_args()
    result = asyncio.run(redeem(args.condition_id))
    print(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
