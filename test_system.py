import unittest
from io import BytesIO
from urllib.error import HTTPError
import okx
from unittest.mock import patch
import bot
from strategy import Bar, Trend, HOUR, plan, risk


class System(unittest.TestCase):
    @patch("bot.save")
    @patch("okx.urlopen")
    @patch.dict("os.environ", OKX_KEY="test", OKX_SECRET="test", OKX_PASSPHRASE="test")
    def test_permission_denied(self, send, save):
        state = {}
        send.side_effect = HTTPError("url", 401, "Unauthorized", {}, BytesIO(b'{"code":"50123"}'))
        with self.assertRaisesRegex(bot.EntryBlocked, "50123"):
            bot.submit(state, "BTC-USDT-SWAP", 1, "0.01", "100")
        self.assertTrue(state["paused"])
        self.assertIsNone(state["pending"])
        self.assertEqual(state["last_rejected"]["symbol"], "BTC-USDT-SWAP")

    @patch("bot.snapshot", return_value=(680, []))
    @patch("bot.trade", return_value=[])
    @patch("bot.account")
    @patch("bot.event")
    @patch("bot.save")
    def test_guarded_resume(self, save, event, account, trade, snapshot):
        state = dict(uid="1", paused=True, peak=700, pending=None, position=None)
        self.assertIn("已暂停", bot.entry_status(state))
        save.assert_not_called()
        for key in ("pending", "position", "verify_flat"):
            with self.assertRaises(bot.EntryBlocked):
                bot.entry_status(dict(state, **{key: True}), True)
        with self.assertRaises(bot.EntryBlocked):
            bot.entry_status(dict(state, peak=800), True)
        account.side_effect = [[dict(uid="1",acctLv="2",posMode="net_mode",perm="read_only,trade")],
                               *[[dict(lever="2")]]*3]
        bot.entry_status(state, True)
        self.assertFalse(state["paused"])
        self.assertEqual(state["peak"], 700)
        self.assertFalse(any(call.kwargs.get("post") for call in trade.call_args_list))

    @patch("bot.event")
    @patch("bot.save")
    @patch("bot.trends")
    @patch("bot.instrument")
    @patch("bot.request", return_value=[dict(askPx="100000",bidPx="100000")])
    @patch("bot.account")
    @patch("bot.snapshot")
    @patch("bot.trade")
    def test_roundtrip(self, trade, snapshot, account, request, spec, trends, save, event):
        symbol = "BTC-USDT-SWAP"
        state = dict(peak=680, paused=False, pending=None, position=None, hour=0)
        snapshot.return_value = (680, [])
        account.side_effect = [[dict(lever="2")], [dict(details=[dict(ccy="USDT",availBal="680")])]]
        spec.return_value = dict(tickSz="0.1",lotSz="0.01",minSz="0.01",ctVal="0.01",maxMktSz="100")
        trends.return_value = {symbol: Trend()}
        trends.return_value[symbol].atr = 800
        trade.side_effect = [[], [], [dict(ordId="1")]]
        bot.manual_order(state, ["roundtrip",symbol,"short","minimum",bot.MODE])
        entry = trade.call_args.kwargs
        self.assertEqual(entry["sz"], "0.01")
        self.assertEqual(entry["side"], "sell")
        self.assertIn("attachAlgoOrds",entry)
        fill = dict(state="filled",accFillSz="0.01",avgPx="100000",fee="-0.005")
        stop = dict(instId=symbol,side="buy",slTriggerPx="101600",sz="0.01",slOrdPx="-1")
        trade.side_effect = [[fill],[stop],[dict(ordId="2")],[fill],[],[]]
        bot.cycle(state)
        snapshot.return_value = (680,[dict(instId=symbol,pos="-0.01",mgnMode="isolated",margin="5")])
        bot.cycle(state)
        close = trade.call_args.kwargs
        self.assertTrue(close["reduceOnly"])
        self.assertEqual(close["side"],"buy")
        bot.cycle(state)
        snapshot.return_value = (679.99, [])
        bot.cycle(state)
        self.assertIsNone(state["pending"])
        self.assertIsNone(state["position"])
        self.assertNotIn("verify_flat",state)

    @patch("bot.snapshot", return_value=(680, []))
    @patch("bot.trade")
    def test_manual_guards(self, trade, snapshot):
        state = dict(paused=True,pending=None,position=None)
        command = ["open","BTC-USDT-SWAP","long","strategy",bot.MODE]
        with self.assertRaises(RuntimeError):
            bot.manual_order(state, command)
        state.update(paused=False,position={"symbol":command[1]})
        with self.assertRaises(RuntimeError):
            bot.manual_order(state, command)
        command[0] = "close"
        with self.assertRaises(RuntimeError):
            bot.manual_order(state, command)
        trade.assert_not_called()

    @patch("bot.event")
    @patch("bot.trade", return_value=[dict(state="canceled",accFillSz="0.03",avgPx="1",fee="0")])
    def test_manual_partial_fill(self, trade, event):
        state = dict(pending=dict(stop="99",symbol="BTC",size="0.1",client="test",
                                  manual=dict(action="roundtrip")))
        bot.reconcile(state)
        self.assertTrue(state["paused"])
        self.assertEqual(state["position"]["filled"],0.03)

    @patch("bot.event")
    @patch("bot.save")
    @patch("bot.snapshot", return_value=(680, []))
    @patch("bot.trade")
    def test_missing_order(self, trade, snapshot, save, event):
        trade.side_effect = [RuntimeError("OKX 51603 missing")] * 3 + [[]]
        state = dict(peak=680, pending=dict(symbol="BTC", client="vt1"))
        bot.cycle(state)
        bot.cycle(state)
        with self.assertRaisesRegex(RuntimeError, "51603"):
            bot.cycle(state)
        self.assertTrue(state["paused"])
        self.assertEqual(state["pending"]["client"], "vt1")
        self.assertFalse(any(call.kwargs.get("post") for call in trade.call_args_list))

    @patch("okx.urlopen")
    def test_auth_diagnostics(self, send):
        for body, code in [(b'{"code":"50110","msg":"private-IP"}', "50110"),
                           (b"<html>private-IP</html>", "unknown")]:
            send.side_effect = HTTPError("url", 401, "Unauthorized", {}, BytesIO(body))
            with self.assertRaisesRegex(RuntimeError, "HTTP 401 code=" + code) as caught:
                okx.request("account/config")
            self.assertNotIn("private-IP", str(caught.exception))

    def test_signal_and_exit(self):
        for side in (1, -1):
            trend = Trend()
            for i in range(600):
                trend.update(Bar(i*HOUR, 100, 101, 99, 100))
            self.assertEqual(trend.signal, 0)
            trend.update(Bar(600*HOUR, 100, 104, 96, 100 + side*4))
            self.assertEqual(trend.signal, side)
            trend.update(Bar(601*HOUR, 100, 106, 94, 100 - side*6))
            self.assertEqual(trend.last_exit[side], 601*HOUR)

    def test_risk(self):
        self.assertEqual(risk(625.6,680), 0)
        self.assertEqual(risk(646,680), .0025)
        spec = dict(tickSz="0.1", lotSz="0.01", minSz="0.01", ctVal="0.01", maxMktSz="100")
        self.assertEqual(plan(spec,100000,1,800,680,680), ("0.18","98400"))
        self.assertIsNone(plan(spec,100000,1,800,612,680))

    @patch("bot.save")
    @patch("bot.trade", side_effect=TimeoutError)
    def test_uncertain_order(self, trade, save):
        state = {}
        with self.assertRaises(TimeoutError):
            bot.submit(state, "BTC-USDT-SWAP", 1, "1", "100")
        with self.assertRaises(TimeoutError):
            bot.cycle(state)
        self.assertEqual(trade.call_args.kwargs["clOrdId"], state["pending"]["client"])
        self.assertNotIn("post", trade.call_args.kwargs)

    @patch("bot.event")
    @patch("bot.submit")
    def test_unprotected(self, submit, event):
        state = dict(position=dict(symbol="BTC", side=1, filled=1, stop="90"))
        self.assertFalse(bot.check_position(state,[dict(instId="BTC",mgnMode="isolated",pos="1")],[]))
        self.assertTrue(state["paused"])
        submit.assert_called_once_with(state,"BTC",-1,"1.0")

    @patch("bot.save")
    @patch("bot.event")
    @patch("bot.trade", return_value=[])
    @patch("bot.snapshot", return_value=(620, []))
    def test_pause(self, snapshot, trade, event, save):
        state = dict(pending=None, peak=680, position=None, hour=0, paused=False)
        bot.cycle(state)
        self.assertTrue(state["paused"])
        trade.assert_called_once_with("orders-algo-pending", ordType="conditional")
