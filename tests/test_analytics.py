"""Offline functional tests of the Milestone 3 analytical module.

Every test runs on a small synthetic data set with a known answer (no downloads, no database, no cloud):
  A1-A3   Model 1 (county baseline): definitions, centring, evaluation of states and electoral votes
  A4-A7   Model 2 (NC early voting): deviance, calibrated metrics, no target leakage, planted effect
  A8-A12  Nowcast: calibration to Model 1, national swing, weather direction, ecological regression,
          batch version (src/analytics/nowcast.py) = serving version (app/backend/nowcast_service.py)
  A13     Serving API (FastAPI): valid scenario, input validation, database unavailable
  U1      NC voter history: election-day methods only, parties merged, only counts written
  U2-U3   Gold layer on Spark: MEDSL rules, ACS release without look-ahead (skipped if PySpark is missing)

Run from the repository root:  python -m unittest tests.test_analytics -v
"""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
for sub in ("src/acquisition", "src/analytics", "src/batch", "app/backend"):
    sys.path.insert(0, str(ROOT / sub))

import common  # noqa: E402
import model1_county_swing as m1  # noqa: E402
import model2_nc_votes as m2  # noqa: E402
import nowcast as nc  # noqa: E402

try:
    import nowcast_service as ns  # noqa: E402
    from fastapi.testclient import TestClient  # noqa: E402
    import main as api  # noqa: E402
    HAVE_API = True
except ImportError:          # psycopg / fastapi not installed
    HAVE_API = False

try:
    import pyspark  # noqa: F401,E402
    import build_gold  # noqa: E402
    HAVE_SPARK = True
except ImportError:
    HAVE_SPARK = False

FIPS = ["37001", "37003", "37005"]
PARTIES3 = ["DEM", "REP", "UNA"]


# ============================================================================ synthetic nowcast inputs
def nowcast_baseline() -> nc.Baseline:
    """Three NC counties; county 37003 has Republican-leaning election-day voters."""
    c = pd.DataFrame({
        "name": ["Alamance", "Alexander", "Alleghany"],
        "dem": [40000, 6000, 3000], "rep": [45000, 14000, 4500], "other": [1000, 200, 100],
        "margin_pred_nat0": [-0.06, -0.40, -0.20],            # Model 1, D - R, national swing 0
        "precipitation_sum": [0.0, 2.0, 0.0], "wind_gusts_10m_max": [20.0, 25.0, 30.0],
        "temperature_2m_max": [18.0, 16.0, 15.0],
        "warning_any": [0.0, 0.0, 0.0], "advisory_any": [0.0, 1.0, 0.0],
        "flood_alert": [0.0, 0.0, 0.0], "wind_alert": [0.0, 0.0, 0.0]}, index=pd.Index(FIPS, name="county_fips"))
    c["total"] = c.dem + c.rep + c.other
    c["two_party_base"] = c.dem + c.rep
    c["other_share"] = c.other / c.total
    early = pd.DataFrame([[30000, 30000, 20000], [3000, 6000, 4000], [2000, 2500, 1500]], index=c.index,
                         columns=PARTIES3, dtype=float)
    eday = pd.DataFrame([[4000, 6000, 5000], [500, 3000, 1000], [300, 900, 500]], index=c.index,
                        columns=PARTIES3, dtype=float)
    eff = pd.DataFrame({"coef": np.log([0.977, 1.017, 1.04, 1.022, 0.998, 1.009, 1.094, 0.995]),
                        "se": [0.019, 0.006, 0.011, 0.031, 0.016, 0.026, 0.044, 0.005]},
                       index=["precip_10mm", "gust_10kmh", "temp_10c", "warning_any", "advisory_any",
                              "flood_alert", "wind_alert", "accidents_rel_c"])
    eff["irr"] = np.exp(eff.coef)
    support = pd.Series([0.97, 0.03, 0.49], index=PARTIES3)
    return nc.Baseline(c, early, eday, eff, support)


