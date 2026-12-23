"""Spark bronze -> silver (src/batch/bronze_to_silver.py) gives exactly the pandas result.

Small synthetic bronze files with the traps of the real ones (missing values, quotes, a backslash before a closing
quote, latin-1 letters, invalid and late dates, other states) go through both versions; every table must be identical.
Needs PySpark and Java, so it runs in the jobs image and is skipped elsewhere:
    docker compose --env-file .env -f deploy/data/docker-compose.yml run --rm -T jobs python -m unittest tests.test_bronze_to_silver -v
"""
import csv
import io
import os
import random
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src" / "batch"), str(ROOT / "src" / "acquisition")]
try:
    import pyspark  # noqa: F401
    HAVE_SPARK = True
except ImportError:
    HAVE_SPARK = False

COUNTIES = {"ALAMANCE": "37001", "WAKE": "37183", "NEW HANOVER": "37129"}


def zipped(path: Path, member: str, header: list[str], rows: list[list], sep: str) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=sep, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    w.writerow(header)
    w.writerows(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(member, buf.getvalue().encode("latin-1"))


@unittest.skipUnless(HAVE_SPARK, "PySpark not installed")
class BronzeToSilver(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = {k: v for k, v in os.environ.items() if k != "LAKE_BUCKET"}   # never touch the real bucket
        cls.patches = [mock.patch.dict(os.environ, {**env, "LAKE_FORMAT": "parquet"}, clear=True)]
        cls.patches[0].start()
        import batch_nc_absentee, batch_nc_voter_history, batch_us_accidents, bronze_to_silver, common, spark_session
        cls.job, cls.pandas = bronze_to_silver, (batch_nc_absentee, batch_nc_voter_history, batch_us_accidents)
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        dirs = {"BRONZE": t / "bronze", "SILVER": t / "silver", "REFERENCE": t / "reference", "REPORTS": t / "reports"}
        for d in dirs.values():
            d.mkdir(parents=True)
        cls.patches.append(mock.patch.object(common, "MANIFEST", t / "manifest.jsonl"))
        cls.patches.append(mock.patch.object(common, "ROOT", t))
        for m in (*cls.pandas, bronze_to_silver):
            cls.patches += [mock.patch.object(m, k, v) for k, v in dirs.items() if hasattr(m, k)]
        cls.patches += [mock.patch.object(batch_us_accidents, "FOLDER", dirs["BRONZE"] / "us_accidents"),
                        mock.patch.object(bronze_to_silver, "TMP", t / "tmp"),
                        mock.patch.object(bronze_to_silver, "lake_path", lambda *p: str(t.joinpath("lake", *p)))]
        for p in cls.patches[1:]:
            p.start()
        cls.make_bronze(dirs)
        cls.spark = spark_session.get_spark("test")
        cls.spark.conf.set("spark.sql.legacy.timeParserPolicy", "CORRECTED")

    @classmethod
    def tearDownClass(cls):
        cls.spark.stop()
        for p in reversed(cls.patches):
            p.stop()
        cls.tmp.cleanup()

    @classmethod
    def make_bronze(cls, dirs):
        rnd = random.Random(7)
        with open(dirs["REFERENCE"] / "county_centroids.csv", "w", encoding="utf-8") as f:
            f.write("county_fips,name,state\n")
            f.writelines(f"{v},{k.title()} County,NC\n" for k, v in COUNTIES.items())
            f.write("51001,Wake County,VA\n")
        names = ["SMITH", "NA", 'O"NEIL "BUD"', "NUÑEZ", "APT 5\\", "A, B", ""]
        for year, d in cls.job.ABSENTEE_ELECTIONS.items():
            y, m, day = d.split("_")
            dates = [f"{m}/{day}/{y}", f"10/20/{y}", f"10/21/{y}", f"08/30/{y}", f"11/12/{y}", "10/20/2204", "13/45/2020", "", f"01/05/{y}"]
            rows = [[rnd.choice([*COUNTIES, ""]) if i else "WAKE", rnd.choice(names),
                     rnd.choice(["ACCEPTED", "accepted - cured", "SPOILED", "", "PENDING"]),
                     rnd.choice(["DEM", "REP", "UNA", "LIB", ""]), rnd.choice(dates) if i else f"10/20/{y}",
                     rnd.choice(["MAIL", "ONE-STOP", "EARLY VOTING"])] for i in range(4000)]
            # an address may contain a line break: the record must not be cut in two
            for i, brk in ((5, "\n"), (6, "\r\n"), (7, "\r")):
                rows[i] = ["WAKE", f"12 MAIN ST{brk}APT 4", "ACCEPTED", "DEM", f"10/20/{y}", "MAIL"]
            c = d.replace("_", "")
            zipped(dirs["BRONZE"] / "nc_absentee" / f"absentee_{c}.zip", f"absentee_{c}.csv",
                   ["county_desc", "voter_last_name", "ballot_rtn_status", "voter_party_code", "ballot_rtn_dt", "ballot_req_type"], rows, ",")
        labels = ["11/08/2016", "11/03/2020", "11/08/2022", "11/05/2024", "03/05/2024", " 11/05/2024 ", ""]
        methods = ["ELECTION DAY IN-PERSON", "ELECTION DAY CURBSIDE", "election day in-person ", "ABSENTEE BY MAIL", "PROVISIONAL", ""]
        rows = [[rnd.choice(names), rnd.choice(labels), rnd.choice(methods), rnd.choice(["DEM", "rep ", "UNA", "LIB", "GRE", ""]),
                 rnd.choice(["WAKE", "Wake ", "ALAMANCE", "NEW HANOVER", ""])] for _ in range(8000)]
        zipped(dirs["BRONZE"] / "nc_voter_history" / "ncvhis_Statewide.zip", "ncvhis_Statewide.txt",
               ["ncid", "election_lbl", "voting_method", "voted_party_cd", "voted_county_desc"], rows, "\t")
        rows = []
        for _ in range(12000):
            st = rnd.choice(["NC", "NC", "NC", "VA", ""])
            day = f"{rnd.choice([2016, 2020, 2022])}-{rnd.randint(1, 12):02d}-{rnd.randint(1, 28):02d}"
            rows.append([rnd.choice(["1", "2", "3", "4", ""]), rnd.choice([f"{day} 07:15:00", f"{day} 23:59:59.000000000", "", "bad"])
                         if _ else "2016-06-01 08:00:00", rnd.choice(["Wake", "Wake County", "wake ", "New Hanover", "Alamance", "Unknown", ""]), st, "x\\"])
        zipped(dirs["BRONZE"] / "us_accidents" / "archive.zip", "US_Accidents_March23.csv",
               ["Severity", "Start_Time", "County", "State", "Description"], rows, ",")

    def check(self, source: str, run_pandas):
        run_pandas()
        stats = {}
        for table, df in self.job.SOURCES[source](self.spark, stats).items():
            text, ok = self.job.compare(self.spark, table, df)
            self.assertTrue(ok, f"{table}: {text}")
            self.assertRegex(text, r"^identical \([1-9]")
            self.assertEqual(self.job.write(self.spark, table, df), df.count())
        self.assertEqual(list(self.job.TMP.glob("*")), [], "unpacked personal data must be deleted")
        return stats

    def test_nc_absentee(self):
        absentee = self.pandas[0]
        stats = self.check("nc_absentee", lambda: [absentee.run(d) for d in self.job.ABSENTEE_ELECTIONS.values()])
        self.assertEqual(stats["nc_absentee 2024"][0], 4000)

    def test_nc_voter_history(self):
        self.assertEqual(self.check("nc_voter_history", self.pandas[1].run)["nc_voter_history"][0], 8000)

    def test_us_accidents(self):
        self.assertEqual(self.check("us_accidents", self.pandas[2].run)["us_accidents"][0], 12000)

    def test_difference_is_detected(self):
        from pyspark.sql import functions as F
        self.pandas[1].run()
        df = self.job.SOURCES["nc_voter_history"](self.spark, {})["nc_election_day_votes"]
        text, ok = self.job.compare(self.spark, "nc_election_day_votes", df.withColumn("n_voters", F.col("n_voters") + 1))
        self.assertFalse(ok)
        self.assertIn("DIFFERENT", text)


if __name__ == "__main__":
    unittest.main()
