"""Bronze -> Silver with Spark for the three large row-level sources.

  source           bronze file (data/bronze/...)                    silver Delta tables (lakehouse/silver/...)
  nc_absentee      nc_absentee/absentee_<date>.zip, 4 elections     nc_early_votes_daily
  nc_voter_history nc_voter_history/ncvhis_Statewide.zip (35M rows) nc_voter_history_counts, nc_election_day_votes
  us_accidents     us_accidents/*.csv or *.zip (7.7M rows)          nc_accidents_daily, nc_accidents_election_windows

Same rules as the pandas modules in src/acquisition (batch_nc_absentee, batch_nc_voter_history,
batch_us_accidents), whose constants are imported, so both versions share one definition. The small sources
(ACS, weather, alerts, ...) are still cleaned by the acquisition scripts and stored by silver_to_delta.py.

Steps per source: download the bronze file if it is missing (US Accidents: manual, Kaggle login) -> unpack the
ZIP to data/tmp_bronze (Spark cannot split or read ZIP files) -> Spark cleaning and aggregation -> compare with
the pandas result in data/silver, if present -> write Delta -> delete the unpacked file. The files contain
personal voter data: only aggregates leave the job. A table that differs from the pandas result is NOT written
unless --accept-differences is given.

Run on the data VM:
    docker compose --env-file .env -f deploy/data/docker-compose.yml run --rm -T jobs python src/batch/bronze_to_silver.py
    ... bronze_to_silver.py --only us_accidents
Output: Delta tables + reports/bronze_to_silver.md (rows read, rows written, comparison with pandas).
"""
from __future__ import annotations

import argparse
import shutil
import sys
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import reduce
from pathlib import Path

from pyspark.sql import DataFrame, SparkSession, Window, functions as F

from spark_session import ROOT, get_spark, lake_format, lake_path

sys.path.insert(0, str(ROOT / "src" / "acquisition"))
import batch_nc_absentee as absentee  # noqa: E402
import batch_nc_voter_history as history  # noqa: E402
import batch_us_accidents as accidents  # noqa: E402
from common import BRONZE, REFERENCE, SILVER, download  # noqa: E402
from road_features import BASELINE_DAYS, MIN_BASELINE_DAYS  # noqa: E402

TMP = ROOT / "data" / "tmp_bronze"
ABSENTEE_ELECTIONS = {2016: "2016_11_08", 2020: "2020_11_03", 2022: "2022_11_08", 2024: "2024_11_05"}
# texts that pandas.read_csv treats as missing; the same list keeps both versions identical
NA = ["", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND", "1.#QNAN", "<NA>", "N/A",
      "NA", "NULL", "NaN", "None", "n/a", "nan", "null"]


# ------------------------------------------------------------------------ reading
@contextmanager
def unpacked(path: Path, suffix: str):
    """Path of the text file inside a ZIP, unpacked to data/tmp_bronze and deleted afterwards.
    A file that is not a ZIP is used in place."""
    if path.suffix.lower() != ".zip":
        yield path
        return
    TMP.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path) as z:
        info = [i for i in z.infolist() if i.filename.lower().endswith(suffix)][0]
        free = shutil.disk_usage(TMP).free
        if free < info.file_size * 1.1:
            raise RuntimeError(f"{path.name}: {info.file_size / 1e9:.1f} GB needed to unpack, {free / 1e9:.1f} GB free")
        out = TMP / f"{path.stem}{suffix}"
        try:
            print(f"  unpacking {path.name} ({info.file_size / 1e9:.2f} GB)", flush=True)
            with z.open(info) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 22)
            yield out
        finally:
            out.unlink(missing_ok=True)


def read_text(spark: SparkSession, path: Path, needed: list[str], sep: str = ",", line_breaks: bool = False) -> DataFrame:
    """Selected columns of a delimited file, all as strings, missing values as NULL.
    line_breaks: quoted fields may contain line breaks (free-text addresses). Such a file cannot be split, so
    Spark reads it in one task; otherwise it is read in parallel."""
    df = spark.read.csv(path.as_uri(), header=True, sep=sep, encoding="ISO-8859-1", quote='"', escape='"',
                        multiLine=line_breaks)
    names = {c.strip().strip('"').lower(): c for c in df.columns}
    missing = [c for c in needed if c.lower() not in names]
    if missing:
        raise ValueError(f"{path.name}: missing columns {missing}")
    cols = [F.col(f"`{names[c.lower()]}`") for c in needed]
    return df.select(*[F.when(~c.isin(NA), c).alias(n) for c, n in zip(cols, needed)])


def clean(c: str):
    return F.upper(F.trim(F.coalesce(F.col(c), F.lit(""))))