def serving_data(b: nc.Baseline) -> dict:
    """The same inputs in the shape nowcast_service._fetch() returns from PostgreSQL."""
    c = b.counties
    parties = sorted(b.support.index)
    return {"meta": {"generated_at": "test"}, "fips": list(c.index), "names": list(c.name), "parties": parties,
            "dem": c.dem.to_numpy(float), "rep": c.rep.to_numpy(float), "other": c.other.to_numpy(float),
            "margin_model1": c.margin_pred_nat0.to_numpy(float), "two_party": c.two_party_base.to_numpy(float),
            "other_share": c.other_share.to_numpy(float),
            "base": {k: c[k].to_numpy(float) for k in nc.CONDITIONS},
            "base_logit": nc.logit(b.support[parties].to_numpy()), "support": b.support.to_dict(),
            "early": b.early[parties].to_numpy(float), "eday": b.eday[parties].to_numpy(float),
            "effects": {f: {"model": "test", "coef": r.coef, "se": r.se, "irr": r.irr, "irr_low": None,
                            "irr_high": None, "p_value": None} for f, r in b.effects.iterrows()}}


# ============================================================================ Model 1
class Model1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write_gold(self) -> Path:
        rng = np.random.default_rng(1)
        rows = []
        for year in (2016, 2020, 2024):
            for i in range(40):
                lag1 = rng.uniform(-0.6, 0.4)
                swing = {2016: -0.10, 2020: 0.02, 2024: -0.04}[year] + rng.normal(0, 0.03)
                rows.append({"county_fips": f"{37001 + 2 * i:05d}", "year": year, "state_po": "NC",
                             "margin_lag1": lag1, "margin": lag1 + swing, "swing": swing,
                             "swing_lag1": rng.normal(0, 0.05), "log_votes_lag1": rng.uniform(8, 13),
                             "turnout_change": rng.normal(0.05, 0.05)})
        gold = Path(self.tmp.name)
        pd.DataFrame(rows).to_csv(gold / "model1_county.csv", index=False)
        return gold

    def test_a1_relative_swing_definition(self):
        """A1: relative swing = swing - vote-weighted national swing; its weighted mean is 0 in every year."""
        with patch.object(m1, "GOLD", self.write_gold()):
            df = m1.load()
        for year, g in df.groupby("year"):
            self.assertAlmostEqual(np.average(g.rel_swing, weights=g.w), 0.0, places=12)
            self.assertAlmostEqual(g.nat_swing.iloc[0], np.average(g.swing, weights=np.exp(g.log_votes_lag1)), places=12)
        self.assertTrue(np.allclose(df.rel_swing, df.swing - df.nat_swing))

    def test_a2_center_and_weighted_error(self):
        """A2: centring removes the vote-weighted mean; the weighted MAE uses the vote weights."""
        w = pd.Series([1.0, 3.0])
        p = m1.center(np.array([0.02, 0.06]), w)
        self.assertAlmostEqual(np.average(p, weights=w), 0.0, places=12)
        self.assertAlmostEqual(m1.wmae([0.0, 0.0], [0.01, 0.03], w), 100 * (0.01 * 1 + 0.03 * 3) / 4, places=10)

    def test_a3_state_and_electoral_vote_evaluation(self):
        """A3: a perfect prediction calls every county and state; flipping a swing state loses its votes."""
        t = pd.DataFrame({"state_po": ["PA", "PA", "CA", "CA"], "margin_lag1": [0.05, -0.20, 0.30, 0.10],
                          "rel_swing": [0.01, -0.01, 0.02, -0.02], "log_votes_lag1": np.log([100, 100, 50, 50]),
                          "turnout_change": [0.0, 0.0, 0.0, 0.0]})
        t["w"] = np.exp(t.log_votes_lag1)
        nat = -0.03
        t["margin"] = t.margin_lag1 + nat + t.rel_swing
        r = m1.evaluate(t, t.rel_swing.to_numpy(), nat, "perfect")
        self.assertEqual((r["counties_called_pct"], r["states_called"], r["states_total"]), (100.0, 2, 2))
        self.assertAlmostEqual(r["mae_margin_pp"], 0.0, places=10)
        self.assertEqual(r["swing_state_ev_correct"], 19)            # Pennsylvania called correctly
        wrong = m1.evaluate(t, t.rel_swing.to_numpy() + np.array([0.2, 0.2, 0, 0]), nat, "PA flipped")
        self.assertEqual((wrong["states_called"], wrong["swing_state_ev_correct"]), (1, 0))


