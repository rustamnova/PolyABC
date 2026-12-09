"""Offline cap regression tests: no SDK, credentials, network or settings writes."""
import ast
from pathlib import Path
import unittest
from data.experiment_policy import experiment_order_cap, experiment_label


class OrderCapTests(unittest.TestCase):
    def test_legacy_cap_unchanged(self):
        self.assertEqual(experiment_order_cap({}), 3.0)
        self.assertEqual(experiment_order_cap({'max_order_usd': 3}), 3.0)

    def test_explicit_cap_supported_but_not_exceeded(self):
        self.assertEqual(experiment_order_cap({'max_order_usd': 3.5}), 3.5)
        self.assertEqual(experiment_order_cap({'max_order_usd': 100}), 3.5)
        self.assertEqual(experiment_order_cap({'max_order_usd': 2.5}), 2.5)

    def test_bad_config_fails_closed(self):
        for value in [None, True, False, -1, 0, 'bad', float('nan'), float('inf')]:
            with self.subTest(value=value):
                self.assertEqual(experiment_order_cap({'max_order_usd': value}), 0)

    def test_real_cap_keeps_city_and_legacy_constraints(self):
        source = Path('services/real_trader.py').read_text(encoding='utf-8')
        function = next(n for n in ast.parse(source).body
                        if isinstance(n, ast.FunctionDef) and n.name == '_configured_hard_cap')
        namespace = {'get_experiment': lambda: {'enabled': True, 'max_order_usd': 3.5},
                     '_configured_real_bet_range': lambda city: (2, 3.5),
                     'RECOVERY_HARD_CAP': 3.3}
        exec(compile(ast.Module(body=[function], type_ignores=[]), '<offline-cap>', 'exec'), namespace)
        cap = namespace['_configured_hard_cap']
        self.assertEqual(cap('denver'), 3.5)
        namespace['_configured_real_bet_range'] = lambda city: (2, 3)
        self.assertEqual(cap('denver'), 3)
        namespace['get_experiment'] = lambda: None
        self.assertEqual(cap('denver'), 3.3)

    def test_previous_rejection_fits_only_after_explicit_raise(self):
        required = round(5 * .64, 2)
        self.assertEqual(required, 3.2)
        self.assertGreater(required, experiment_order_cap({}))
        self.assertLessEqual(required, experiment_order_cap({'max_order_usd': 3.5}))
        self.assertGreater(round(5 * .71, 2), experiment_order_cap({'max_order_usd': 3.5}))

    def test_label_uses_same_ceiling_and_keeps_other_limits(self):
        profile = {'enabled': True, 'cities': ['denver'], 'max_order_usd': 3.5,
                   'expires_at': '2026-11-14T12:18:28+00:00'}
        label = experiment_label({'real_experiment': profile})
        for expected in ('$3.50', '1 позиция', '12 входов', '16%', '10%', profile['expires_at']):
            self.assertIn(expected, label)


if __name__ == '__main__':
    unittest.main()
