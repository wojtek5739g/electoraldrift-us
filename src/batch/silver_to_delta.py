"""Silver layer as Delta Lake tables.

Reads the cleaned CSV files that the acquisition scripts wrote to silver/ and reference/ (on the VM:
s3a://<bucket>/silver/..., uploaded with `aws s3 sync`) and writes one Delta table per entity to
lakehouse/silver/<table>. Files of the same entity (e.g. one per election) become one table, with the
election taken from the file name. Key columns (county_fips, state, ...) stay strings, so leading zeros
survive; `date` becomes a DATE column.

The five tables of the large sources (NC absentee, NC voter history, US Accidents) are built from bronze by
bronze_to_silver.py and skipped here unless named with --only.

Run on the data VM:
    docker compose --env-file .env -f deploy/data/docker-compose.yml run --rm -T jobs python src/batch/silver_to_delta.py
Output: Delta tables + reports/lakehouse_silver.md (rows and columns per table, CSV vs Delta row check).
"""
from __future__ import annotations

import argparse
import re
from datetime import datetime, timezone
from pathlib import Path

from pyspark.sql import DataFrame, functions as F
from pyspark.sql.types import DateType, StringType, StructField, StructType

from spark_session import ROOT, get_spark, lake_path

# table -> (source layer, file pattern, partition column or None, regex giving `election` from the file name)
TABLES = {
    "county_centroids": ("reference", "county_centroids.csv", None, None),
    "census_acs": ("silver", "census_acs_*.csv", "acs_year", None),
    "nc_early_votes_daily": ("silver", "nc_early_votes_daily_*.csv", "election", r"nc_early_votes_daily_(\d{4})\d{4}\.csv"),
    "nc_election_day_votes": ("silver", "nc_election_day_votes.csv", None, None),
    "nc_voter_history_counts": ("silver", "nc_voter_history_counts.csv", None, None),
    "weather_daily_nc": ("silver", "weather_daily_NC_*.csv", "election", r"weather_daily_NC_\d{4}-\d{2}-\d{2}_(\d{4})-\d{2}-\d{2}\.csv"),
    "nc_alerts_events": ("silver", "nc_alerts_events.csv", None, None),
    "nc_alerts_election_windows": ("silver", "nc_alerts_election_windows.csv", "election", None),
    "nc_accidents_daily": ("silver", "nc_accidents_daily_2016_2023.csv", None, None),
    "nc_accidents_election_windows": ("silver", "nc_accidents_election_windows.csv", None, None),
    "nc_road_closures_daily": ("silver", "nc_road_closures_daily_*.csv", None, None),
    "nc_helene_closures": ("silver", "nc_helene_closures.csv", None, None),
    "unemployment_county_monthly": ("silver", "unemployment_county_monthly.csv", "year", None),
    "unemployment_election_features": ("silver", "unemployment_election_features.csv", None, None),
    "medsl_county_returns": ("bronze", "medsl/countypres_2000-2024.csv", None, None),
}
# built directly from bronze by bronze_to_silver.py (Spark); converted here from the pandas CSV only on request (--only)
FROM_BRONZE = {"nc_early_votes_daily", "nc_voter_history_counts", "nc_election_day_votes",
               "nc_accidents_daily", "nc_accidents_election_windows"}
# identifiers that look numeric but must keep leading zeros / exact text
STRING_COLS = {"county_fips", "fips", "state", "county", "state_fips", "state_po", "ugc", "county_desc",
               "gkg_id", "event_id", "incident_id", "version"}


def read_csv(spark, path: str) -> DataFrame:
    """Infer types once, then re-read with key columns forced to strings."""
    inferred = spark.read.csv(path, header=True, inferSchema=True)
    fields = [StructField(f.name, StringType() if f.name.lower() in STRING_COLS else f.dataType, True)
              for f in inferred.schema.fields]
    return spark.read.csv(path, header=True, schema=StructType(fields))


def convert(spark, table: str, layer: str, pattern: str, partition: str | None, election_rx: str | None) -> dict:
    src = lake_path(layer, pattern)
    df = read_csv(spark, src)
    # Delta rejects spaces and ,;{}()= in column names
    df = df.toDF(*[re.sub(r"[ ,;{}()\n\t=]+", "_", c).strip("_") for c in df.columns])
    if election_rx:
        df = df.withColumn("election", F.regexp_extract(F.input_file_name(), election_rx, 1).cast("int"))
    if "date" in df.columns and not isinstance(df.schema["date"].dataType, DateType):
        df = df.withColumn("date", F.to_date(F.substring(F.col("date").cast("string"), 1, 10)))
    n_csv = df.count()
    w = df.write.format("delta").mode("overwrite").option("overwriteSchema", "true")
    if partition:
        w = w.partitionBy(partition)
    dest = lake_path("lakehouse", "silver", table)
    w.save(dest)
    n_delta = spark.read.format("delta").load(dest).count()
    return {"table": table, "source": f"{layer}/{pattern}", "rows_csv": n_csv, "rows_delta": n_delta,
            "columns": len(df.columns), "partition": partition or "", "ok": n_csv == n_delta}


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--only", nargs="+", choices=list(TABLES), help="convert selected tables only")
    a = p.parse_args()
    spark = get_spark("silver_to_delta")
    results = []
    for table, spec in TABLES.items():
        if table not in a.only if a.only else table in FROM_BRONZE:
            continue
        try:
            r = convert(spark, table, *spec)
        except Exception as e:  # missing source file etc.: report and continue with the next table
            r = {"table": table, "source": f"{spec[0]}/{spec[1]}", "rows_csv": None, "rows_delta": None,
                 "columns": None, "partition": spec[2] or "", "ok": False, "error": str(e).splitlines()[0][:150]}
        results.append(r)
        print(f"{r['table']:32s} {'OK  ' if r['ok'] else 'FAIL'} rows={r['rows_delta']} {r.get('error', '')}", flush=True)
    spark.stop()

    lines = ["# Lakehouse - silver layer (Delta)", "",
             f"Generated by `src/batch/silver_to_delta.py` at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC; "
             f"tables at `{lake_path('lakehouse', 'silver')}`.", "",
             "| table | source | rows (CSV) | rows (Delta) | columns | partitioned by | check |",
             "|---|---|---:|---:|---:|---|---|"]
    for r in results:
        rows = lambda v: f"{v:,}" if isinstance(v, int) else "-"  # noqa: E731
        check = "OK" if r["ok"] else "FAIL: " + r.get("error", "row counts differ")
        lines.append(f"| {r['table']} | {r['source']} | {rows(r['rows_csv'])} | {rows(r['rows_delta'])} | "
                     f"{r['columns'] or '-'} | {r['partition']} | {check} |")
    out = ROOT / "reports" / "lakehouse_silver.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Saved {out}")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