# ============================================================================ Model 2
def model2_panel(effect_10mm: float = -0.10, seed: int = 7) -> pd.DataFrame:
    """County x day x party panel with a planted rain effect (log scale, per 10 mm)."""
    rng = np.random.default_rng(seed)
    rows = []
    for election in (2016, 2020):
        dates = pd.date_range(f"{election}-10-15", periods=15).strftime("%Y-%m-%d")
        day_eff = dict(zip(dates, rng.normal(0, 0.3, len(dates))))
        for i in range(40):
            county = f"{37001 + 2 * i:05d}"
            size = rng.uniform(3, 7)
            for date in dates:
                rain = rng.choice([0.0, 0.0, 0.0, 5.0, 15.0, 30.0])
                for p, share in zip(m2.PARTIES, (0.35, 0.35, 0.28, 0.02)):
                    mu = np.exp(size + np.log(share) + day_eff[date] + effect_10mm * rain / 10)
                    rows.append({"election": election, "county_fips": county, "date": date, "party": p,
                                 "one_stop_open": 1, "n_ballots": rng.poisson(mu), "n_in_person": 0,
                                 "precipitation_sum": rain, "wind_gusts_10m_max": rng.uniform(10, 50),
                                 "temperature_2m_max": rng.uniform(10, 25), "n_warnings": 0, "n_advisories": 0,
                                 "flood_alert": 0, "wind_alert": 0, "accidents_rel": 1.0, "has_accident_data": 1})
    return pd.DataFrame(rows)


class Model2Tests(unittest.TestCase):
    def test_a4_poisson_deviance(self):
        """A4: deviance is 0 for a perfect prediction, positive otherwise, and defined for zero counts."""
        y = np.array([0.0, 3.0, 10.0])
        self.assertAlmostEqual(m2.poisson_deviance(y, y + 1e-12), 0.0, places=6)
        self.assertGreater(m2.poisson_deviance(y, np.array([1.0, 3.0, 10.0])), 0.0)
        self.assertTrue(np.isfinite(m2.poisson_deviance(np.zeros(3), np.ones(3))))

    def test_a5_calibrated_metrics(self):
        """A5: calibration rescales predictions to the actual statewide total; the raw total error is reported."""
        d = pd.DataFrame({"date": ["d1", "d1", "d2", "d2"], "county_fips": ["a", "b", "a", "b"],
                          "n_ballots": [10000, 20000, 15000, 15000], "pred": [20000, 40000, 30000, 30000]})
        r = m2.metrics(d, "pred")
        self.assertAlmostEqual(r["statewide_total_error_pct"], 100.0)
        self.assertAlmostEqual(r["cal_mae"], 0.0)                 # prediction = 2 x actual everywhere
        self.assertAlmostEqual(r["cal_county_total_mape_pct"], 0.0)

    def test_a6_no_target_leakage_in_scale(self):
        """A6: the county x party scale is computed from the training elections only."""
        train = pd.DataFrame({"county_fips": ["a", "a"], "party": ["DEM", "DEM"], "n_ballots": [10, 30]})
        test = pd.DataFrame({"county_fips": ["a"], "party": ["DEM"], "n_ballots": [1000]})
        _, t1 = m2.add_scale(train, test)
        _, t2 = m2.add_scale(train, test.assign(n_ballots=999999))
        self.assertAlmostEqual(t1.log_scale.iloc[0], np.log(20 + 0.1))
        self.assertEqual(t1.log_scale.iloc[0], t2.log_scale.iloc[0])

    def test_a7_glm_recovers_planted_rain_effect(self):
        """A7: the effect model recovers a known rain effect (log -0.10 per 10 mm): right sign, significant,
        within 15% of the planted value. The county x party mean used as offset includes the rainy days,
        so the estimate is slightly attenuated towards zero (about -0.094 on this panel)."""
        eff = pd.DataFrame(m2.early_effects(model2_panel(-0.10)))
        r = eff[(eff.model == "weather (2016-2024)") & (eff.feature == "precip_10mm")].iloc[0]
        print(f"planted coef -0.100, estimated {r.coef:.4f} (IRR 95% CI {r.irr_low:.3f}-{r.irr_high:.3f})")
        self.assertLess(r.irr_high, 1.0)                          # significant and negative
        self.assertAlmostEqual(r.coef, -0.10, delta=0.015)
        g = eff[(eff.model == "weather (2016-2024)") & (eff.feature == "gust_10kmh")].iloc[0]
        self.assertLess(g.irr_low, 1.0)                           # no planted wind effect: interval covers 1
        self.assertGreater(g.irr_high, 1.0)


