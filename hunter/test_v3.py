import unittest
from unittest.mock import patch

import markets
from markets import Bar, BTC
from feed import Feed
from research import Lab, connect, write, transition
from v3 import replay, stats, rolling, summary


CODE="LAB-USDT-SWAP"


def frame(t):
    flat=Bar(t,100,100.5,99.5,100,2000)
    b=flat if t<115 else Bar(t,100,109,99,108,15000)
    if t>=120:
        b=Bar(t,108,109,107,108,3000)
    if t==122:
        b=Bar(t,108,109,103,104,3000)
    return {BTC:(flat,{}),CODE:(b,{"oi":100+t,"funding":.0001,"imbalance":.5})}


class Research(unittest.TestCase):
    def setUp(self):
        self.db=connect(":memory:")
        self.addCleanup(self.db.close)

    def run_until(self,n):
        lab=Lab(self.db)
        for t in range(n):
            f=frame(t)
            for c,(b,m) in f.items():
                write(self.db,c,b,m)
            lab.step(t,f,2)
        lab.checkpoint()
        return lab

    def test_no_lookahead_and_restart(self):
        first=self.run_until(121)
        self.assertIn("A",first.s["pending"])
        self.assertNotIn("A",first.s["positions"])
        again=Lab(self.db)
        again.step(121,frame(121),2)
        self.assertEqual(again.s["positions"]["A"]["entry"],108)
        self.assertIn("E",again.s["positions"])
        again.step(122,frame(122),2)
        self.assertEqual(stats(self.db)[0]["n"],1)
        self.assertLess(stats(self.db)[0]["net"],0)
        self.assertNotIn("A",again.s["positions"])

    def test_replay_and_metrics(self):
        self.run_until(135)
        out=connect(":memory:")
        self.addCleanup(out.close)
        replay(self.db,out,0,135)
        self.assertEqual(stats(self.db),stats(out))
        self.assertEqual(summary(out)["forward"][0]["n"],1)
        self.assertEqual(summary(out)["last"]["coverage"],2)
        self.assertIsNone(next(rolling(out,0,135,50))["selected"])

    def test_late_block(self):
        lab=self.run_until(119)
        lab.step(119,frame(119),2,70)
        self.assertFalse(lab.s["pending"])
        self.assertEqual(len(lab.s["watch"]),1)

    def test_gap_freeze(self):
        lab=self.run_until(122)
        lab.step(123,frame(123),2)
        self.assertIn("A",lab.s["paused"])
        self.assertFalse(lab.s["positions"])

    def test_retest_then_failure(self):
        lab=self.run_until(120)
        s=lab.s["states"][CODE]
        transition(s,120,Bar(120,102,103,100,101,100),None)
        self.assertTrue(s["touched"])
        self.assertEqual(transition(s,121,Bar(121,101,104,100,103,100),None)[1],["B"])
        self.assertEqual(transition(s,122,Bar(122,102,104,97,98,100),None)[1],["D"])
        self.assertFalse(transition(s,123,Bar(123,102,104,97,98,100),None)[1])

    def test_feed(self):
        f=Feed()
        f.values[CODE]=1
        def push(ch,row):
            f.message(dict(arg=dict(channel=ch,instId=CODE),data=[row]))
        push("candle1m",["60000","10","10","10","10","1","1","10","0"])
        self.assertFalse(f.frames)
        push("candle1m",["60000","10","10","10","10","1","1","10","1"])
        push("trades",dict(ts=60100,sz="1",px="10",side="buy"))
        push("books5",dict(ts=119000,bids=[["9","12"]],asks=[["10","12"]]))
        b,m,seconds=f.take([CODE],1)[CODE]
        self.assertEqual(m["depth"],108)
        self.assertEqual(m["imbalance"],1)
        self.assertEqual(seconds[60][4],10)

    @patch("markets.time.sleep")
    def test_missing_repair(self,_):
        row=["60000","10","10","10","10","1","1","10","1"]
        with patch("markets.public",side_effect=[[],[],[row]]):
            self.assertEqual(markets.position_bars(CODE,0,2)[0].minute,1)
        with patch("markets.public",return_value=[]):
            with self.assertRaises(ValueError):
                markets.position_bars(CODE,0,2)

