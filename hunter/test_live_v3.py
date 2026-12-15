import json
import os
import time
import unittest
from unittest.mock import patch,Mock
import engine
import broker
import live_v3
import research
import v3
from test_v3 import frame,CODE


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.db=research.connect(":memory:")
        self.addCleanup(self.db.close)
        self.lab=research.Lab(self.db,("A","F"))
        self.cfg=dict(OKX_KEY="x",OKX_SECRET="y",OKX_PASSPHRASE="z",HUNTER_MODE="live",
                      V3_MODELS="A,F",HUNTER_SYMBOLS="ALL",HUNTER_MAX_USDT="20",HUNTER_AUTO_LEVERAGE="0",
                      LIVE_CONFIRM="ENABLE_REAL_ORDERS")
        self.account=dict(uid="1",mainUid="1",acctLv="2",posMode="net_mode",perm="trade")

    def generate(self,lag=2,repair=False):
        for t in range(120):
            f=frame(t)
            f[CODE][1].update(depth=2000,spread=.001,repair=repair)
            self.lab.step(t,f,2,lag)
        self.lab.checkpoint()
        return self.lab.candidates

    def test_live_no_paper(self):
        items=self.generate()
        self.assertEqual(len(items),2)
        self.assertFalse(self.lab.s["pending"])
        self.assertFalse(self.lab.s["positions"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM trials").fetchone()[0],0)
        self.assertEqual(live_v3.selected(items,("F","A"),20)[0]["model"],"F")
        items[0]["side"]=-1
        self.assertFalse(live_v3.selected(items,("F","A"),20))

    def test_late(self):
        self.assertFalse(self.generate(61))

    def test_repaired(self):
        self.assertFalse(self.generate(repair=True))

    def test_live_page(self):
        html=v3.dashboard_page(True).decode()
        self.assertIn("OKX 实盘",html)
        self.assertNotIn("无真实下单",html)
        self.assertIn("无真实下单",v3.dashboard_page(False).decode())

    def test_lock(self):
        with patch.dict(os.environ,dict(self.cfg,LIVE_CONFIRM="")),patch.object(broker.okx,"MODE","live"):
            with self.assertRaisesRegex(RuntimeError,"未解锁"):
                broker.Broker(self.db,"live")
        with patch.dict(os.environ,dict(self.cfg,V3_MODELS="")):
            with self.assertRaises(SystemExit):
                live_v3.settings()

    def test_busy_or_expired(self):
        b=Mock()
        b.s=dict(pending=None,pos=None,paused=False)
        items=self.generate()
        live_v3.dispatch(b,("A",),False,119,items)
        with patch("time.time",return_value=7300):
            live_v3.dispatch(b,("A",),True,119,items)
        b.enter.assert_not_called()

    def test_broker_end_to_end(self):
        items=self.generate()
        self.db.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,body TEXT,sent INTEGER DEFAULT 0)")
        with patch.dict(os.environ,self.cfg),patch.object(broker.okx,"MODE","live"), \
             patch.object(broker.okx,"account",return_value=[self.account]), \
             patch.object(broker.okx,"trade") as trade,patch("time.time",return_value=7203), \
             patch.object(live_v3,"quote",return_value=108):
            b=broker.Broker(self.db,"live")
            b.spec=lambda _:dict(tickSz=".1",lotSz=".01",ctVal=".1",minSz=".01",maxMktSz="100")
            b.leverage=lambda _:2
            b.balance=lambda:(680,680)
            b.snapshot=lambda:([],[],[])
            trade.return_value=[dict(sCode="0",ordId="123")]
            live_v3.dispatch(b,("A","F"),True,119,items)
            self.assertTrue(trade.call_args.kwargs["post"])
            self.assertIn("attachAlgoOrds",trade.call_args.kwargs)
            first=b.s["pending"]
            live_v3.dispatch(b,("A","F"),True,119,items)
            trade.assert_called_once()
            trade.return_value=[dict(instId=CODE,ordId="123",side="buy",clOrdId=first["cid"],state="filled",
                                     accFillSz=first["pos"]["size"],avgPx="108",fee="-.01")]
            b.reconcile()
            summary=v3.summary(self.db,True)
            self.assertEqual(summary["live"]["fills"][0]["model"],"A")
            self.assertEqual(summary["live"]["position"]["entry"],"108")
            self.assertNotIn("uid",summary["live"])
            self.assertNotIn("models",summary)

