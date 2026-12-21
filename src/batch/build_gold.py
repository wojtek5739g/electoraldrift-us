"""Gold layer: the model-ready tables, built with Spark from the silver Delta tables.

PySpark version of src/analytics/features.py (Milestone 3 pandas code by M. Krawczyk) with the
Milestone 3 changes:
  * ACS: the newest release PUBLISHED BEFORE each election (no look-ahead):
        Model 1: 2016 -> 2014, 2020 -> 2018, 2024 -> 2022, nowcast -> 2024
        Model 2: 2016 -> 2014, 2020 -> 2018, 2022 -> 2020, 2024 -> 2022
  * Model 1: race/ethnicity shares (pct_hispanic, pct_black, pct_white_nonhisp) and log_density;
    plus a separate NOWCAST table: every county with 2024 as the previous election (input of the app).
  * Model 2: NWS alert features (same definitions as the live feed, alert_features.py) and
    ELECTION-DAY rows (ballot_kind = 'election_day', from the NC voter history; 2020-2024 only,
    the file keeps 10 years).

Tables (lakehouse/gold/<name>, Delta):
    model1_county       US county x election (2016, 2020, 2024)       targets: swing, turnout_change
    model1_nowcast      US county, next election (lags from 2024)    no targets - prediction input
    model2_nc_daily     NC county x day x party x ballot_kind         target: n_ballots
Local CSV copies for the model scripts: data/gold/model1_county.csv, model1_nowcast.csv,
    model2_nc_daily.csv (early rows only, as before) and model2_nc_election_day.csv.
Summary and checks: reports/gold_summary.md

Run on the data VM:
    docker compose --env-file .env -f deploy/data/docker-compose.yml run --rm -T jobs python src/batch/build_gold.py
"""
from __future__ import annotations

from datetime import datetime, timezone

from pyspark.sql import DataFrame, SparkSession, Window, functions as F

from spark_session import ROOT, get_spark, lake_format, lake_path

ELECTIONS = {2016: "2016-11-08", 2020: "2020-11-03", 2022: "2022-11-08", 2024: "2024-11-05"}
PRESIDENTIAL = (2016, 2020, 2024)
NOWCAST_YEAR = 2028          # label of the next presidential election (previous one = 2024)
PARTIES = ["DEM", "REP", "UNA", "OTHER"]
HEAVY_RAIN_MM = 10.0
STRONG_GUST_KMH = 50.0
UNEMP_MONTH = 8              # August: published before election day
ACS_M1 = {2016: 2014, 2020: 2018, 2024: 2022, NOWCAST_YEAR: 2024}
ACS_M2 = {2016: 2014, 2020: 2018, 2022: 2020, 2024: 2022}
FIPS_FIXES = {"46113": "46102", "2938000": "29095", "36000": "29095"}
# winter_alert and heat_alert are always 0 in the four NC windows, so they are left out
ALERTS = ["n_warnings", "n_watches", "n_advisories", "max_significance", "flood_alert", "wind_alert",
          "tropical_alert", "storm_alert", "fog_alert"]
ACS_M1_COLS = ["log_pop", "median_age", "log_income", "pct_bachelor_plus", "pct_transit", "unemp_rate_acs",
               "pct_hispanic", "pct_black", "pct_white_nonhisp", "log_density"]

summary: list[str] = []


def say(text: str = "") -> None:
    print(text, flush=True)
    summary.append(text)


def silver(spark: SparkSession, table: str) -> DataFrame:
    return spark.read.format(lake_format()).load(lake_path("lakehouse", "silver", table))


def mapping(d: dict, col: str):
    """Python dict -> Spark map lookup on a column."""
    m = F.create_map(*[F.lit(x) for kv in d.items() for x in kv])
    return m[F.col(col)]


# ====================================================================== shared: ACS features
def acs_features(spark: SparkSession) -> DataFrame:
    a = silver(spark, "census_acs")
    land = silver(spark, "county_centroids").select("county_fips", "land_sqmi")
    pos = lambda c: F.when(F.col(c) > 0, F.col(c))  # noqa: E731  (log/ratio only of positive values)
    a = a.join(land, "county_fips", "left").select(
        "county_fips", F.col("acs_year").cast("int").alias("acs_year"),
        F.log(pos("total_pop")).alias("log_pop"),
        F.col("median_age").cast("double").alias("median_age"),
        F.log(pos("median_hh_income")).alias("log_income"),
        ((F.col("edu_bachelors") + F.col("edu_masters") + F.col("edu_professional") + F.col("edu_doctorate"))
         / pos("edu_pop_25plus")).alias("pct_bachelor_plus"),
        (F.col("commuters_public_transit") / pos("commuters_total")).alias("pct_transit"),
        (F.col("unemployed") / pos("civilian_labor_force")).alias("unemp_rate_acs"),
        (F.col("hispanic") / pos("race_total")).alias("pct_hispanic"),
        (F.col("black_nonhispanic") / pos("race_total")).alias("pct_black"),
        (F.col("white_nonhispanic") / pos("race_total")).alias("pct_white_nonhisp"),
        F.log(pos("total_pop") / pos("land_sqmi")).alias("log_density"))
    return a


