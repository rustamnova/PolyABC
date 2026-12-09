import ast
import copy
import importlib.util
import math
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from data.equity_floor import configured, validate, updated, minimum_live_equity, KEY
from data.experiment_control import revision

BASE = {'real_experiment': {'enabled': False}, 'real_max_bet_usd': 3.5,
        'real_max_active_risk_pct': 20, 'real_enabled': True}


class Pure(unittest.TestCase):
    def test_default_unchanged(self):
        self.assertEqual(configured(BASE), 20)

    def test_valid_bounds_and_cents(self):
        for value in (1, 5, 16.97, 20, 1000):
            self.assertEqual(validate(value), value)

    def test_invalid_rejected(self):
        for value in (0, -1, 0.99, 1000.01, 1.001, True, False, None, 'NaN', 'Infinity', 'bad'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate(value)

    def test_only_threshold_changed(self):
        before = copy.deepcopy(BASE)
        result = updated(BASE, 1500, revision(BASE))
        self.assertEqual(result, {**BASE, KEY: 15.0})
        self.assertEqual(BASE, before)

    def test_stale_and_repeated_confirmation(self):
        new = updated(BASE, 1500, revision(BASE))
        with self.assertRaises(ValueError): updated(new, 1500, revision(BASE))
        with self.assertRaises(ValueError): updated(BASE, 2000, revision(BASE))

    def test_runtime_and_experiment(self):
        with patch('data.equity_floor.load_settings', return_value={KEY: 15}):
            self.assertEqual(minimum_live_equity(), 15)
            self.assertEqual(minimum_live_equity({'enabled': True}), 5)

    def test_corrupt_runtime_fails_closed(self):
        with patch('data.equity_floor.load_settings', side_effect=ValueError):
            self.assertTrue(math.isinf(minimum_live_equity()))

    def test_both_trade_gates_use_getter(self):
        tree = ast.parse((ROOT / 'services/real_trader.py').read_text(encoding='utf-8'))
        for name in ('_real_equity_guard', 'open_real_trades_batch'):
            fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
            assignments = [n for n in ast.walk(fn) if isinstance(n, ast.Assign)
                           and any(isinstance(t, ast.Name) and t.id == 'min_equity' for t in n.targets)]
            self.assertEqual(len(assignments), 1)
            self.assertEqual(assignments[0].value.func.id, 'minimum_live_equity')


class UI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config = types.ModuleType('config'); config.ADMIN_IDS = [123]
        settings = types.ModuleType('data.bot_settings')
        settings.save_bot_settings = Mock()
        self.save = settings.save_bot_settings
        with patch.dict(sys.modules, {'config': config, 'data.bot_settings': settings}):
            spec = importlib.util.spec_from_file_location('floor_ui_test', ROOT / 'bot/handlers/equity_floor_settings.py')
            self.ui = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.ui)
        self.ui.load_settings = Mock(return_value=copy.deepcopy(BASE))
        self.cb = Mock(); self.cb.from_user.id = 123
        self.cb.answer = AsyncMock(); self.cb.message.edit_text = AsyncMock()

    async def test_no_admin_no_read_or_write(self):
        self.cb.from_user.id = 456; self.cb.data = 'eqf:apply:1500:' + revision(BASE)
        await self.ui.equity_floor_callback(self.cb)
        self.ui.load_settings.assert_not_called(); self.save.assert_not_called()

    async def test_view_draft_confirmation_do_not_write(self):
        for action in ('eqf:view', 'eqf:edit:1500:' + revision(BASE), 'eqf:ask:1500:' + revision(BASE)):
            self.cb.data = action
            await self.ui.equity_floor_callback(self.cb)
        self.save.assert_not_called()
        self.assertIn('ослабляет защиту', self.cb.message.edit_text.call_args.args[0])

    async def test_stale_malformed_invalid_do_not_write(self):
        for action in ('eqf:apply:1500:old', 'eqf:apply:0:' + revision(BASE),
                       'eqf:apply:NaN:' + revision(BASE), 'eqf:unknown'):
            self.cb.data = action; await self.ui.equity_floor_callback(self.cb)
        self.save.assert_not_called()

    async def test_confirmation_mocked_save_only_key(self):
        self.cb.data = 'eqf:apply:1500:' + revision(BASE)
        await self.ui.equity_floor_callback(self.cb)
        self.save.assert_called_once_with({**BASE, KEY: 15.0})

    async def test_corrupt_settings_no_write(self):
        self.ui.load_settings.side_effect = ValueError('bad settings')
        self.cb.data = 'eqf:view'; await self.ui.equity_floor_callback(self.cb)
        self.save.assert_not_called()

    async def test_render_bounds_and_callback_size(self):
        for cents in (100, 1697, 2000, 100000):
            text, kb = self.ui.screen(BASE, cents)
            self.assertIn('Обычный режим', text)
            for row in kb.inline_keyboard:
                for b in row: self.assertLessEqual(len(b.callback_data.encode()), 64)
        text, _ = self.ui.screen({**BASE, 'real_experiment': {'enabled': True}})
        self.assertIn('отдельный порог $5.00', text)


if __name__ == '__main__':
    unittest.main()
