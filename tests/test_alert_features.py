"""Offline tests for the shared NWS alert features (history and live must give the same result)."""
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "acquisition"))
import alert_features as af  # noqa: E402

STATE_FIPS = {"NC": "37"}
# zone NCZ041 covers two counties, county 37063 is also reachable through zone NCZ077
ZONE_FILE = ("NC|041|RAH|Durham|NC041|Durham|37063|E|cc|35.98|-78.88\n"
             "NC|041|RAH|Durham|NC041|Orange|37135|E|cc|36.06|-79.12\n"
             "NC|077|RAH|South Durham|NC077|Durham|37063|E|sc|35.90|-78.90\n")
COUNTIES = ["37063", "37135", "37183"]


def zone_map():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "bp.dbx"
        p.write_text(ZONE_FILE)
        return af.zone_map_from(af.read_zone_county(p))


class AlertFeatureTests(unittest.TestCase):
    def test_vtec_parse(self):
        v = af.parse_vtec("/O.NEW.KRAH.FF.W.0012.241027T1800Z-241027T2300Z/")[0]
        self.assertEqual((v["action"], v["office"], v["phenom"], v["sig"], v["etn"]),
                         ("NEW", "RAH", "FF", "W", 12))
        self.assertEqual(v["begin"], pd.Timestamp("2024-10-27 18:00", tz="UTC"))
        self.assertIsNone(af.parse_vtec("/O.CON.KRAH.WI.Y.0003.000000T0000Z-241027T2300Z/")[0]["begin"])

    def test_ugc_mapping(self):
        zm = zone_map()
        self.assertEqual(af.ugc_to_fips("NCC183", zm, STATE_FIPS), ["37183"])
        self.assertEqual(af.ugc_to_fips("NCZ041", zm, STATE_FIPS), ["37063", "37135"])
        self.assertEqual(af.ugc_to_fips("NCZ999", zm, STATE_FIPS), [])

    def iem_rows(self):
        return pd.DataFrame({
            "WFO": ["RAH", "RAH", "RAH", "RAH", "RAH"],
            "PHENOM": ["FF", "FF", "WI", "RP", "SV"],
            "SIG": ["W", "W", "Y", "S", "W"],
            "ETN": ["12", "12", "3", "1", "40"],
            "GTYPE": ["C", "C", "C", "C", "P"],
            "NWS_UGC": ["NCZ041", "NCZ077", "NCC183", "NCZ041", None],
            # 2024-10-27 14:00-19:00 EDT (in voting hours); wind: 02:00-05:00 EDT (outside)
            "ISSUED": ["202410271800", "202410271800", "202410270600", "202410271800", "202410271800"],
            "EXPIRED": ["202410272300", "202410272300", "202410270900", "202410272300", "202410271900"],
        })

    def test_iem_csv_column_names(self):
        """accept=csv uses long lowercase names (utc_issue, phenomena, eventid, ugc ...)."""
        csv = pd.DataFrame({"wfo": ["RAH"], "utc_issue": ["2024-10-27 18:00"], "utc_expire": ["2024-10-27 23:00"],
                            "phenomena": ["FF"], "gtype": ["C"], "significance": ["W"], "eventid": ["12"],
                            "status": ["NEW"], "ugc": ["NCZ041"]})
        a = af.from_iem(csv, "NC")
        self.assertEqual(a.loc[0, "start"], pd.Timestamp("2024-10-27 18:00", tz="UTC"))
        self.assertEqual((a.loc[0, "phenom"], a.loc[0, "sig"], a.loc[0, "ugc"]), ("FF", "W", "NCZ041"))

    def test_history_features(self):
        alerts = af.from_iem(self.iem_rows(), "NC")
        self.assertEqual(len(alerts), 4)  # polygon row dropped
        rows, unmapped = af.to_county_rows(alerts, zone_map(), STATE_FIPS)
        self.assertEqual(unmapped, 0)
        # FF.W reaches Durham twice (two zones) -> merged; RP (rip current) ignored
        self.assertEqual(sorted(rows["county_fips"] + rows["phenom"]), ["37063FF", "37135FF", "37183WI"])
        f = af.county_day_features(rows, COUNTIES, "2024-10-26", "2024-10-27").set_index(["county_fips", "date"])
        self.assertEqual(f.loc[("37063", "2024-10-27"), "n_warnings"], 1)
        self.assertEqual(f.loc[("37063", "2024-10-27"), "flood_alert"], 1)
        self.assertEqual(f.loc[("37063", "2024-10-27"), "max_significance"], 3)
        self.assertEqual(f.loc[("37183", "2024-10-27"), "wind_alert"], 0)   # before 07:00
        self.assertEqual(f.loc[("37063", "2024-10-26"), "n_warnings"], 0)
        self.assertEqual(len(f), len(COUNTIES) * 2)

    def test_live_equals_history(self):
        polls = [
            {"polled_at": t, "vtec": ["/O.NEW.KRAH.FF.W.0012.241027T1800Z-241027T2300Z/"],
             "ugc": ["NCZ041", "NCZ077"], "onset": None, "ends": None,
             "expires": "2024-10-27T23:00:00+00:00", "effective": None}
            for t in ("2024-10-27T18:05:00+00:00", "2024-10-27T18:06:00+00:00")
        ]
        live = af.from_live(pd.DataFrame(polls))
        self.assertEqual(len(live), 2)  # repeated polls -> one row per alert and zone
        hist = af.from_iem(self.iem_rows().iloc[:2], "NC")
        f_live = af.county_day_features(af.to_county_rows(live, zone_map(), STATE_FIPS)[0],
                                        COUNTIES, "2024-10-27", "2024-10-27")
        f_hist = af.county_day_features(af.to_county_rows(hist, zone_map(), STATE_FIPS)[0],
                                        COUNTIES, "2024-10-27", "2024-10-27")
        pd.testing.assert_frame_equal(f_live, f_hist)

    def test_live_alert_dropped_early_is_cut(self):
        base = {"vtec": ["/O.NEW.KRAH.WI.Y.0003.241027T1200Z-241028T0300Z/"], "ugc": ["NCC183"],
                "onset": None, "ends": None, "expires": None, "effective": None}
        other = {**base, "vtec": ["/O.NEW.KRAH.FG.Y.0001.241027T1200Z-241027T1500Z/"]}
        polls = [{**base, "polled_at": "2024-10-27T12:00:00+00:00"},
                 {**other, "polled_at": "2024-10-27T14:00:00+00:00"}]
        live = af.from_live(pd.DataFrame(polls)).set_index("phenom")
        self.assertEqual(live.loc["WI", "end"], pd.Timestamp("2024-10-27 12:02", tz="UTC"))
        self.assertEqual(live.loc["FG", "end"], pd.Timestamp("2024-10-27 15:00", tz="UTC"))


if __name__ == "__main__":
    unittest.main()