def attach_acs(df: DataFrame, acs: DataFrame, year_col: str, mapping_: dict, cols: list[str]) -> DataFrame:
    """ACS release per row from mapping_; counties missing in that release (Connecticut planning regions
    from 2022) fall back to their latest available release (as in features.py)."""
    df = df.withColumn("acs_year", mapping(mapping_, year_col).cast("int"))
    df = df.join(acs.select("county_fips", "acs_year", *cols), ["county_fips", "acs_year"], "left")
    latest = (acs.withColumn("_r", F.row_number().over(Window.partitionBy("county_fips").orderBy(F.desc("acs_year"))))
              .where("_r = 1").select("county_fips", *[F.col(c).alias(f"_fb_{c}") for c in cols]))
    df = df.join(latest, "county_fips", "left")
    for c in cols:
        df = df.withColumn(c, F.coalesce(F.col(c), F.col(f"_fb_{c}"))).drop(f"_fb_{c}")
    return df


# ====================================================================== Model 1
def returns(spark: SparkSession) -> DataFrame:
    """MEDSL -> county x year: two-party margin and log total votes (rules as in features.py)."""
    m = silver(spark, "medsl_county_returns").where(F.col("county_fips").isNotNull() & (F.col("state_po") != "AK"))
    raw = F.regexp_replace(F.col("county_fips").cast("string"), r"\.0$", "")
    m = m.withColumn("county_fips", F.when(F.length(raw) < 5, F.lpad(raw, 5, "0")).otherwise(raw))
    m = m.withColumn("county_fips", F.coalesce(mapping(FIPS_FIXES, "county_fips"), F.col("county_fips")))
    # an empty mode (e.g. several states in 2024) counts as "not TOTAL", as in pandas - not as unknown
    is_total = F.coalesce(F.col("mode") == "TOTAL", F.lit(False))
    has_total = F.max(is_total.cast("int")).over(Window.partitionBy("year", "county_fips"))
    m = m.withColumn("_has_total", has_total).where(is_total | (F.col("_has_total") == 0))
    r = m.groupBy("year", "county_fips").agg(
        F.sum(F.when(F.col("party") == "DEMOCRAT", F.col("candidatevotes")).otherwise(0)).alias("dem"),
        F.sum(F.when(F.col("party") == "REPUBLICAN", F.col("candidatevotes")).otherwise(0)).alias("rep"),
        F.sum("candidatevotes").alias("total"),
        F.first("state_po").alias("state_po"))
    return r.select("year", "county_fips", "state_po",
                    ((F.col("dem") - F.col("rep")) / (F.col("dem") + F.col("rep"))).alias("margin"),
                    F.log(F.when(F.col("total") > 0, F.col("total"))).alias("log_votes"))


def unemployment(spark: SparkSession) -> DataFrame:
    u = (silver(spark, "unemployment_county_monthly").where(F.col("month") == UNEMP_MONTH)
         .select("county_fips", F.col("year").cast("int").alias("year"), F.col("unemp_rate").cast("double").alias("unemp_rate")))
    prev = u.select("county_fips", (F.col("year") + 1).alias("year"), F.col("unemp_rate").alias("unemp_prev"))
    return (u.join(prev, ["county_fips", "year"], "left")
            .select("county_fips", F.col("year").alias("unemp_year"), F.col("unemp_rate").alias("unemp_rate_aug"),
                    (F.col("unemp_rate") - F.col("unemp_prev")).alias("unemp_change_12m")))


