import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from data.polymarket_data_v2 import DataAPIError, fetch_positions, fetch_trades


def position(**kwargs):
    return dict(token_id="token", condition_id="condition", current_size=5,
                current_value=2.5, current_price=.5, avg_price=.4,
                unrealized_pnl=.5, realized_pnl=9, redeemable=False, **kwargs)


def page(rows, cursor=None):
    return {"data": rows, "pagination": {"next_cursor": cursor, "has_more": cursor is not None}}


class Response:
    def __init__(self, payload, status=200, headers=None):
        self.payload, self.status, self.headers = payload, status, headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self.payload


class Session:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class DataV2Tests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_cursor_pagination_even_empty_page(self):
        session = Session(Response(page([position()], "a")), Response(page([], "b")),
                          Response(page([{**position(), "token_id": "other"}])))
        result = await fetch_positions(session, "wallet")
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["currentValue"], 2.5)
        self.assertEqual(result[0]["cashPnl"], .5)
        self.assertNotIn("realizedPnl", result[0])
        for url, kwargs in session.calls:
            self.assertTrue(url.endswith("/v2/positions"))
            self.assertNotIn("offset", kwargs["params"])
            self.assertEqual(kwargs["params"]["status"], "OPEN")
        self.assertEqual(session.calls[-1][1]["params"]["cursor"], "b")

    async def test_repeated_cursor_and_duplicate_position_fail(self):
        for responses in [
            [Response(page([], "a")), Response(page([], "a"))],
            [Response(page([position()], "a")), Response(page([position()]))],
        ]:
            with self.assertRaises(DataAPIError):
                await fetch_positions(Session(*responses), "wallet")

    async def test_missing_and_invalid_risk_values_fail(self):
        for field in ["current_value", "current_size", "unrealized_pnl"]:
            for value in [None, "bad", float("nan"), float("inf"), True]:
                with self.subTest(field=field, value=value), self.assertRaises(DataAPIError):
                    await fetch_positions(Session(Response(page([{**position(), field: value}]))), "wallet")
        with self.assertRaises(DataAPIError):
            await fetch_positions(Session(Response(page([{**position(), "current_value": -1}]))), "wallet")

    async def test_no_partial_result_on_second_page_failure(self):
        session = Session(Response(page([position()], "a")), Response({}, 410))
        with self.assertRaisesRegex(DataAPIError, "HTTP 410"):
            await fetch_positions(session, "wallet")
        self.assertEqual(len(session.calls), 2)

    async def test_retry_after_and_service_failure(self):
        session = Session(Response({}, 429, {"Retry-After": "2"}),
                          Response({}, 503), Response(page([])))
        with patch("data.polymarket_data_v2.asyncio.sleep", new_callable=AsyncMock) as sleep:
            self.assertEqual(await fetch_positions(session, "wallet"), [])
            self.assertEqual(sleep.await_count, 2)
            self.assertEqual(sleep.await_args_list[0].args, (2,))

    async def test_long_cooldown_does_not_retry_early(self):
        session = Session(Response({}, 429, {"Retry-After": "120"}))
        with self.assertRaises(DataAPIError):
            await fetch_positions(session, "wallet")
        self.assertEqual(len(session.calls), 1)

    async def test_invalid_envelope_and_missing_pagination(self):
        for payload in [[], {}, {"data": []}, {"data": [], "pagination": {}},
                        {"data": [], "pagination": {"next_cursor": None, "has_more": True}}]:
            with self.subTest(payload=payload), self.assertRaises(DataAPIError):
                await fetch_positions(Session(Response(payload)), "wallet")

    async def test_closed_and_redeemable_filters(self):
        for status in ["CLOSED", "REDEEMABLE"]:
            session = Session(Response(page([position()])))
            await fetch_positions(session, "wallet", status=status)
            self.assertEqual(session.calls[0][1]["params"]["status"], status)

    async def test_trade_mapping(self):
        session = Session(Response(page([dict(token_id="token", side="BUY", size="5",
                    price="0.5", timestamp=123, transaction_hash="hash")])))
        row = (await fetch_trades(session, "wallet"))[0]
        self.assertEqual(row["asset"], "token")
        self.assertEqual(row["size"] * row["price"], 2.5)
        self.assertEqual(row["transactionHash"], "hash")

    async def test_empty_wallet_not_broad_query(self):
        session = Session()
        with self.assertRaises(DataAPIError):
            await fetch_positions(session, "")
        self.assertEqual(session.calls, [])


if __name__ == "__main__":
    unittest.main()