# ============================================================================ nowcast
class NowcastTests(unittest.TestCase):
    def setUp(self):
        self.b = nowcast_baseline()

    def test_a8_base_weather_reproduces_model1(self):
        """A8: at the base election day's weather every county margin equals the Model 1 margin."""
        out, summary = nc.nowcast(self.b)
        self.assertTrue(np.allclose(out.margin_pp, out.margin_pp_model1, atol=0.01))
        self.assertTrue(np.allclose(out.election_day_multiplier, 1.0))
        self.assertEqual(summary["inputs"]["weather"], "base election day")

    def test_a9_national_swing_moves_every_county(self):
        """A9: a national swing of +2 pp (towards the Republicans) moves every county margin by +2 pp."""
        base, _ = nc.nowcast(self.b)
        moved, _ = nc.nowcast(self.b, swing_pp=2.0)
        self.assertTrue(np.allclose(moved.margin_pp - base.margin_pp, 2.0, atol=0.02))

    def test_a10_rain_acts_through_election_day_voters(self):
        """A10: rain scales election-day ballots by exp(coef * mm / 10) and, where election-day voters lean
        Republican, moves the margin towards the Democrats; early ballots do not change."""
        base, _ = nc.nowcast(self.b)
        rain, _ = nc.nowcast(self.b, rain_mm=25.0)
        expected = np.exp(self.b.effects.loc["precip_10mm", "coef"] * 2.5)
        self.assertTrue(np.allclose(rain.election_day_multiplier, expected, atol=1e-4))
        self.assertTrue((rain.early_ballots == base.early_ballots).all())
        i = FIPS.index("37003")
        self.assertLess(rain.margin_pp[i], base.margin_pp[i])     # R-leaning election day -> towards D
        self.assertTrue(((rain.margin_pp_low <= rain.margin_pp + 1e-9) & (rain.margin_pp <= rain.margin_pp_high + 1e-9)).all())

    def test_a11_ecological_regression(self):
        """A11: the party -> candidate regression recovers known support and respects its bounds."""
        rng = np.random.default_rng(3)
        true = np.array([0.90, 0.08, 0.50])
        w = pd.DataFrame(rng.dirichlet([4, 4, 3], size=100) * 1000, columns=PARTIES3)
        share = (w.div(w.sum(axis=1), axis=0) * true).sum(axis=1)
        c = pd.DataFrame({"dem": share * 1e4, "rep": (1 - share) * 1e4})
        c["two_party_base"] = c.dem + c.rep
        self.assertTrue(np.allclose(nc.fit_support(c, w).to_numpy(), true, atol=1e-3))
        extreme = nc.fit_support(c.assign(dem=c.two_party_base, rep=0.0), w)
        self.assertTrue(((extreme >= nc.SUPPORT_BOUNDS[0] - 1e-9) & (extreme <= nc.SUPPORT_BOUNDS[1] + 1e-9)).all())

    @unittest.skipUnless(HAVE_API, "fastapi/psycopg not installed")
    def test_a12_batch_equals_serving(self):
        """A12: the web-app version (nowcast_service) gives the same county margins as the batch version."""
        scenario = dict(swing_pp=1.5, rain_mm=10.0, gust_kmh=-5.0, temp_c=3.0, alerts=("flood_alert",),
                        accidents_rel=1.0)
        out, summary = nc.nowcast(self.b, **scenario)
        with patch.object(ns, "data", return_value=serving_data(self.b)):
            web = ns.nowcast(**scenario)
        web_m = np.array([web["counties"][f]["margin_pp"] for f in FIPS])
        self.assertTrue(np.allclose(web_m, out.margin_pp.to_numpy(), atol=0.01))
        self.assertAlmostEqual(web["summary"]["margin_pp"], summary["margin_pp"], delta=0.01)


