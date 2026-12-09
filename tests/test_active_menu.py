"""Disabled entry points must not be advertised by either role's menu."""
import unittest

from bot.keyboards import main_menu_kb, admin_main_menu_kb, real_settings_kb


class ActiveMenuTests(unittest.TestCase):
    def test_user_menu_only_has_active_entry_points(self):
        menu = main_menu_kb()
        self.assertEqual([b.text for row in menu.keyboard for b in row],
                         ['💰 Реальный', '🤖 AI-анализ'])
        self.assertTrue(menu.resize_keyboard)

    def test_admin_menu_adds_management_only(self):
        menu = admin_main_menu_kb()
        self.assertEqual([b.text for row in menu.keyboard for b in row],
                         ['💰 Реальный', '🤖 AI-анализ', '🛠 Управление'])
        self.assertTrue(all(menu.keyboard))

    def test_real_toggle_remains_available_in_both_states(self):
        for enabled in (False, True):
            menu = real_settings_kb(enabled=enabled, budget=20, bet_min=1, bet_max=3)
            callbacks = [b.callback_data for row in menu.inline_keyboard for b in row]
            self.assertIn('real_cfg:toggle', callbacks)
            self.assertIn('back:real_portfolio', callbacks)


if __name__ == '__main__':
    unittest.main()
