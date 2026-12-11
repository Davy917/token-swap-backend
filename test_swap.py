from test_case import QuoteTestCase # 必須最先 import：它會在 import app 之前設定 DATABASE_URL
from app import Pool, PoolReserve, Swap, db
import services
from services import swap, QuoteResult, ConflictError, InvalidInputError, NoResourceError
import unittest
from unittest.mock import patch
import random

INITIAL_STATE = (25000 * 10**6, 10 * 10**18, 1, 0, "t")  # (USDT reserve, ETH reserve, version, swap 數, UTC最後更新時間)
def db_snapshot():
    return (
        PoolReserve.query.filter_by(token="USDT").one().reserve,
        PoolReserve.query.filter_by(token="ETH").one().reserve,
        Pool.query.one().version,
        Swap.query.count(),
        Pool.query.filter_by(token_a="ETH", token_b="USDT").one().last_updated_time
    )

def discard_uncommitted():
    """丟掉 session 裡還沒 commit 的變更，之後的查詢只看得到已提交的資料。
    只用在成功路徑的測試；rollback 相關測試不能用，否則等於測試替 swap() 做了 rollback。"""
    db.session.rollback()

class TestTwoSideInput(QuoteTestCase):
    def test_normal_input(self):
        old_last_updated_time = Pool.query.filter_by(token_a="ETH", token_b="USDT").one().last_updated_time
        swap_res = swap("ETH", "USDT", "1")
        discard_uncommitted()
        p = Pool.query.filter_by(token_a="ETH", token_b="USDT").one()
        self.assertEqual((p.id, p.version, p.token_a, p.token_b), (1, 2, "ETH", "USDT"))
        self.assertNotEqual(p.last_updated_time, old_last_updated_time)
        self.assertTrue(p.last_updated_time.endswith("+00:00"))
        r = PoolReserve.query.filter_by(token="ETH").one()
        self.assertEqual((r.pool_id, r.token, r.reserve), (1, "ETH", 10*(10**18) + 10**18))
        r = PoolReserve.query.filter_by(token="USDT").one()
        self.assertEqual((r.pool_id, r.token, r.reserve), (1, "USDT", 25000*(10**6) - 2272727272))
        s = Swap.query.filter_by(token_in="ETH", token_out="USDT").one()
        self.assertEqual((s.token_in, s.token_out, s.amount_in, s.amount_out),
                            ("ETH", "USDT", 10**18, 2272727272))
        self.assertEqual(
            swap_res,
            QuoteResult(
                pool_id=1,
                version=2,
                token_in="ETH",
                token_out="USDT",
                amount_in=10**18,
                amount_out=2272727272,
                decimals_in=18,
                decimals_out=6,
                reserve_in=10*(10**18) + 10**18,
                reserve_out=25000*(10**6) - 2272727272
            )
        )

    def test_reverse_input(self):
        old_last_updated_time = Pool.query.filter_by(token_a="ETH", token_b="USDT").one().last_updated_time
        swap_res = swap("USDT", "ETH", "1")
        discard_uncommitted()
        p = Pool.query.filter_by(token_a="ETH", token_b="USDT").one()
        self.assertEqual((p.id, p.version, p.token_a, p.token_b), (1, 2, "ETH", "USDT"))
        self.assertNotEqual(p.last_updated_time, old_last_updated_time)
        self.assertTrue(p.last_updated_time.endswith("+00:00"))
        r = PoolReserve.query.filter_by(token="ETH").one()
        self.assertEqual((r.pool_id, r.token, r.reserve), (1, "ETH", 10*(10**18) - 399984000639974))
        r = PoolReserve.query.filter_by(token="USDT").one()
        self.assertEqual((r.pool_id, r.token, r.reserve), (1, "USDT", 25000*(10**6) + 10**6))
        s = Swap.query.filter_by(token_in="USDT", token_out="ETH").one()
        self.assertEqual((s.token_in, s.token_out, s.amount_in, s.amount_out),
                            ("USDT", "ETH", 10**6, 399984000639974))
        self.assertEqual(
            swap_res,
            QuoteResult(
                pool_id=1,
                version=2,
                token_in="USDT",
                token_out="ETH",
                amount_in=10**6,
                amount_out=399984000639974,
                decimals_in=6,
                decimals_out=18,
                reserve_in=25000*(10**6) + 10**6,
                reserve_out=10*(10**18) - 399984000639974
            )
        )

    def test_swap_two_times(self):
        swap_res1 = swap("ETH", "USDT", "1")
        discard_uncommitted()
        swap_res2 = swap("ETH", "USDT", "1")
        discard_uncommitted()
        self.assertEqual(swap_res1.amount_out, 2272727272)
        self.assertEqual(swap_res2.amount_out, 1893939394)
        self.assertEqual(Pool.query.filter_by(token_a='ETH', token_b='USDT').one().version, 3)
        self.assertEqual(Swap.query.count(), 2)