def build_model1(spark: SparkSession) -> tuple[DataFrame, DataFrame]:
    r = returns(spark)
    years = sorted({y - k for y in (*PRESIDENTIAL, NOWCAST_YEAR) for k in (0, 4, 8)} & set(range(2000, 2025)))
    wide = (r.groupBy("county_fips").pivot("year", years)
            .agg(F.first("margin").alias("m"), F.first("log_votes").alias("v")))
    states = r.groupBy("county_fips").agg(F.first("state_po").alias("state_po"))
    rows = []
    for y in (*PRESIDENTIAL, NOWCAST_YEAR):
        cur = (lambda c: F.col(f"{y}_{c}")) if y in years else (lambda c: F.lit(None).cast("double"))
        rows.append(wide.select(
            "county_fips", F.lit(y).alias("year"),
            cur("m").alias("margin"),
            F.col(f"{y - 4}_m").alias("margin_lag1"),
            F.col(f"{y - 8}_m").alias("margin_lag2"),
            (F.col(f"{y - 4}_m") - F.col(f"{y - 8}_m")).alias("swing_lag1"),
            F.col(f"{y - 4}_v").alias("log_votes_lag1"),
            (cur("m") - F.col(f"{y - 4}_m")).alias("swing"),
            (cur("v") - F.col(f"{y - 4}_v")).alias("turnout_change")))
    df = rows[0]
    for x in rows[1:]:
        df = df.unionByName(x)
    df = df.join(states, "county_fips", "left")
    df = attach_acs(df, acs_features(spark), "year", ACS_M1, ACS_M1_COLS)

    u = unemployment(spark)
    latest_aug = u.agg(F.max("unemp_year")).first()[0]
    df = (df.withColumn("unemp_year", F.when(F.col("year") == NOWCAST_YEAR, F.lit(latest_aug)).otherwise(F.col("year")))
          .join(u, ["county_fips", "unemp_year"], "left"))
    say(f"- Model 1 nowcast rows use unemployment from August {latest_aug} (latest available) and ACS {ACS_M1[NOWCAST_YEAR]}.")
    cols = ["county_fips", "state_po", "year", "margin", "margin_lag1", "margin_lag2", "swing_lag1", "log_votes_lag1",
            "swing", "turnout_change", "acs_year", *ACS_M1_COLS, "unemp_year", "unemp_rate_aug", "unemp_change_12m"]
    df = df.select(*cols)
    train = df.where((F.col("year") != NOWCAST_YEAR) & F.col("margin").isNotNull() & F.col("margin_lag1").isNotNull())
    nowcast = df.where((F.col("year") == NOWCAST_YEAR) & F.col("margin_lag1").isNotNull()) \
                .drop("margin", "swing", "turnout_change")
    return train.orderBy("year", "county_fips"), nowcast.orderBy("county_fips")


# ====================================================================== Model 2
def nc_lookup(spark: SparkSession) -> DataFrame:
    return (silver(spark, "county_centroids").where(F.col("state") == "NC")
            .select(F.upper(F.trim(F.regexp_replace("name", " County", ""))).alias("county_key"), "county_fips"))


def with_nc_fips(df: DataFrame, lookup: DataFrame, name: str) -> DataFrame:
    df = df.withColumn("county_key", F.upper(F.trim("county_desc"))).join(lookup, "county_key", "left")
    bad = [r.county_desc for r in df.where(F.col("county_fips").isNull()).select("county_desc").distinct().collect()]
    if bad:
        raise ValueError(f"{name}: unmatched NC counties {bad}")
    return df.drop("county_key")


def party_col(c: str):
    return F.when(F.col(c).isin("DEM", "REP", "UNA"), F.col(c)).otherwise(F.lit("OTHER"))


