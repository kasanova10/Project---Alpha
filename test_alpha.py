import unittest
import alpha

class Tests(unittest.TestCase):
    def setUp(self): self.db=alpha.connect(':memory:'); self.n=1700000000
    def step(self,i,price=1,liq=80000,missing=False):
        t=self.n+i*60
        alpha.process(self.db,[] if missing else [alpha.fixture(t,price,liq)],t)
    def trade(self): return alpha.rows(self.db,'SELECT * FROM trades')[0]
    def open_trade(self):
        self.step(0,liq=60000); self.assertEqual(alpha.rows(self.db,'SELECT * FROM trades'),[])
        self.step(1); self.assertEqual(self.trade()['status'],'pending')
        self.step(2,liq=82000); self.assertEqual(self.trade()['status'],'open')
    def test_target(self):
        self.open_trade(); self.step(3,price=1.7,liq=82000); self.assertEqual(self.trade()['reason'],'target'); self.assertGreater(self.trade()['pnl'],0)
    def test_collapse(self):
        self.open_trade(); self.step(3,liq=500); self.assertEqual(self.trade()['pnl'],-20)
    def test_missing(self):
        self.open_trade(); self.step(63,missing=True); self.assertEqual(self.trade()['status'],'unpriced'); self.assertIsNone(self.trade()['pnl'])
    def test_pending_cancel(self):
        self.step(0,liq=60000); self.step(1); self.step(5,missing=True); self.assertEqual(self.trade()['status'],'cancelled')
    def test_missing_field(self):
        p=alpha.fixture(self.n); del p['volume']; s=alpha.normal(p,self.n); self.assertIn('missing volume',alpha.score(s,None)[1])

if __name__=='__main__': unittest.main()
