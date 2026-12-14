import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory
import os

import engine
import hunter
import markets
from markets import Bar, Market

M = Market("TEST-USDT-SWAP","TEST","swap",2e6)
BASE = [Bar(t,100,100.5,99.5,100,2000) for t in range(120)]
MOVE = BASE[:-5]+[Bar(t,100,109,99,108,15000) for t in range(115,120)]


class Hunter(unittest.TestCase):
    def setUp(self):
        self.db = engine.connect(":memory:",680)
        self.addCleanup(self.db.close)
        self.signal = engine.score(M,MOVE,BASE)

    def test_filters(self):
        self.assertTrue(self.signal["entry_signal"])
        self.assertIsNone(engine.score(M,BASE,BASE))
        fall = BASE[:-5]+[Bar(t,100,101,91,92,15000) for t in range(115,120)]
        self.assertTrue(engine.score(M,fall,BASE)["entry_signal"])
        self.assertFalse(engine.score(Market("A","A","alpha",2e6),fall,BASE)["entry_signal"])

    def test_fallback(self):
        with patch.object(markets,"spots",side_effect=TimeoutError), patch.object(markets,"swaps",return_value=[M]):
            pool, errors = markets.pool(132)
            self.assertEqual(pool,[M])
            self.assertTrue(errors)

    def test_restart_stop(self):
        with TemporaryDirectory() as folder:
            path = os.path.join(folder,"test.db")
            db = engine.connect(path,680)
            with db:
                engine.enter(db,self.signal,120,108)
            db.close()
            db = engine.connect(path,680)
            try:
                engine.advance(db,[Bar(120,100,110,90,108,100)])
                self.assertIsNotNone(engine.current(db))
                engine.advance(db,[Bar(121,108,109,105,107,100)])
                self.assertIsNone(engine.current(db))
                self.assertAlmostEqual(db.execute("SELECT cash FROM wallet").fetchone()[0],676.6)
            finally:
                db.close()

    def test_gap_and_pause(self):
        engine.enter(self.db,self.signal,120,108,680)
        with self.assertRaises(ValueError):
            engine.advance(self.db,[Bar(300,108,108,108,108,1)])
        engine.advance(self.db,[Bar(120,108,108,90,90,10)])
        self.assertEqual(self.db.execute("SELECT paused FROM wallet").fetchone()[0],1)

    def test_scan_once_and_followup(self):
        with patch.object(markets,"candles",side_effect=lambda c,e: MOVE if c==M.code else BASE), \
             patch.object(hunter,"quote",return_value=108), patch("time.time",return_value=7201):
            for _ in range(2):
                hunter.scan(self.db,[M],120,0)
        for table in ("signals","trades","scans"):
            self.assertEqual(self.db.execute("SELECT count(*) FROM "+table).fetchone()[0],1)
        engine.observe(self.db,M.code,[Bar(t,108,111,107,110,1) for t in range(120,840)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM outcomes").fetchone()[0],6)

    def test_stale_price(self):
        for price in (float("nan"),0,112):
            engine.enter(self.db,self.signal,120,price)
            self.assertIsNone(engine.current(self.db))