def build_model2(spark: SparkSession) -> DataFrame:
    lookup = nc_lookup(spark)
    eday = mapping({y: d for y, d in ELECTIONS.items()}, "election").cast("date")

    # early votes: accepted ballots per county x day x party, in-person vs mail
    v = with_nc_fips(silver(spark, "nc_early_votes_daily"), lookup, "nc_early_votes_daily")
    v = v.withColumn("party", party_col("voter_party_code")).withColumn("is_mail", F.col("ballot_req_type") == "MAIL")
    early = v.groupBy("election", "county_fips", "date", "party").agg(
        F.sum(F.when(~F.col("is_mail"), F.col("n_ballots")).otherwise(0)).alias("n_in_person"),
        F.sum(F.when(F.col("is_mail"), F.col("n_ballots")).otherwise(0)).alias("n_mail"))

    # full grid: every county x day of the weather window x party (days without ballots = 0)
    w = silver(spark, "weather_daily_nc").drop("weather_code")
    grid = w.select("election", "county_fips", "date").distinct().crossJoin(
        spark.createDataFrame([(p,) for p in PARTIES], ["party"]))
    df = (grid.join(early, ["election", "county_fips", "date", "party"], "left")
          .fillna(0, ["n_in_person", "n_mail"])
          .withColumn("n_ballots", F.col("n_in_person") + F.col("n_mail")))

    # calendar (one_stop_open: in-person ballots cast anywhere in NC that day = the official schedule)
    by_day = Window.partitionBy("election", "date")
    by_el = Window.partitionBy("election")
    df = (df.withColumn("eday", eday)
          .withColumn("days_to_election", F.datediff("eday", "date"))
          .withColumn("day_of_week", (F.dayofweek("date") + 5) % 7)          # 0 = Monday
          .withColumn("is_weekend", (F.col("day_of_week") >= 5).cast("int"))
          .withColumn("one_stop_open", (F.sum("n_in_person").over(by_day) > 0).cast("int"))
          .withColumn("_first", F.min(F.when(F.col("one_stop_open") == 1, F.col("date"))).over(by_el))
          .withColumn("_last", F.max(F.when(F.col("one_stop_open") == 1, F.col("date"))).over(by_el))
          .withColumn("days_since_one_stop_start", F.greatest(F.datediff("date", "_first"), F.lit(-1)))
          .withColumn("is_last_one_stop_day", (F.col("date") == F.col("_last")).cast("int"))
          .withColumn("is_midterm", (F.col("election") == 2022).cast("int"))
          .drop("_first", "_last"))

    # weather
    df = (df.join(w, ["election", "county_fips", "date"], "left")
          .withColumn("heavy_rain", (F.col("precipitation_sum") >= HEAVY_RAIN_MM).cast("int"))
          .withColumn("strong_gusts", (F.col("wind_gusts_10m_max") >= STRONG_GUST_KMH).cast("int")))

    # NWS alerts (IEM archive; 0 when no alert was in effect during voting hours)
    al = silver(spark, "nc_alerts_election_windows").select("county_fips", "date", *ALERTS)
    df = df.join(al, ["county_fips", "date"], "left").fillna(0, ALERTS)

    # road accidents (US Accidents ends March 2023: none for 2024)
    acc = silver(spark, "nc_accidents_election_windows").select("county_fips", "date", "accidents",
                                                                  "accidents_severe", "accidents_rel")
    df = (df.join(acc, ["county_fips", "date"], "left")
          .withColumn("has_accident_data", F.col("accidents_rel").isNotNull().cast("int")))

    # Helene (2024 test scenario, not a training feature)
    cl = silver(spark, "nc_road_closures_daily")
    hit = cl.groupBy("county_fips").agg(F.sum("closures_new").alias("_new")).where("_new >= 5").select("county_fips")
    df = (df.join(cl.select("county_fips", "date", "closures_active"), ["county_fips", "date"], "left")
          .fillna(0, ["closures_active"])
          .join(hit.withColumn("helene_county", F.lit(1)), "county_fips", "left").fillna(0, ["helene_county"]))

    # county context from the ACS release published before the election
    df = attach_acs(df, acs_features(spark), "election", ACS_M2, ["log_pop", "median_age", "pct_bachelor_plus"])
    df = df.withColumn("ballot_kind", F.lit("early")).withColumn("is_election_day", F.lit(0))

    # election-day rows: same county x party x election-day features, target = election-day voters
    ed = with_nc_fips(silver(spark, "nc_election_day_votes"), lookup, "nc_election_day_votes")
    ed = ed.select(F.col("election").cast("int").alias("election"), "county_fips", "party",
                   F.col("n_voters").cast("long").alias("_ed"))
    ed_elections = [r.election for r in ed.select("election").distinct().collect()]
    base = df.where((F.col("date") == F.col("eday")) & F.col("election").isin(ed_elections))
    ed_rows = (base.drop("n_ballots", "n_in_person", "n_mail", "ballot_kind", "is_election_day")
               .join(ed, ["election", "county_fips", "party"], "left").fillna(0, ["_ed"])
               .withColumn("n_ballots", F.col("_ed")).withColumn("n_in_person", F.col("_ed"))
               .withColumn("n_mail", F.lit(0).cast("long")).drop("_ed")
               .withColumn("ballot_kind", F.lit("election_day")).withColumn("is_election_day", F.lit(1))
               .withColumn("one_stop_open", F.lit(0)))
    df = df.unionByName(ed_rows.select(*df.columns))

    cols = ["election", "county_fips", "date", "party", "ballot_kind", "n_ballots", "n_in_person", "n_mail",
            "days_to_election", "day_of_week", "is_weekend", "one_stop_open", "days_since_one_stop_start",
            "is_last_one_stop_day", "is_midterm", "is_election_day",
            "precipitation_sum", "rain_sum", "snowfall_sum", "temperature_2m_max", "temperature_2m_min",
            "wind_gusts_10m_max", "heavy_rain", "strong_gusts", *ALERTS,
            "accidents", "accidents_severe", "accidents_rel", "has_accident_data",
            "closures_active", "helene_county", "acs_year", "log_pop", "median_age", "pct_bachelor_plus"]
    return df.select(*cols).orderBy("election", "county_fips", "date", "party", "ballot_kind")