# ------------------------------------------------------------------------ sources
def nc_absentee(spark: SparkSession, stats: dict) -> dict[str, DataFrame]:
    """Accepted ballots per election x county x return date x party x ballot type, inside the voting window."""
    keys = [absentee.COUNTY, absentee.RETURN_DT, absentee.PARTY, absentee.BALLOT_TYPE]
    parts = []
    for year, d in ABSENTEE_ELECTIONS.items():
        compact = d.replace("_", "")
        zpath = download(absentee.URL.format(d=d, c=compact), BRONZE / absentee.SOURCE / f"absentee_{compact}.zip",
                         absentee.SOURCE, timeout=600)
        if zpath is None:
            raise FileNotFoundError(f"absentee_{compact}.zip")
        with unpacked(zpath, ".csv") as path:
            raw = read_text(spark, path, [*keys, absentee.STATUS], line_breaks=True)
            accepted = F.upper(F.coalesce(F.col(absentee.STATUS), F.lit(""))).startswith("ACCEPTED")
            # one pass over the file: rows read and accepted ballots per group
            agg = keep(raw.groupBy(*keys).agg(F.count("*").alias("_rows"),
                                              F.sum(accepted.cast("int")).alias("n_ballots")))
            n_read = agg.agg(F.sum("_rows")).first()[0] or 0
        agg = agg.where("n_ballots > 0").dropna(subset=keys).withColumn("date", F.to_date(absentee.RETURN_DT, "M/d/yyyy"))
        eday = F.to_date(F.lit(d.replace("_", "-")))
        valid = F.coalesce(F.col("date").between(F.date_sub(eday, 90), eday), F.lit(False))
        s = agg.agg(F.sum(F.when(valid, F.col("n_ballots"))).alias("ok"),
                    F.sum(F.when(~valid, F.col("n_ballots"))).alias("bad")).first()
        stats[f"nc_absentee {year}"] = (n_read, f"{s.ok or 0:,} accepted ballots kept, {s.bad or 0:,} outside the voting window")
        parts.append(agg.where(valid).select(*keys, "n_ballots", "date", F.lit(year).alias("election")))
    return {"nc_early_votes_daily": reduce(DataFrame.unionByName, parts)}


def nc_voter_history(spark: SparkSession, stats: dict) -> dict[str, DataFrame]:
    """Voters per general election x county x voting method x party, and the election-day methods only."""
    zpath = download(history.URL, BRONZE / history.SOURCE / "ncvhis_Statewide.zip", history.SOURCE, timeout=1800)
    if zpath is None:
        raise FileNotFoundError("ncvhis_Statewide.zip")
    with unpacked(zpath, ".txt") as path:
        raw = read_text(spark, path, history.NEEDED, sep="\t")
        election = F.create_map(*[F.lit(x) for kv in history.ELECTIONS.items() for x in kv])[F.trim("election_lbl")]
        party = clean("voted_party_cd")
        counts = keep(raw.select(election.alias("election"), F.upper(F.trim("voted_county_desc")).alias("county_desc"),
                                 clean("voting_method").alias("voting_method"),
                                 F.when(party.isin(*history.PARTIES), party).otherwise(F.lit("OTHER")).alias("party"))
                      .groupBy("election", "county_desc", "voting_method", "party").agg(F.count("*").alias("n_voters")))
        n_read = counts.agg(F.sum("n_voters")).first()[0] or 0
    counts = counts.dropna(subset=["election", "county_desc"])
    eday = (counts.where(F.col("voting_method").isin(*history.ELECTION_DAY_METHODS))
            .groupBy("election", "county_desc", "party").agg(F.sum("n_voters").alias("n_voters")))
    per = {r.election: r.n for r in eday.groupBy("election").agg(F.sum("n_voters").alias("n")).orderBy("election").collect()}
    stats["nc_voter_history"] = (n_read, "election-day voters " + ", ".join(f"{y}: {n:,}" for y, n in per.items()))
    return {"nc_voter_history_counts": counts, "nc_election_day_votes": eday}


