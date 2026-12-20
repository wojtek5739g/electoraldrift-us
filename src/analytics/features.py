"""Final pre-processing for Milestone 3: builds the model-ready feature tables (gold layer).

Outputs
    data/gold/model2_nc_daily.csv     - Model 2: NC county x day x registration party, 4 elections
    data/gold/model1_county.csv       - Model 1: US county x election year (2016, 2020, 2024)
    reports/features_summary.md       - feature dictionary, row counts and quality checks

Rules
    * Only information available before election day is used as a feature (no look-ahead).
    * Model 2 rows cover the 47-day window ending on election day (the weather window).
    * County-level averages of the target (e.g. a county's usual number of ballots) are NOT stored
      here; the models compute them inside each cross-validation fold to avoid leakage.

Run from the repository root:  python src/analytics/features.py
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
SILVER, BRONZE, REFERENCE = (ROOT / "data" / d for d in ("silver", "bronze", "reference"))
GOLD = ROOT / "data" / "gold"
SUMMARY = ROOT / "reports" / "features_summary.md"

ELECTIONS = {2016: "2016-11-08", 2020: "2020-11-03", 2022: "2022-11-08", 2024: "2024-11-05"}
WINDOW_DAYS = 47
PARTIES = ["DEM", "REP", "UNA", "OTHER"]
HEAVY_RAIN_MM = 10.0
STRONG_GUST_KMH = 50.0
# ACS 5-year release published before each election (2016: no earlier release in the data,
# so the 2016 release is used as an approximation - documented limitation)
ACS_FOR_ELECTION = {2016: 2016, 2020: 2016, 2024: 2020}
UNEMP_MONTH = 8  # August: county LAUS data for this month is published before election day
# MEDSL codes that do not match Census counties: Oglala Lakota SD was renumbered; Kansas City MO is
# reported separately (code 2938000 until 2020, 36000 in 2024) and is added to Jackson County
FIPS_FIXES = {"46113": "46102", "2938000": "29095", "36000": "29095"}

out: list[str] = []


def say(text: str = "") -> None:
    print(text)
    out.append(text)


# ======================================================================== Model 2
def nc_lookup() -> dict[str, str]:
    ref = pd.read_csv(REFERENCE / "county_centroids.csv", dtype={"county_fips": str})
    ref = ref[ref.state == "NC"]
    return dict(zip(ref.name.str.replace(" County", "", regex=False).str.upper(), ref.county_fips))


def early_votes() -> pd.DataFrame:
    """Accepted early ballots per county x day x party, split into in-person and mail."""
    lookup = nc_lookup()
    frames = []
    for year, eday in ELECTIONS.items():
        v = pd.read_csv(SILVER / f"nc_early_votes_daily_{eday.replace('-', '')}.csv")
        v["election"] = year
        frames.append(v)
    v = pd.concat(frames, ignore_index=True)
    v["county_fips"] = v.county_desc.str.upper().str.strip().map(lookup)
    if v.county_fips.isna().any():
        raise ValueError(f"Unmatched NC counties: {v[v.county_fips.isna()].county_desc.unique()}")
    v["ballot_type"] = np.where(v.ballot_req_type == "MAIL", "n_mail", "n_in_person")
    v["party"] = v.voter_party_code.where(v.voter_party_code.isin(PARTIES[:3]), "OTHER")
    v["date"] = pd.to_datetime(v.date)
    agg = (v.groupby(["election", "county_fips", "date", "party", "ballot_type"]).n_ballots.sum()
           .unstack("ballot_type", fill_value=0).reset_index())
    return agg


def weather() -> pd.DataFrame:
    frames = []
    for year in ELECTIONS:
        w = pd.read_csv(next(SILVER.glob(f"weather_daily_NC_{year}-*.csv")), dtype={"county_fips": str})
        w["election"] = year
        frames.append(w)
    w = pd.concat(frames, ignore_index=True)
    w["date"] = pd.to_datetime(w.date)
    return w


def build_model2() -> pd.DataFrame:
    w = weather()
    # full grid: every county x day in the window x party (days without ballots get 0)
    grid = w[["election", "county_fips", "date"]].drop_duplicates()
    grid = grid.merge(pd.DataFrame({"party": PARTIES}), how="cross")
    df = grid.merge(early_votes(), on=["election", "county_fips", "date", "party"], how="left")
    df[["n_in_person", "n_mail"]] = df[["n_in_person", "n_mail"]].fillna(0).astype(int)
    df["n_ballots"] = df.n_in_person + df.n_mail  # target

    # --- calendar features (known in advance from the official schedule)
    df["eday"] = pd.to_datetime(df.election.map(ELECTIONS))
    df["days_to_election"] = (df.eday - df.date).dt.days
    df["day_of_week"] = df.date.dt.dayofweek  # 0 = Monday
    df["is_weekend"] = (df.day_of_week >= 5).astype(int)
    statewide_ip = df.groupby(["election", "date"]).n_in_person.transform("sum")
    df["one_stop_open"] = (statewide_ip > 0).astype(int)  # in-person sites open that day
    first = df[df.one_stop_open == 1].groupby("election").date.min()
    df["days_since_one_stop_start"] = (df.date - df.election.map(first)).dt.days.clip(lower=-1)
    last = df[df.one_stop_open == 1].groupby("election").date.max()
    df["is_last_one_stop_day"] = (df.date == df.election.map(last)).astype(int)
    df["is_midterm"] = (df.election == 2022).astype(int)

    # --- weather
    df = df.merge(w.drop(columns=["weather_code"]), on=["election", "county_fips", "date"], how="left")
    df["heavy_rain"] = (df.precipitation_sum >= HEAVY_RAIN_MM).astype(int)
    df["strong_gusts"] = (df.wind_gusts_10m_max >= STRONG_GUST_KMH).astype(int)

    # --- road accidents (US Accidents ends March 2023: no values for 2024)
    acc = pd.read_csv(SILVER / "nc_accidents_election_windows.csv", dtype={"county_fips": str})
    acc["date"] = pd.to_datetime(acc.date)
    df = df.merge(acc[["county_fips", "date", "accidents", "accidents_severe", "accidents_rel"]],
                  on=["county_fips", "date"], how="left")
    df["has_accident_data"] = df.accidents_rel.notna().astype(int)

    # --- Helene (2024 only; used for the separate test scenario, not as a training feature)
    cl = pd.read_csv(SILVER / "nc_road_closures_daily_2024-09-20_2024-11-05.csv", dtype={"county_fips": str})
    cl["date"] = pd.to_datetime(cl.date)
    df = df.merge(cl[["county_fips", "date", "closures_active"]], on=["county_fips", "date"], how="left")
    df["closures_active"] = df.closures_active.fillna(0).astype(int)
    hit = cl.groupby("county_fips").closures_new.sum()
    df["helene_county"] = df.county_fips.isin(hit[hit >= 5].index).astype(int)

    # --- county context (structural, from the ACS release available before the election)
    acs = acs_features()
    df["acs_year"] = df.election.map({2016: 2016, 2020: 2016, 2022: 2020, 2024: 2020})
    df = df.merge(acs[["county_fips", "acs_year", "log_pop", "median_age", "pct_bachelor_plus"]],
                  on=["county_fips", "acs_year"], how="left")

    cols = ["election", "county_fips", "date", "party", "n_ballots", "n_in_person", "n_mail",
            "days_to_election", "day_of_week", "is_weekend", "one_stop_open", "days_since_one_stop_start",
            "is_last_one_stop_day", "is_midterm",
            "precipitation_sum", "rain_sum", "snowfall_sum", "temperature_2m_max", "temperature_2m_min",
            "wind_gusts_10m_max", "heavy_rain", "strong_gusts",
            "accidents", "accidents_severe", "accidents_rel", "has_accident_data",
            "closures_active", "helene_county", "log_pop", "median_age", "pct_bachelor_plus"]
    df = df[cols].sort_values(["election", "county_fips", "date", "party"]).reset_index(drop=True)
    df["date"] = df.date.dt.strftime("%Y-%m-%d")
    return df


# ======================================================================== Model 1
def acs_features() -> pd.DataFrame:
    frames = []
    for y in (2016, 2020, 2024):
        a = pd.read_csv(SILVER / f"census_acs_{y}.csv", dtype={"county_fips": str})
        frames.append(a)
    a = pd.concat(frames, ignore_index=True)
    a["log_pop"] = np.log(a.total_pop)
    a["pct_bachelor_plus"] = (a.edu_bachelors + a.edu_masters + a.edu_professional + a.edu_doctorate) / a.edu_pop_25plus
    a["pct_transit"] = a.commuters_public_transit / a.commuters_total
    a["unemp_rate_acs"] = a.unemployed / a.civilian_labor_force
    a["log_income"] = np.log(a.median_hh_income)
    return a[["county_fips", "acs_year", "log_pop", "median_age", "log_income", "pct_bachelor_plus",
              "pct_transit", "unemp_rate_acs"]]


def returns() -> pd.DataFrame:
    """MEDSL -> county x year: two-party margin and total votes (same rules as eda.py)."""
    m = pd.read_csv(BRONZE / "medsl" / "countypres_2000-2024.csv", dtype={"county_fips": str})
    m = m.dropna(subset=["county_fips"])
    m = m[m.state_po != "AK"]
    m["county_fips"] = m.county_fips.str.zfill(5).replace(FIPS_FIXES)
    has_total = m.groupby(["year", "county_fips"])["mode"].transform(lambda s: (s == "TOTAL").any())
    m = m[(m["mode"] == "TOTAL") | ~has_total]
    votes = m.groupby(["year", "county_fips", "party"]).candidatevotes.sum().unstack("party").fillna(0)
    r = pd.DataFrame({"dem": votes["DEMOCRAT"], "rep": votes["REPUBLICAN"],
                      "total": m.groupby(["year", "county_fips"]).candidatevotes.sum()}).reset_index()
    r["margin"] = (r.dem - r.rep) / (r.dem + r.rep)
    r["log_votes"] = np.log(r.total.where(r.total > 0))
    r["state_po"] = r.county_fips.map(m.drop_duplicates("county_fips").set_index("county_fips").state_po)
    return r


def unemployment() -> pd.DataFrame:
    u = pd.read_csv(SILVER / "unemployment_county_monthly.csv", dtype={"county_fips": str},
                    usecols=["county_fips", "year", "month", "unemp_rate"])
    u = u[u.month == UNEMP_MONTH]
    cur = u.rename(columns={"unemp_rate": "unemp_rate_aug"})
    prev = u.assign(year=u.year + 1).rename(columns={"unemp_rate": "unemp_prev"})
    cur = cur.merge(prev[["county_fips", "year", "unemp_prev"]], on=["county_fips", "year"], how="left")
    cur["unemp_change_12m"] = cur.unemp_rate_aug - cur.unemp_prev
    return cur[["county_fips", "year", "unemp_rate_aug", "unemp_change_12m"]]


def build_model1() -> pd.DataFrame:
    r = returns()
    wide_m = r.pivot(index="county_fips", columns="year", values="margin")
    wide_v = r.pivot(index="county_fips", columns="year", values="log_votes")
    rows = []
    for y in (2016, 2020, 2024):
        d = pd.DataFrame({
            "county_fips": wide_m.index, "year": y,
            "margin": wide_m[y].values,                          # actual result (for evaluation)
            "margin_lag1": wide_m[y - 4].values,                 # previous election
            "margin_lag2": wide_m[y - 8].values,
            "swing_lag1": (wide_m[y - 4] - wide_m[y - 8]).values,  # previous swing
            "log_votes_lag1": wide_v[y - 4].values,
            "swing": (wide_m[y] - wide_m[y - 4]).values,          # target 1
            "turnout_change": (wide_v[y] - wide_v[y - 4]).values,  # target 2 (log change of votes)
        })
        rows.append(d)
    df = pd.concat(rows, ignore_index=True)
    df["state_po"] = df.county_fips.map(r.drop_duplicates("county_fips").set_index("county_fips").state_po)

    acs = acs_features()
    df["acs_year"] = df.year.map(ACS_FOR_ELECTION)
    df = df.merge(acs, on=["county_fips", "acs_year"], how="left")
    # Connecticut: ACS 2024/2020 releases may use planning regions - fall back to the latest county release
    miss = df.log_pop.isna()
    if miss.any():
        fallback = acs.sort_values("acs_year").drop_duplicates("county_fips", keep="last").drop(columns="acs_year")
        fill = df.loc[miss, ["county_fips"]].merge(fallback, on="county_fips", how="left")
        for c in fallback.columns.drop("county_fips"):
            df.loc[miss, c] = fill[c].values
    df = df.merge(unemployment(), on=["county_fips", "year"], how="left")
    df = df.dropna(subset=["margin", "margin_lag1"]).reset_index(drop=True)
    return df


# ======================================================================== checks and summary
def check(name: str, df: pd.DataFrame, keys: list[str], features: list[str]) -> None:
    dup = int(df.duplicated(keys).sum())
    say(f"### {name}")
    say()
    say(f"- Rows: {len(df):,}; duplicated keys ({', '.join(keys)}): {dup}")
    num = df[features].select_dtypes("number")
    n_inf = int(np.isinf(num).sum().sum())
    say(f"- Infinite values: {n_inf}")
    miss = df[features].isna().sum()
    miss = miss[miss > 0]
    if len(miss):
        say("- Missing values (rows): " + ", ".join(f"{c} {v:,}" for c, v in miss.items()))
    else:
        say("- Missing values: none")
    if dup or n_inf:
        raise ValueError(f"{name}: duplicated keys or infinite values")


def main() -> None:
    GOLD.mkdir(parents=True, exist_ok=True)
    say("# ElectoralDrift US - Feature tables (Milestone 3)")
    say()
    say("Generated by `src/analytics/features.py`. Tables are written to `data/gold/`.")
    say()

    m2 = build_model2()
    m2.to_csv(GOLD / "model2_nc_daily.csv", index=False)
    m1 = build_model1()
    m1.to_csv(GOLD / "model1_county.csv", index=False)

    say("## Quality checks")
    say()
    check("Model 2 - NC county x day x party", m2, ["election", "county_fips", "date", "party"], list(m2.columns))
    per = m2.groupby("election").agg(rows=("n_ballots", "size"), counties=("county_fips", "nunique"),
                                     days=("date", "nunique"), ballots=("n_ballots", "sum"))
    say("- Per election: " + "; ".join(f"{y}: {r.rows:,} rows, {r.counties} counties, {r.days} days, "
                                       f"{r.ballots:,} ballots in window" for y, r in per.iterrows()))
    say(f"- Rows with zero ballots: {(m2.n_ballots == 0).mean():.0%} (days before in-person voting, Sundays, "
        "small parties) - the count model must handle many zeros.")
    say(f"- accidents_rel is missing for all of 2024 ({(m2[m2.election == 2024].accidents_rel.isna()).mean():.0%}) "
        "because US Accidents ends in March 2023; models with this feature are trained and tested on 2016-2022.")
    say()
    check("Model 1 - US county x election", m1, ["county_fips", "year"],
          [c for c in m1.columns if c not in ("county_fips", "state_po")])
    say("- Per year: " + "; ".join(f"{y}: {n:,} counties" for y, n in m1.groupby("year").size().items()))
    say()

    say("## Feature dictionary")
    say()
    say("### Model 2 (`model2_nc_daily.csv`) - one row per county, day and registration party")
    say()
    say("| Column | Role | Definition |")
    say("|---|---|---|")
    for c, role, d in [
        ("n_ballots", "target", "accepted early ballots returned that day (in-person + mail)"),
        ("n_in_person, n_mail", "target parts", "split of n_ballots by ballot type"),
        ("party", "key", "registration party: DEM, REP, UNA, OTHER (all smaller parties)"),
        ("days_to_election", "calendar", "days until election day (0..46)"),
        ("day_of_week, is_weekend", "calendar", "0 = Monday; Saturday/Sunday flag"),
        ("one_stop_open", "calendar", "1 if in-person early-voting sites are open that day (statewide schedule)"),
        ("days_since_one_stop_start", "calendar", "days since the first in-person day (-1 before it)"),
        ("is_last_one_stop_day", "calendar", "last in-person day (Saturday before the election)"),
        ("is_midterm", "calendar", "1 for 2022"),
        ("precipitation_sum, rain_sum, snowfall_sum", "weather", "daily totals in mm/cm (Open-Meteo, county centroid)"),
        ("temperature_2m_max/min, wind_gusts_10m_max", "weather", "daily extremes (deg C, km/h)"),
        ("heavy_rain, strong_gusts", "weather", f"precipitation >= {HEAVY_RAIN_MM:.0f} mm; gusts >= {STRONG_GUST_KMH:.0f} km/h"),
        ("accidents, accidents_severe", "accidents", "accident count that day (all / severity 3-4)"),
        ("accidents_rel", "accidents", "(accidents + 0.5) / (120-day county baseline + 0.5)"),
        ("has_accident_data", "accidents", "0 for 2024 (no historical source)"),
        ("closures_active, helene_county", "scenario", "Helene road closures that day; county with >= 5 closures (2024 test scenario only)"),
        ("log_pop, median_age, pct_bachelor_plus", "context", "county structure from the last ACS release before the election"),
    ]:
        say(f"| {c} | {role} | {d} |")
    say()
    say("### Model 1 (`model1_county.csv`) - one row per US county and election (2016, 2020, 2024)")
    say()
    say("| Column | Role | Definition |")
    say("|---|---|---|")
    for c, role, d in [
        ("swing", "target", "change in two-party margin (D-R)/(D+R) vs the previous election"),
        ("turnout_change", "target", "log change in total presidential votes vs the previous election"),
        ("margin", "evaluation", "actual margin = margin_lag1 + swing (to score counties, states, electoral votes)"),
        ("margin_lag1, margin_lag2", "history", "margin 4 and 8 years earlier"),
        ("swing_lag1", "history", "previous swing (margin_lag1 - margin_lag2)"),
        ("log_votes_lag1", "history", "log total votes in the previous election (county size)"),
        ("log_pop, median_age, log_income, pct_bachelor_plus, pct_transit, unemp_rate_acs", "structure",
         "ACS 5-year: 2016 release for 2016 and 2020, 2020 release for 2024"),
        ("unemp_rate_aug, unemp_change_12m", "economy", "BLS LAUS August rate and change vs August a year before"),
        ("state_po", "group", "state, used for grouping and state-level aggregation"),
    ]:
        say(f"| {c} | {role} | {d} |")
    say()
    say("## Pre-processing decisions (changes vs Milestone 2)")
    say()
    for t in [
        "Ballot type labels harmonised: ONE-STOP (2016-2022) and EARLY VOTING (2024) -> in-person.",
        "Registration parties other than DEM, REP and UNA merged into OTHER (each below 1% of ballots).",
        "Full county x day x party grid: days without ballots are stored as 0 instead of being absent.",
        "Model 2 window limited to the 47 days ending on election day (the weather window); earlier mail ballots dropped.",
        "MEDSL: TOTAL rows used where present, otherwise vote modes summed (2020, 2024); FIPS codes zero-padded; "
        "Oglala Lakota SD recoded 46113 -> 46102; Kansas City MO (codes 2938000 and 36000) added to Jackson "
        "County; Alaska excluded "
        "(results reported by election district).",
        "No look-ahead: ACS release published before each election; unemployment from August instead of October "
        "(October county data is published after election day).",
        "Connecticut: ACS values from the latest release that still uses counties; BLS publishes Connecticut "
        "unemployment only by planning region, so unemp_rate_aug is left missing there (tree models accept "
        "missing values). One Texas county has no ACS median income and is handled the same way.",
        "Target encodings (e.g. a county's usual daily ballots) are computed inside each training fold, not stored.",
    ]:
        say(f"- {t}")
    SUMMARY.write_text("\n".join(out) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
