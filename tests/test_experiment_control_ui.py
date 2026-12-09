import copy
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from data.experiment_control import updated,revision

BASE={'real_experiment':{'enabled':True,'started_at':'2026-10-15T12:00:00+00:00','expires_at':'2026-11-14T12:00:00+00:00'},'real_max_bet_usd':3.5,'real_enabled':True}

class Pure(unittest.TestCase):
    def test_only_flag(self):
        result=updated(BASE,False,revision(BASE))
        result['real_experiment']['enabled']=True
        self.assertEqual(result,BASE)
        self.assertTrue(BASE['real_experiment']['enabled'])
    def test_stale(self):
        with self.assertRaises(ValueError): updated(BASE,False,'bad')
    def test_missing_profile(self):
        with self.assertRaises(ValueError): updated({},False,revision({}))
    def test_enable_no_extension(self):
        off=updated(BASE,False,revision(BASE))
        self.assertEqual(updated(off,True,revision(off)),BASE)

class UI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config=types.ModuleType('config');config.ADMIN_IDS=[123]
        settings=types.ModuleType('data.bot_settings')
        settings.get_bot_settings=Mock(return_value=copy.deepcopy(BASE))
        settings.save_bot_settings=Mock()
        self.settings=settings
        with patch.dict(sys.modules,{'config':config,'data.bot_settings':settings}):
            spec=importlib.util.spec_from_file_location('ui_test',ROOT/'bot/handlers/experiment_settings.py')
            self.ui=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.ui)
        self.cb=Mock();self.cb.from_user.id=123
        self.cb.answer=AsyncMock();self.cb.message.edit_text=AsyncMock()
    async def test_unauthorized_cannot_write(self):
        self.cb.from_user.id=456;self.cb.data='exp:apply:0:'+revision(BASE)
        await self.ui.experiment_callback(self.cb)
        self.settings.save_bot_settings.assert_not_called()
    async def test_view_and_ask_no_write(self):
        for action in ['exp:view','exp:ask:0']:
            self.cb.data=action;await self.ui.experiment_callback(self.cb)
        self.settings.save_bot_settings.assert_not_called()
        self.assertIn('Подтвердите',self.cb.message.edit_text.call_args.args[0])
    async def test_stale_no_write(self):
        self.cb.data='exp:apply:0:old'
        await self.ui.experiment_callback(self.cb)
        self.settings.save_bot_settings.assert_not_called()
    async def test_mocked_confirmation_only_flag(self):
        self.cb.data='exp:apply:0:'+revision(BASE)
        await self.ui.experiment_callback(self.cb)
        result=self.settings.save_bot_settings.call_args.args[0]
        expected=copy.deepcopy(BASE);expected['real_experiment']['enabled']=False
        self.assertEqual(result,expected)

if __name__=='__main__': unittest.main()
