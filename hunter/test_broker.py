import os
import unittest
from unittest.mock import patch
import broker
import engine


class Exchange(unittest.TestCase):
    def setUp(self):
        self.db=engine.connect(":memory:",680)
        self.addCleanup(self.db.close)
        env=dict(OKX_KEY="test",OKX_SECRET="test",OKX_PASSPHRASE="test",
                 HUNTER_SYMBOLS="SOL",HUNTER_MAX_USDT="20",LIVE_CONFIRM="")
        for mock in (patch.dict(os.environ,env),patch.object(broker.okx,"MODE","demo"),
                     patch.object(broker.okx,"account",return_value=[
                         dict(uid="2",mainUid="1",acctLv="2",posMode="net_mode",perm="read_only,trade")])):
            mock.start()
            self.addCleanup(mock.stop)
        self.trade=patch.object(broker.okx,"trade").start()
        self.addCleanup(patch.stopall)
        self.b=broker.Broker(self.db,"demo")
        self.pos=dict(code="SOL-USDT-SWAP",side=1,size="1",stop="98",opened=1,checked=1,trail=98,distance=2)

    def test_main_account_uid(self):
        broker.okx.account.return_value[0]["mainUid"]="2"
        self.assertEqual(broker.Broker(self.db,"demo").account_type,"主账户")
        with patch.dict(os.environ,HUNTER_UID="9"):
            with self.assertLogs(level="WARNING"):
                self.assertEqual(broker.Broker(self.db,"demo").s["uid"],"2")
        self.trade.assert_not_called()

    def test_account_change_blocked(self):
        self.b.save()
        broker.okx.account.return_value[0]["uid"]="1"
        with self.assertRaisesRegex(RuntimeError,"账本"):
            broker.Broker(self.db,"demo")

    def test_live_lock(self):
        with patch.object(broker.okx,"MODE","live"):
            with self.assertRaisesRegex(RuntimeError,"未解锁"):
                broker.Broker(self.db,"live")

    def test_cap(self):
        spec=dict(tickSz=".1",lotSz=".1",ctVal=".1",minSz=".1",maxMktSz="100")
        self.assertEqual(broker.plan(spec,100,1,1,680,680,20),("2.0","98"))
        self.assertIsNone(broker.plan(spec,100,1,1,680,680,.5))
        self.assertEqual(broker.plan(spec,100,-1,1,680,680,20)[1],"102")

    def test_timeout_restart(self):
        self.trade.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.b.send(self.pos,True)
        args=self.trade.call_args.kwargs
        self.assertEqual(args["attachAlgoOrds"][0]["slTriggerPx"],"98")
        b=broker.Broker(self.db,"demo")
        with self.assertRaises(RuntimeError):
            b.send(self.pos,True)
        self.trade.assert_called_once()
        self.trade.side_effect=None
        self.trade.return_value=[dict(instId=self.pos["code"],clOrdId=args["clOrdId"],state="filled",
                                      accFillSz="1",avgPx="100",fee="-.01")]
        b.reconcile()
        self.assertNotIn("post",self.trade.call_args.kwargs)
        self.assertEqual(b.s["pos"]["entry"],"100")
        self.assertIsNone(b.s["pending"])

    def test_unprotected_reduce_only(self):
        self.pos["cid"]="abc"
        self.b.s["pos"]=self.pos
        self.b.snapshot=lambda: ([dict(instId=self.pos["code"],pos="1",mgnMode="isolated")],[],[])
        self.trade.return_value=[dict(sCode="0",ordId="123")]
        self.assertFalse(self.b.manage())
        self.assertTrue(self.trade.call_args.kwargs["reduceOnly"])
        self.assertEqual(self.trade.call_args.kwargs["side"],"sell")
        self.assertTrue(self.b.s["paused"])

    def test_unknown_position(self):
        self.b.snapshot=lambda: ([{}],[],[])
        with self.assertRaises(RuntimeError):
            self.b.manage()
        self.trade.assert_not_called()

    def test_all(self):
        with patch.dict(os.environ,HUNTER_SYMBOLS=" all "):
            b=broker.Broker(self.db,"demo")
        b.snapshot=lambda: ([],[],[])
        b.balance=lambda:(680,680)
        spec=dict(instCategory="1",ruleType="normal",tickSz=".1",lotSz=".1",ctVal=".1",minSz=".1",maxMktSz="100")
        self.trade.return_value=[dict(sCode="0",ordId="123")]
        broker.okx.account.side_effect=[[dict(instId=c+"-USDT-SWAP",mgnMode="isolated",lever=l)]
                                       for c,l in [("ETH","5"),("WET","2")]]
        items=[dict(code=c,venue=v,entry_signal=True,minute=99,side=1,price=100,atr=1)
               for c,v in [("A-USDT-SWAP","alpha"),("B-USD-SWAP","swap"),
                           ("ETH-USDT-SWAP","swap"),("WET-USDT-SWAP","swap")]]
        with patch("time.time",return_value=6001), patch.object(broker.okx,"instrument",return_value=spec) as api:
            with patch("builtins.print"):
                b.check()
            api.assert_not_called()
            with self.assertLogs(level="WARNING"):
                b.enter(items,100,lambda _:100)
            self.assertEqual(api.call_count,2)
        self.trade.assert_called_once()
        self.assertEqual(self.trade.call_args.kwargs["instId"],"WET-USDT-SWAP")

    def test_mixed_all(self):
        with patch.dict(os.environ,HUNTER_SYMBOLS="ALL,ETH"), self.assertRaisesRegex(RuntimeError,"HUNTER_SYMBOLS"):
            broker.Broker(self.db,"demo")

    def test_signal(self):
        self.b.leverage=lambda code:2
        self.b.spec=lambda code:dict(tickSz=".1",lotSz=".1",ctVal=".1",minSz=".1",maxMktSz="100")
        self.b.snapshot=lambda: ([],[],[])
        self.b.balance=lambda:(680,680)
        self.trade.return_value=[dict(sCode="0",ordId="123")]
        with patch("time.time",return_value=6001):
            for code in ("BTC-USDT-SWAP","SOL-USDT-SWAP","SOL-USDT-SWAP"):
                self.b.enter([dict(code=code,venue="swap",entry_signal=True,minute=99,side=1,price=100,atr=1)],
                             100,lambda _:100)
        self.trade.assert_called_once()
        self.assertEqual(self.trade.call_args.kwargs["instId"],"SOL-USDT-SWAP")

    def auto_broker(self):
        with patch.dict(os.environ,HUNTER_AUTO_LEVERAGE="1",HUNTER_SYMBOLS="ALL"):
            b=broker.Broker(self.db,"demo")
        b.spec=lambda _:dict(tickSz=".1",lotSz=".1",ctVal=".1",minSz=".1",maxMktSz="100")
        b.snapshot=lambda:([],[],[])
        b.other_algos=lambda _:False
        b.balance=lambda:(680,680)
        self.trade.return_value=[dict(sCode="0",ordId="123")]
        broker.okx.account.reset_mock()
        return b

    @staticmethod
    def lev(value,code="SOL-USDT-SWAP"):
        return [dict(instId=code,mgnMode="isolated",posSide="net",lever=value)]

    @patch("time.time",return_value=6001)
    def test_auto_confirm(self,_):
        b=self.auto_broker()
        broker.okx.account.side_effect=[self.lev("10"),self.lev("2"),self.lev("2")]
        item=dict(code="SOL-USDT-SWAP",venue="swap",entry_signal=True,minute=99,side=1,price=100,atr=1)
        b.enter([item],100,lambda _:100)
        self.assertEqual(broker.okx.account.call_count,3)
        broker.okx.account.assert_any_call("set-leverage",post=True,instId=item["code"],mgnMode="isolated",lever="2")
        self.trade.assert_called_once()

    @patch("time.time",return_value=6001)
    def test_auto_failure_next(self,_):
        b=self.auto_broker()
        broker.okx.account.side_effect=[self.lev("5"),[],self.lev("5"),self.lev("2","ETH-USDT-SWAP")]
        items=[dict(code=c+"-USDT-SWAP",venue="swap",entry_signal=True,minute=99,side=1,price=100,atr=1)
               for c in ("SOL","ETH")]
        b.enter(items,100,lambda _:100)
        self.trade.assert_called_once()
        self.assertEqual(self.trade.call_args.kwargs["instId"],"ETH-USDT-SWAP")
        self.assertEqual(broker.okx.account.call_count,4)
        self.assertIn("未确认",self.db.execute("SELECT body FROM messages ORDER BY id").fetchone()[0])

    @patch("time.time",return_value=6001)
    def test_auto_blockers(self,_):
        b=self.auto_broker()
        broker.okx.account.return_value=self.lev("5")
        b.snapshot=lambda:([],[{}],[])
        self.assertFalse(b.prepare_leverage("SOL-USDT-SWAP",100))
        b.snapshot=lambda:([],[],[])
        self.assertFalse(b.prepare_leverage("SOL-USDT-SWAP",99))
        self.assertTrue(all(c.args[0]=="leverage-info" for c in broker.okx.account.call_args_list))
        self.trade.assert_not_called()

    def test_check_no_write(self):
        b=self.auto_broker()
        b.codes={"SOL-USDT-SWAP"}
        broker.okx.account.return_value=self.lev("5")
        with patch("builtins.print"):
            b.check()
        broker.okx.account.assert_called_once_with("leverage-info",instId="SOL-USDT-SWAP",mgnMode="isolated")

    def test_pending_trigger(self):
        b=self.auto_broker()
        del b.other_algos
        self.trade.side_effect=[[],[dict(algoId="1")]]
        broker.okx.account.return_value=self.lev("10")
        self.assertFalse(b.prepare_leverage("SOL-USDT-SWAP",100))
        self.assertEqual(self.trade.call_args.kwargs["ordType"],"trigger")
        self.assertEqual(broker.okx.account.call_count,1)

