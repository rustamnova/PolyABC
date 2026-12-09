import json
import os
import tempfile
import unittest

from data import bot_settings


class RealCitySlotSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(self.path, "w") as f:
            json.dump(
                {
                    "real_strategy_city": "london",
                    "real_max_open_positions": 1,
                    "real_paused_cities": ["paris", "moscow"],
                },
                f,
            )
        self.original_path = bot_settings._FILE
        bot_settings._FILE = self.path

    def tearDown(self) -> None:
        bot_settings._FILE = self.original_path
        os.remove(self.path)

    def test_primary_second_slot_is_off_by_default(self) -> None:
        self.assertEqual(bot_settings.get_real_city_position_limit("London"), 1)
        self.assertFalse(bot_settings.get_real_primary_second_position_enabled())

    def test_primary_second_slot_raises_city_and_global_capacity(self) -> None:
        bot_settings.set_real_primary_second_position_enabled(True)

        self.assertEqual(bot_settings.get_real_city_position_limit("london"), 2)
        self.assertEqual(bot_settings.get_real_max_open_positions(), 2)

    def test_enabling_secondary_city_unpauses_it_and_reserves_capacity(self) -> None:
        bot_settings.set_real_secondary_city("paris")
        bot_settings.set_real_secondary_city_enabled(True)
        bot_settings.set_real_primary_second_position_enabled(True)

        self.assertEqual(bot_settings.get_real_allowed_cities(), ["london", "paris"])
        self.assertEqual(bot_settings.get_real_city_position_limit("paris"), 1)
        self.assertNotIn("paris", bot_settings.get_real_paused_cities())
        self.assertEqual(bot_settings.get_real_max_open_positions(), 3)

    def test_denver_can_be_selected_as_secondary_city(self) -> None:
        bot_settings.set_real_secondary_city("denver")
        bot_settings.set_real_secondary_city_enabled(True)

        self.assertEqual(bot_settings.get_real_allowed_cities(), ["london", "denver"])
        self.assertEqual(bot_settings.get_real_city_position_limit("denver"), 1)

    def test_changing_secondary_city_disables_trading_until_reenabled(self) -> None:
        bot_settings.set_real_secondary_city("paris")
        bot_settings.set_real_secondary_city_enabled(True)
        bot_settings.set_real_secondary_city("moscow")

        self.assertEqual(bot_settings.get_real_secondary_city(), "moscow")
        self.assertFalse(bot_settings.get_real_secondary_city_enabled())
        self.assertEqual(bot_settings.get_real_city_position_limit("moscow"), 0)

    def test_primary_city_cannot_be_selected_as_secondary(self) -> None:
        with self.assertRaises(ValueError):
            bot_settings.set_real_secondary_city("london")


if __name__ == "__main__":
    unittest.main()
