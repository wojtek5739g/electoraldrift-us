"""Model 2: partial pooling of early-day and election-day effects (src/analytics/model2_nc_votes.py)."""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "analytics"))
try:
    import pandas as pd
    import model2_nc_votes as m2
except ImportError as e:      # LightGBM / statsmodels not installed
    raise unittest.SkipTest(str(e)) from e


def effects() -> pd.DataFrame:
    row = lambda scope, model, f, b, se, n: dict(scope=scope, model=model, feature=f, coef=b, se=se, n_rows=n)
    return pd.DataFrame([
        row("early", m2.NOWCAST_MODEL, "precip_10mm", -0.02, 0.02, 1000),
        row("early", m2.NOWCAST_MODEL, "flood_alert", 0.01, 0.03, 1000),
        row("early", m2.ACCIDENT_MODEL, "precip_10mm", 9.0, 0.01, 800),          # must not be used
        row("early", m2.ACCIDENT_MODEL, "accidents_rel_c", -0.005, 0.005, 800),
        row("election_day", m2.ELECTION_DAY_MODEL, "precip_10mm", -0.20, 0.10, 100),
        row("election_day", m2.ELECTION_DAY_NO_HELENE, "precip_10mm", -0.60, 0.40, 80)])


class Pooling(unittest.TestCase):
    def test_known_answer(self):
        # equal variances (0.03^2 + 0.04^2 = 0.05^2): plain average, variance halved
        b, se = m2.pool(-0.02, 0.03, -0.10, 0.05, tau=0.04)
        self.assertAlmostEqual(b, -0.06)
        self.assertAlmostEqual(se, 0.05 / math.sqrt(2))

    def test_limits_of_tau(self):
        same, _ = m2.pool(-0.02, 0.02, -0.20, 0.10, tau=0.0)
        self.assertAlmostEqual(same, (-0.02 / 0.02 ** 2 - 0.20 / 0.10 ** 2) / (1 / 0.02 ** 2 + 1 / 0.10 ** 2))
        self.assertEqual(m2.pool(-0.02, 0.02, -0.20, 0.10, tau=math.inf), (-0.20, 0.10))
        self.assertAlmostEqual(m2.pool(-0.02, 0.02, -0.20, 0.10, tau=1e6)[0], -0.20, places=6)

    def test_pooled_lies_between_and_moves_with_tau(self):
        b = [m2.pool(-0.02, 0.02, -0.20, 0.10, t)[0] for t in m2.TAUS]
        self.assertEqual(b, sorted(b, reverse=True))
        self.assertTrue(all(-0.20 <= x <= -0.02 for x in b))

    def test_effect_table(self):
        t = m2.pooled_effects(effects()).set_index("feature")
        self.assertEqual(set(t.index), {"precip_10mm", "flood_alert", "accidents_rel_c"})
        self.assertAlmostEqual(t.coef.precip_10mm, m2.pool(-0.02, 0.02, -0.20, 0.10)[0])
        # no election-day estimate: early effect, wider error, no weight
        self.assertEqual(t.coef.flood_alert, 0.01)
        self.assertAlmostEqual(t.se.flood_alert, math.hypot(0.03, m2.TAU))
        self.assertEqual(t.weight_election_day.flood_alert, 0)
        self.assertTrue(((t.irr_low < t.irr) & (t.irr < t.irr_high)).all())


if __name__ == "__main__":
    unittest.main()