# ====================================================================== checks and output
def check(name: str, df: DataFrame, keys: list[str]) -> bool:
    n = df.count()
    dup = n - df.select(*keys).distinct().count()
    num = [c for c, t in df.dtypes if t in ("double", "float")]
    n_nan = df.select(*[F.sum(F.isnan(c).cast("int")).alias(c) for c in num]).first() if num else None
    nan_total = sum(v or 0 for v in n_nan) if n_nan else 0
    nulls = df.select(*[F.sum(F.col(c).isNull().cast("int")).alias(c) for c in df.columns]).first().asDict()
    miss = ", ".join(f"{c} {v:,}" for c, v in nulls.items() if v)
    say(f"### {name}")
    say()
    say(f"- Rows: {n:,}; duplicated keys ({', '.join(keys)}): {dup}; NaN/inf-like values: {nan_total}")
    say(f"- Missing values: {miss or 'none'}")
    say()
    return dup == 0 and nan_total == 0


def save(df: DataFrame, name: str, partition: str | None = None) -> None:
    w = df.write.format(lake_format()).mode("overwrite").option("overwriteSchema", "true")
    if partition:
        w = w.partitionBy(partition)
    w.save(lake_path("lakehouse", "gold", name))


def to_csv(df: DataFrame, name: str) -> None:
    out = ROOT / "data" / "gold"
    out.mkdir(parents=True, exist_ok=True)
    pdf = df.toPandas()
    if "date" in pdf:
        pdf["date"] = pdf["date"].astype(str)
    pdf.to_csv(out / f"{name}.csv", index=False)


def main() -> int:
    spark = get_spark("build_gold")
    say("# Gold layer (Spark)")
    say()
    say(f"Generated by `src/batch/build_gold.py` at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC; "
        f"tables at `{lake_path('lakehouse', 'gold')}`.")
    say()
    m1, m1_now = build_model1(spark)
    m1, m1_now = m1.cache(), m1_now.cache()   # built once, reused by the checks, the save and the CSV export
    m2 = build_model2(spark).cache()
    say()
    say("## Checks")
    say()
    ok = check("model1_county - US county x election", m1, ["county_fips", "year"])
    ok &= check("model1_nowcast - US county, next election", m1_now, ["county_fips"])
    ok &= check("model2_nc_daily - NC county x day x party x ballot kind", m2,
                ["election", "county_fips", "date", "party", "ballot_kind"])
    per = (m2.groupBy("election", "ballot_kind").agg(F.count("*").alias("rows"), F.countDistinct("county_fips").alias("counties"),
                                                      F.countDistinct("date").alias("days"), F.sum("n_ballots").alias("ballots"))
           .orderBy("election", "ballot_kind").collect())
    say("| election | kind | rows | counties | days | ballots |")
    say("|---|---|---:|---:|---:|---:|")
    for r in per:
        say(f"| {r.election} | {r.ballot_kind} | {r.rows:,} | {r.counties} | {r.days} | {r.ballots:,} |")
    say()
    yrs = m1.groupBy("year").count().orderBy("year").collect()
    say("- Model 1 counties per year: " + "; ".join(f"{r.year}: {r['count']:,}" for r in yrs)
        + f"; nowcast: {m1_now.count():,}")

    save(m1, "model1_county")
    save(m1_now, "model1_nowcast")
    save(m2, "model2_nc_daily", "election")
    to_csv(m1, "model1_county")
    to_csv(m1_now, "model1_nowcast")
    to_csv(m2.where("ballot_kind = 'early'").drop("ballot_kind", "is_election_day"), "model2_nc_daily")
    to_csv(m2.where("ballot_kind = 'election_day'"), "model2_nc_election_day")
    spark.stop()

    (ROOT / "reports" / "gold_summary.md").write_text("\n".join(summary) + "\n", encoding="utf-8")
    print("Saved reports/gold_summary.md and data/gold/*.csv", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