@unittest.skipUnless(HAVE_API, "fastapi/psycopg not installed")
class ApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(api.app)
        p = patch.object(ns, "data", return_value=serving_data(nowcast_baseline()))
        p.start()
        self.addCleanup(p.stop)

    def test_a13_nowcast_endpoint(self):
        """A13: valid scenarios return every county; invalid input -> 422; other states -> 404;
        no database -> 503."""
        r = self.client.get("/api/nowcast/NC", params={"swing_pp": 1, "rain_mm": 20, "alerts": "flood_alert"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(sorted(body["counties"]), FIPS)
        self.assertEqual(body["inputs"]["alerts"], ["flood_alert"])
        self.assertEqual(self.client.get("/api/nowcast/NC", params={"rain_mm": 500}).status_code, 422)
        self.assertEqual(self.client.get("/api/nowcast/NC", params={"alerts": "tornado"}).status_code, 422)
        self.assertEqual(self.client.get("/api/nowcast/PA").status_code, 404)
        with patch.object(ns, "data", side_effect=ns.Unavailable("serving tables not available")):
            self.assertEqual(self.client.get("/api/nowcast/NC").status_code, 503)
            self.assertFalse(self.client.get("/api/health").json()["nowcast"]["ok"])


# ============================================================================ updated acquisition
class VoterHistoryTests(unittest.TestCase):
    def test_u1_election_day_counts(self):
        """U1: only election-day methods are counted, other parties become OTHER and only counts are written."""
        import batch_nc_voter_history as vh
        with tempfile.TemporaryDirectory() as d, ExitStack() as st:
            d = Path(d)
            body = ("ncid\telection_lbl\tvoting_method\tvoted_party_cd\tvoted_county_desc\n"
                    "AA1\t11/05/2024\tELECTION DAY IN-PERSON\tDEM\tWAKE\n"
                    "AA2\t11/05/2024\tELECTION DAY CURBSIDE\tREP\tWAKE\n"
                    "AA3\t11/05/2024\tELECTION DAY IN-PERSON\tLIB\tWAKE\n"
                    "AA4\t11/05/2024\tEARLY VOTING IN-PERSON\tDEM\tWAKE\n"
                    "AA5\t11/05/2024\tPROVISIONAL\tREP\tWAKE\n"
                    "AA6\t03/05/2024\tELECTION DAY IN-PERSON\tDEM\tWAKE\n")
            z = d / "ncvhis.zip"
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("ncvhis_Statewide.txt", body)
            st.enter_context(patch.object(vh, "download", return_value=z))
            for name in ("SILVER", "REPORTS"):
                st.enter_context(patch.object(vh, name, d))
            st.enter_context(redirect_stderr(io.StringIO()))
            out = pd.read_csv(vh.run(chunksize=2))
            counts = pd.read_csv(d / "nc_voter_history_counts.csv")
        self.assertEqual(dict(zip(out.party, out.n_voters)), {"DEM": 1, "OTHER": 1, "REP": 1})
        self.assertEqual(set(out.election), {2024})
        self.assertNotIn("ncid", counts.columns)                 # no voter identifiers in silver
        self.assertEqual(int(counts.n_voters.sum()), 5)            # the primary (03/05/2024) is dropped


@unittest.skipUnless(HAVE_SPARK, "pyspark not installed")
class GoldSparkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from pyspark.sql import SparkSession
        cls.spark = (SparkSession.builder.master("local[1]").appName("gold-tests")
                     .config("spark.ui.enabled", "false").config("spark.sql.shuffle.partitions", "2").getOrCreate())
        cls.spark.sparkContext.setLogLevel("ERROR")

    @classmethod
    def tearDownClass(cls):
        cls.spark.stop()

    def test_u2_medsl_rules(self):
        """U2: TOTAL rows are preferred, otherwise modes are summed; FIPS fixes; Alaska excluded."""
        rows = [  # year, fips, state, party, votes, mode
            (2024, "1001", "AL", "DEMOCRAT", 40, "TOTAL"), (2024, "1001", "AL", "REPUBLICAN", 60, "TOTAL"),
            (2024, "1001", "AL", "DEMOCRAT", 10, "EARLY VOTING"),
            (2024, "37183", "NC", "DEMOCRAT", 30, "EARLY VOTING"), (2024, "37183", "NC", "DEMOCRAT", 30, "ELECTION DAY"),
            (2024, "37183", "NC", "REPUBLICAN", 40, None),
            (2024, "46113", "SD", "DEMOCRAT", 70, "TOTAL"), (2024, "46113", "SD", "REPUBLICAN", 30, "TOTAL"),
            (2024, "2013", "AK", "DEMOCRAT", 5, "TOTAL")]
        df = self.spark.createDataFrame(rows, "year int, county_fips string, state_po string, party string, "
                                              "candidatevotes long, mode string")
        with patch.object(build_gold, "silver", return_value=df):
            r = {x.county_fips: x for x in build_gold.returns(self.spark).collect()}
        self.assertEqual(sorted(r), ["01001", "37183", "46102"])
        self.assertAlmostEqual(r["01001"].margin, (40 - 60) / 100)    # TOTAL only, the mode row is ignored
        self.assertAlmostEqual(r["37183"].margin, (60 - 40) / 100)    # modes summed (empty mode included)
        self.assertAlmostEqual(r["46102"].margin, 0.4)                # Oglala Lakota renumbered

    def test_u3_acs_release_without_look_ahead(self):
        """U3: each election gets the ACS release published before it; a county missing in that release
        falls back to its latest release."""
        acs = self.spark.createDataFrame(
            [("37001", 2014, 1.0), ("37001", 2018, 2.0), ("37001", 2022, 3.0), ("09001", 2018, 5.0)],
            "county_fips string, acs_year int, log_pop double")
        rows = self.spark.createDataFrame([("37001", 2016), ("37001", 2020), ("37001", 2024), ("09001", 2024)],
                                          "county_fips string, year int")
        out = {(r.county_fips, r.year): r.log_pop for r in
               build_gold.attach_acs(rows, acs, "year", build_gold.ACS_M1, ["log_pop"]).collect()}
        self.assertEqual(out[("37001", 2016)], 1.0)                   # 2014 release
        self.assertEqual(out[("37001", 2020)], 2.0)                   # 2018 release
        self.assertEqual(out[("37001", 2024)], 3.0)                   # 2022 release, not 2024
        self.assertEqual(out[("09001", 2024)], 5.0)                   # Connecticut: latest county release


if __name__ == "__main__":
    unittest.main(verbosity=2)
