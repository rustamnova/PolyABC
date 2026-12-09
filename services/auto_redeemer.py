"""Automatic redemption of resolved Polymarket positions.

The public positions API is the source of truth for eligibility.  Each
condition is redeemed once through the official SDK and gasless relayer.
"""

import asyncio
import json
import os
import time
from pathlib import Path

import aiohttp
from loguru import logger

from config import AUTO_REDEEM_ENABLED, POLY_ADDRESS
from data.polymarket_data_v2 import fetch_positions


_BASE_DIR = Path(__file__).resolve().parent.parent
_WORKER = _BASE_DIR / "scripts" / "auto_redeem_worker.py"
_PYTHON = _BASE_DIR / "redeem_venv" / "bin" / "python"
_STATE_PATH = _BASE_DIR / "data" / "auto_redeem_state.json"
_LOCK = asyncio.Lock()
_PENDING_COOLDOWN_SECONDS = 10 * 60


def _load_state() -> dict:
    try:
        data = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def _save_state(state: dict) -> None:
    _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = _STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temp_path, _STATE_PATH)


async def _fetch_redeemable_positions() -> list[dict]:
    if not POLY_ADDRESS:
        return []
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        positions = await fetch_positions(session, POLY_ADDRESS, status="REDEEMABLE")
    return [
        position
        for position in positions
        if bool(position.get("redeemable"))
        and float(position.get("currentValue", 0) or 0) > 0
        and position.get("conditionId")
    ]


async def _redeem_condition(condition_id: str) -> dict:
    if not _PYTHON.exists():
        raise RuntimeError(
            f"Auto Redeem environment is missing: {_PYTHON}"
        )
    if not _WORKER.exists():
        raise RuntimeError(f"Auto Redeem worker is missing: {_WORKER}")

    process = await asyncio.create_subprocess_exec(
        str(_PYTHON),
        str(_WORKER),
        "--condition-id",
        condition_id,
        cwd=str(_BASE_DIR),
        env=os.environ.copy(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(),
            timeout=240,
        )
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        raise RuntimeError("redemption worker timed out after 240 seconds")

    output = stdout.decode("utf-8", errors="replace").strip()
    error_output = stderr.decode("utf-8", errors="replace").strip()
    if process.returncode != 0:
        detail = error_output[-1000:] or output[-1000:]
        raise RuntimeError(
            f"redemption worker exited {process.returncode}: {detail}"
        )

    try:
        result = json.loads(output.splitlines()[-1])
    except (IndexError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"invalid redemption worker output: {output[-500:]}"
        ) from exc
    if not result.get("ok"):
        raise RuntimeError(f"redemption was not confirmed: {result}")
    return result


async def auto_redeem_positions() -> dict:
    if not AUTO_REDEEM_ENABLED:
        return {
            "enabled": False,
            "checked": 0,
            "redeemed": 0,
            "redeemed_value": 0.0,
            "transactions": [],
            "errors": [],
        }
    if _LOCK.locked():
        return {
            "enabled": True,
            "busy": True,
            "checked": 0,
            "redeemed": 0,
            "redeemed_value": 0.0,
            "transactions": [],
            "errors": [],
        }

    async with _LOCK:
        positions = await _fetch_redeemable_positions()
        grouped: dict[str, list[dict]] = {}
        for position in positions:
            grouped.setdefault(str(position["conditionId"]), []).append(position)

        result = {
            "enabled": True,
            "checked": len(grouped),
            "redeemed": 0,
            "redeemed_value": 0.0,
            "transactions": [],
            "errors": [],
        }
        if not grouped:
            return result

        state = _load_state()
        now = time.time()
        for condition_id, condition_positions in grouped.items():
            value = round(
                sum(
                    float(position.get("currentValue", 0) or 0)
                    for position in condition_positions
                ),
                2,
            )
            title = str(condition_positions[0].get("title") or condition_id)
            previous = state.get(condition_id, {})
            if (
                previous.get("status") == "pending"
                and now - float(previous.get("attempted_at", 0) or 0)
                < _PENDING_COOLDOWN_SECONDS
            ):
                logger.warning(
                    f"Auto Redeem: {condition_id} is still in cooldown"
                )
                continue

            state[condition_id] = {
                "status": "pending",
                "attempted_at": now,
                "title": title,
                "value": value,
            }
            _save_state(state)

            try:
                logger.info(
                    f"Auto Redeem: submitting {title[:80]} "
                    f"condition={condition_id} value=${value:.2f}"
                )
                transaction = await _redeem_condition(condition_id)
                state[condition_id] = {
                    **state[condition_id],
                    "status": "confirmed",
                    "confirmed_at": time.time(),
                    "transaction_hash": transaction.get("transaction_hash"),
                    "transaction_id": transaction.get("transaction_id"),
                }
                result["redeemed"] += 1
                result["redeemed_value"] = round(
                    result["redeemed_value"] + value,
                    2,
                )
                result["transactions"].append(
                    {
                        **transaction,
                        "title": title,
                        "value": value,
                    }
                )
                logger.info(
                    f"Auto Redeem confirmed: condition={condition_id} "
                    f"value=${value:.2f} "
                    f"tx={transaction.get('transaction_hash')}"
                )
            except Exception as exc:
                state[condition_id] = {
                    **state[condition_id],
                    "status": "failed",
                    "failed_at": time.time(),
                    "error": str(exc)[:1000],
                }
                result["errors"].append(
                    {
                        "condition_id": condition_id,
                        "title": title,
                        "error": str(exc),
                    }
                )
                logger.exception(
                    f"Auto Redeem failed: condition={condition_id}: {exc}"
                )
            finally:
                _save_state(state)

        return result