class TestConflictError(QuoteTestCase):
    def test_version_changed_between_quote_and_cas(self):
        real_quote = services.quote  # 先存下真的 quote，避免 patch 之後呼叫到自己
        def quote_then_someone_else_swaps(*args, **kwargs):
            result = real_quote(*args, **kwargs)
            Pool.query.filter_by(id=result.pool_id).update({Pool.version: Pool.version + 1})
            db.session.commit()
            return result
        with patch("services.quote", side_effect=quote_then_someone_else_swaps):
            with self.assertRaises(ConflictError):
                swap("ETH", "USDT", "1")
        self.assertEqual(db_snapshot(), (25000 * 10**6, 10 * 10**18, 2, 0, "t"))

    def test_rollback_after_swap_fail(self):
        class SwapInsertFailed(Exception):
            pass
        def raise_when_add_swap(obj):
            self.assertIsInstance(obj, Swap)
            self.assertEqual(Pool.query.one().version, 2)
            raise SwapInsertFailed("insert swap failed")
        with patch("services.db.session.add", side_effect=raise_when_add_swap) as mock_add:
            with self.assertRaises(SwapInsertFailed):
                swap("ETH", "USDT", "1")
        mock_add.assert_called_once()
        self.assertEqual(db_snapshot(), INITIAL_STATE)

class TestErrorPropagation(QuoteTestCase):
    def test_same_input_token(self):
        with self.assertRaises(InvalidInputError):
            swap("ETH", "ETH", "1")
        self.assertEqual(db_snapshot(), INITIAL_STATE)
    def test_tiny_input_amount(self):
        with self.assertRaises(InvalidInputError):
            swap("ETH", "USDT", "0.000000000000000001")
        self.assertEqual(db_snapshot(), INITIAL_STATE)
    def test_input_not_exist_token(self):
        with self.assertRaises(NoResourceError):
            swap("ETH", "DOGE", "1")
        self.assertEqual(db_snapshot(), INITIAL_STATE)

class TestInvariant(QuoteTestCase):
    def test_k_never_decreases(self):
        rng = random.Random(42)
        k = 25000 * 10**6 * 10 * 10**18
        for i in range(1000):
            token_in, token_out = rng.choice([("ETH", "USDT"), ("USDT", "ETH")])
            amount_in = f"{rng.uniform(0.01, 0.5):.6f}" if token_in == "ETH" else str(rng.randint(25, 1250))
            swap(token_in, token_out, amount_in)
            discard_uncommitted()
            reserve_in = PoolReserve.query.filter_by(token=token_in).one().reserve
            reserve_out = PoolReserve.query.filter_by(token=token_out).one().reserve
            self.assertGreater(reserve_in, 0, f"第{i}次reserve_in等於0")
            self.assertGreater(reserve_out, 0, f"第{i}次reserve_out等於0")
            self.assertGreaterEqual(reserve_in * reserve_out, k, f"第{i}次, {reserve_in} * {reserve_out} < {k}")
            k = reserve_in * reserve_out

        self.assertEqual(Swap.query.count(), 1000)
        self.assertEqual(Pool.query.filter_by(token_a="ETH", token_b="USDT").one().version, 1001)
if __name__ == "__main__":
    unittest.main()