def us_accidents(spark: SparkSession, stats: dict) -> dict[str, DataFrame]:
    """Accidents per NC county x day on the full grid, relative to the county's previous BASELINE_DAYS days."""
    src = accidents.find_input()
    if src is None:
        raise FileNotFoundError(f"download the dataset from {accidents.URL} and save it in {accidents.FOLDER}")
    ref = (spark.read.csv((REFERENCE / "county_centroids.csv").as_uri(), header=True).where("state = 'NC'")
           .select("county_fips", F.lower(F.regexp_replace("name", " County$", "")).alias("county_key")))
    ref = F.broadcast(ref)
    with unpacked(src, ".csv") as path:
        raw = read_text(spark, path, accidents.COLS)
        # one pass over the file; rows outside NC are only counted
        ev = raw.select((F.coalesce(F.col("State"), F.lit("")) == "NC").alias("nc"),
                        F.lower(F.trim(F.regexp_replace(F.coalesce("County", F.lit("")), " County$", ""))).alias("county_key"),
                        F.to_date(F.to_timestamp(F.substring("Start_Time", 1, 19), "yyyy-MM-dd HH:mm:ss")).alias("date"),
                        (F.coalesce(F.col("Severity").cast("double"), F.lit(0.0)) >= 3).cast("int").alias("severe"))
        ev = ev.select("nc", *[F.when(F.col("nc"), F.col(c)).alias(c) for c in ("county_key", "date", "severe")])
        agg = keep(ev.groupBy("nc", "county_key", "date").agg(F.count("*").alias("accidents"),
                                                            F.sum("severe").alias("accidents_severe")))
        n_read = agg.agg(F.sum("accidents")).first()[0] or 0
    nc = agg.where("nc").join(ref, "county_key", "left")
    good = nc.where(F.col("county_fips").isNotNull() & F.col("date").isNotNull())
    n_nc = nc.agg(F.sum("accidents")).first()[0] or 0
    span = good.agg(F.min("date").alias("a"), F.max("date").alias("b"), F.sum("accidents").alias("n")).first()
    if span.n is None:
        raise ValueError("no usable North Carolina accidents in the file")
    stats["us_accidents"] = (n_read, f"{n_nc:,} in NC, {n_nc - span.n:,} without a known county or date; {span.a} to {span.b}")

    days = spark.sql(f"SELECT explode(sequence(DATE'{span.a}', DATE'{span.b}')) AS date")
    grid = ref.select("county_fips").crossJoin(days)
    # previous days only: the current day is not part of its own baseline
    prev = Window.partitionBy("county_fips").orderBy("date").rowsBetween(-BASELINE_DAYS, -1)
    daily = (grid.join(good.select("county_fips", "date", "accidents", "accidents_severe"), ["county_fips", "date"], "left")
             .fillna(0, ["accidents", "accidents_severe"])
             .withColumn("baseline", F.when(F.count("accidents").over(prev) >= MIN_BASELINE_DAYS,
                                            F.avg("accidents").over(prev)))
             .withColumn("accidents_rel", (F.col("accidents") + 0.5) / (F.col("baseline") + 0.5)))
    daily = keep(daily.select("county_fips", "date", "accidents", "accidents_severe", "baseline", "accidents_rel"))
    windows = reduce(DataFrame.unionByName, [
        daily.where(F.col("date").between(F.to_date(F.lit(a)), F.to_date(F.lit(b)))).withColumn("election", F.lit(int(y)))
        for y, (a, b) in accidents.election_windows().items()])
    return {"nc_accidents_daily": daily, "nc_accidents_election_windows": windows}


SOURCES = {"nc_absentee": nc_absentee, "nc_voter_history": nc_voter_history, "us_accidents": us_accidents}
# table -> (key columns, value columns, pandas result in data/silver, partition column)
TABLES = {
    "nc_early_votes_daily": (["election", "county_desc", "ballot_rtn_dt", "voter_party_code", "ballot_req_type"],
                             ["n_ballots"], "nc_early_votes_daily_*.csv", "election"),
    "nc_voter_history_counts": (["election", "county_desc", "voting_method", "party"], ["n_voters"],
                                "nc_voter_history_counts.csv", None),
    "nc_election_day_votes": (["election", "county_desc", "party"], ["n_voters"], "nc_election_day_votes.csv", None),
    "nc_accidents_daily": (["county_fips", "date"], ["accidents", "accidents_severe", "baseline", "accidents_rel"],
                           "nc_accidents_daily_2016_2023.csv", None),
    "nc_accidents_election_windows": (["election", "county_fips", "date"],
                                      ["accidents", "accidents_severe", "baseline", "accidents_rel"],
                                      "nc_accidents_election_windows.csv", None),
}


# ------------------------------------------------------------------------ check and write
def keep(df: DataFrame) -> DataFrame:
    """Compute a (small) aggregate now and keep it: the unpacked source file is deleted right afterwards.
    localCheckpoint cuts the link to the file, so Spark can never try to read it again."""
    return df.localCheckpoint(eager=True)


