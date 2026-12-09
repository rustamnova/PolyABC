import asyncio
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

spec=importlib.util.spec_from_file_location('gate',Path(__file__).resolve().parents[1]/'services/report_change_gate.py')
gate=importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)

class GateTest(unittest.IsolatedAsyncioTestCase):
    def test_cents(self):
        self.assertEqual(gate.cents('16.973883'),1697)
        self.assertEqual(gate.cents('16.975'),1698)
    def test_signature_and_intraday(self):
        a={'signature':'same'}
        self.assertFalse(gate.changed(a,a))
        self.assertTrue(gate.changed(a,a,True))
        self.assertTrue(gate.changed(a,{'signature':'new'}))
    async def test_suppress_and_success(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(gate,'STATE',Path(folder)):
            bot=AsyncMock()
            current={'signature':'s','ts':'2026-11-30T14:00:00+00:00'}
            with patch.object(gate,'snapshot',AsyncMock(return_value=(current,False))):
                await gate.send_if_changed(bot,1,'report',channel='wallet')
                await gate.send_if_changed(bot,1,'report',channel='wallet')
            self.assertEqual(bot.send_message.await_count,1)
    async def test_failed_send_no_checkpoint(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(gate,'STATE',Path(folder)):
            bot=AsyncMock(); bot.send_message.side_effect=RuntimeError('test')
            with patch.object(gate,'snapshot',AsyncMock(return_value=({'signature':'s','ts':'t'},False))):
                with self.assertRaises(RuntimeError):
                    await gate.send_if_changed(bot,1,'r',channel='brief')
            self.assertFalse(gate.state_path('brief',1).exists())
    async def test_unknown_not_silent(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(gate,'STATE',Path(folder)):
            bot=AsyncMock()
            with patch.object(gate,'snapshot',AsyncMock(side_effect=ValueError('stale'))):
                await gate.send_if_changed(bot,1,'r',channel='observer')
            self.assertEqual(bot.send_message.await_count,1)
            self.assertFalse(gate.state_path('observer',1).exists())

if __name__=='__main__': unittest.main()