def compare(spark: SparkSession, table: str, df: DataFrame) -> tuple[str, bool]:
    """Row-by-row comparison with the pandas result. Returns (text for the report, ok)."""
    keys, values, pattern, _ = TABLES[table]
    files = sorted(SILVER.glob(pattern))
    if not files:
        return "no pandas file to compare with", True
    parts = []
    for f in files:
        p = spark.read.csv(f.as_uri(), header=True)
        if "election" not in p.columns:      # absentee: the election is in the file name (..._YYYYMMDD.csv)
            p = p.withColumn("election", F.lit(f.stem.rsplit("_", 1)[1][:4]))
        parts.append(p.select(*keys, *values))
    ref = reduce(DataFrame.unionByName, parts)
    # compare only elections that pandas has cleaned
    have = [r[0] for r in ref.select("election").distinct().collect()] if "election" in keys else None
    new = df.where(F.col("election").cast("string").isin(have)) if have else df
    # voting_method can be empty: pandas writes "", Spark reads it as NULL
    norm = lambda d, tag: d.select(*[F.coalesce(F.col(k).cast("string"), F.lit("")).alias(k) for k in keys],  # noqa: E731
                                   *[F.col(v).cast("double").alias(f"{v}_{tag}") for v in values],
                                   F.lit(1).alias(f"in_{tag}"))
    j = norm(new, "s").join(norm(ref, "p"), keys, "full")
    differs = reduce(lambda a, b: a | b, [
        F.when(F.col(f"{v}_s").isNull() & F.col(f"{v}_p").isNull(), False)
        .otherwise(F.coalesce(F.abs(F.col(f"{v}_s") - F.col(f"{v}_p")) > 1e-6, F.lit(True))) for v in values])
    r = j.agg(F.count("*").alias("n"), F.sum(F.col("in_p").isNull().cast("int")).alias("only_s"),
              F.sum(F.col("in_s").isNull().cast("int")).alias("only_p"),
              F.sum((F.col("in_s").isNotNull() & F.col("in_p").isNotNull() & differs).cast("int")).alias("diff")).first()
    bad = (r.only_s or 0) + (r.only_p or 0) + (r["diff"] or 0)
    if bad == 0:
        return f"identical ({r.n:,} rows)", True
    # the differing groups (counts per group, no personal data) show where to look
    print(f"  {table}: first differing rows (_s = Spark, _p = pandas)", flush=True)
    j.where(F.col("in_p").isNull() | F.col("in_s").isNull() | differs).drop("in_s", "in_p").show(20, truncate=False)
    return f"DIFFERENT: {r.only_s} rows only in Spark, {r.only_p} only in pandas, {r['diff']} with other values", False


def write(spark: SparkSession, table: str, df: DataFrame) -> int:
    partition = TABLES[table][3]
    w = df.coalesce(1).write.format(lake_format()).mode("overwrite").option("overwriteSchema", "true")
    dest = lake_path("lakehouse", "silver", table)
    (w.partitionBy(partition) if partition else w).save(dest)
    return spark.read.format(lake_format()).load(dest).count()


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--only", nargs="+", choices=list(SOURCES), help="selected sources only")
    p.add_argument("--accept-differences", action="store_true",
                   help="write tables even if they differ from the pandas result (e.g. after a new download)")
    a = p.parse_args()
    spark = get_spark("bronze_to_silver")
    spark.conf.set("spark.sql.legacy.timeParserPolicy", "CORRECTED")   # an invalid date becomes NULL
    spark.conf.set("spark.sql.ansi.enabled", "false")
    stats: dict[str, tuple[int, str]] = {}
    rows, ok = [], True
    for name in a.only or SOURCES:
        print(f"== {name}", flush=True)
        t0 = time.time()
        try:
            tables = SOURCES[name](spark, stats)
            for table, df in tables.items():
                text, same = compare(spark, table, df)
                if same or a.accept_differences:
                    n = write(spark, table, df)
                else:
                    n, ok, text = None, False, text + " - NOT written"
                rows.append((name, table, n, text))
                print(f"  {table:32s} rows={n} | {text}", flush=True)
        except Exception as e:  # report and continue with the next source
            ok = False
            rows.append((name, "-", None, f"FAIL: {type(e).__name__}: {str(e).splitlines()[0][:200]}"))
            print("  " + rows[-1][3], flush=True)
        print(f"  {time.time() - t0:.0f} s", flush=True)
    spark.stop()

    lines = ["# Bronze -> Silver with Spark", "",
             f"Generated by `src/batch/bronze_to_silver.py` at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC; "
             f"tables at `{lake_path('lakehouse', 'silver')}`.", "",
             "| bronze file | rows read | result |", "|---|---:|---|"]
    lines += [f"| {k} | {n:,} | {t} |" for k, (n, t) in stats.items()]
    lines += ["", "| source | silver table | rows written | comparison with the pandas version |", "|---|---|---:|---|"]
    lines += [f"| {s} | {t} | {'-' if n is None else f'{n:,}'} | {c} |" for s, t, n, c in rows]
    out = ROOT / "reports" / "bronze_to_silver.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Saved {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
