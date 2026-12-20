"""Exploratory data analysis for Milestone 3.

Reads the silver tables (and the MEDSL county returns from bronze) and writes:
    reports/figures/eda/*.png   - figures used in the report
    reports/eda_summary.md      - data inventory and the numbers quoted in the report

Run from the repository root:  python src/analytics/eda.py
"""
from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
SILVER, BRONZE, REFERENCE = DATA / "silver", DATA / "bronze", DATA / "reference"
FIG = ROOT / "reports" / "figures" / "eda"
SUMMARY = ROOT / "reports" / "eda_summary.md"

ELECTIONS = {2016: "2016-11-08", 2020: "2020-11-03", 2022: "2022-11-08", 2024: "2024-11-05"}
WINDOW_DAYS = 47  # weather and accident windows end on election day
COLORS = {2016: "#4C72B0", 2020: "#DD8452", 2022: "#55A868", 2024: "#C44E52"}
PARTY_COLORS = {"DEM": "#3B6FB6", "REP": "#C8102E", "UNA": "#8C8C8C", "OTHER": "#E0A526"}
plt.rcParams.update({"figure.dpi": 120, "savefig.dpi": 150, "axes.spines.top": False,
                     "axes.spines.right": False, "axes.grid": True, "grid.alpha": 0.3,
                     "font.size": 10})
lines: list[str] = []  # markdown summary


def say(text: str = "") -> None:
    print(text)
    lines.append(text)


def save(fig, name: str) -> None:
    fig.tight_layout()
    fig.savefig(FIG / name, bbox_inches="tight")
    plt.close(fig)
    say(f"![{name}](figures/eda/{name})")
    say()


# ---------------------------------------------------------------- loading and harmonisation
def nc_lookup() -> dict[str, str]:
    ref = pd.read_csv(REFERENCE / "county_centroids.csv", dtype={"county_fips": str})
    ref = ref[ref.state == "NC"]
    return dict(zip(ref.name.str.replace(" County", "", regex=False).str.upper(), ref.county_fips))


def load_early_votes() -> pd.DataFrame:
    """County x day x party x ballot type for the four elections, harmonised."""
    lookup = nc_lookup()
    frames = []
    for year, eday in ELECTIONS.items():
        v = pd.read_csv(SILVER / f"nc_early_votes_daily_{eday.replace('-', '')}.csv")
        v["election"] = year
        frames.append(v)
    v = pd.concat(frames, ignore_index=True)
    v["county_desc"] = v.county_desc.str.upper().str.strip()
    v["county_fips"] = v.county_desc.map(lookup)
    # 2016-2022 files call in-person early voting "ONE-STOP", the 2024 file "EARLY VOTING"
    v["ballot_type"] = v.ballot_req_type.replace({"ONE-STOP": "IN_PERSON", "EARLY VOTING": "IN_PERSON"})
    v["party"] = v.voter_party_code.where(v.voter_party_code.isin(["DEM", "REP", "UNA"]), "OTHER")
    v["date"] = pd.to_datetime(v.date)
    v["eday"] = pd.to_datetime(v.election.map(ELECTIONS))
    v["days_to_election"] = (v.eday - v.date).dt.days
    return v


def load_weather() -> pd.DataFrame:
    frames = []
    for year in ELECTIONS:
        path = next(SILVER.glob(f"weather_daily_NC_{year}-*.csv"))
        w = pd.read_csv(path, dtype={"county_fips": str})
        w["election"] = year
        frames.append(w)
    w = pd.concat(frames, ignore_index=True)
    w["date"] = pd.to_datetime(w.date)
    return w


def load_accidents() -> pd.DataFrame:
    a = pd.read_csv(SILVER / "nc_accidents_election_windows.csv", dtype={"county_fips": str})
    a["date"] = pd.to_datetime(a.date)
    return a


def load_returns() -> pd.DataFrame:
    """MEDSL presidential returns -> one row per county and year with the two-party margin.

    2020 and 2024 also report votes by mode (early, election day, ...); the TOTAL row is used
    where it exists, otherwise the modes are summed. Alaska reports by election district rather
    than borough and is excluded.
    """
    m = pd.read_csv(BRONZE / "medsl" / "countypres_2000-2024.csv", dtype={"county_fips": str})
    m = m.dropna(subset=["county_fips"])
    m = m[m.state_po != "AK"]
    m["county_fips"] = m.county_fips.str.zfill(5)
    # code fixes so that returns join to Census tables: Oglala Lakota County SD was renumbered
    # (46113 -> 46102); MEDSL reports Kansas City MO separately (2938000, 36000 in 2024), it is added
    # to Jackson County
    m["county_fips"] = m.county_fips.replace({"46113": "46102", "2938000": "29095", "36000": "29095"})
    has_total = m.groupby(["year", "county_fips"])["mode"].transform(lambda s: (s == "TOTAL").any())
    m = m[(m["mode"] == "TOTAL") | ~has_total]
    votes = (m.groupby(["year", "county_fips", "party"])["candidatevotes"].sum()
             .unstack("party").fillna(0))
    total = m.groupby(["year", "county_fips"])["candidatevotes"].sum()
    out = pd.DataFrame({"dem": votes["DEMOCRAT"], "rep": votes["REPUBLICAN"], "total": total})
    out = out.reset_index()
    out["state_po"] = out.county_fips.map(m.drop_duplicates("county_fips").set_index("county_fips").state_po)
    out["margin"] = (out.dem - out.rep) / (out.dem + out.rep)  # two-party D-R margin
    out["turnout_votes"] = out.total
    return out


# ---------------------------------------------------------------- 1. inventory
def inventory(v, w, a, r) -> None:
    say("## 1. Data inventory")
    say()
    acs = pd.concat([pd.read_csv(SILVER / f"census_acs_{y}.csv", dtype={"county_fips": str})
                     for y in (2016, 2020, 2024)])
    unemp = pd.read_csv(SILVER / "unemployment_election_features.csv", dtype={"county_fips": str})
    closures = pd.read_csv(SILVER / "nc_road_closures_daily_2024-09-20_2024-11-05.csv")
    rows = [
        ("NC early votes (aggregated)", len(v), f"{v.date.min():%Y-%m-%d} .. {v.date.max():%Y-%m-%d}",
         "county x day x party x ballot type", v.isna().mean().max()),
        ("NC weather (Open-Meteo)", len(w), "4 windows of 47 days", "county x day", w.isna().mean().max()),
        ("NC accidents (US Accidents)", len(a), "3 windows of 47 days (2016-2022)", "county x day",
         a.isna().mean().max()),
        ("NC road closures (Helene)", len(closures), "2024-09-20 .. 2024-11-05", "county x day",
         closures.isna().mean().max()),
        ("County returns (MEDSL)", len(r), f"{r.year.min()}..{r.year.max()} (7 elections)", "county x year",
         r.margin.isna().mean()),
        ("Census ACS 5-year", len(acs), "2016, 2020, 2024", "county x year", acs.isna().mean().max()),
        ("Unemployment (BLS LAUS)", len(unemp), "2000..2024 (election years)", "county x year",
         unemp.isna().mean().max()),
    ]
    say("| Table | Rows | Period | Grain | Max. share missing in a column |")
    say("|---|---:|---|---|---:|")
    for name, n, period, grain, miss in rows:
        say(f"| {name} | {n:,} | {period} | {grain} | {miss:.1%} |")
    say()
    say(f"- Early-vote rows without a county match: {v.county_fips.isna().sum()} "
        f"({v.county_desc.nunique()} county names, 100 NC counties expected).")
    say(f"- Accepted early ballots per election: " +
        ", ".join(f"{y}: {n:,}" for y, n in v.groupby('election').n_ballots.sum().items()))
    say(f"- Counties with returns per year: " +
        ", ".join(f"{y}: {n}" for y, n in r.groupby('year').county_fips.nunique().items()))
    acs_fips = set(acs[acs.acs_year == 2024].county_fips)
    miss = sorted(set(r[r.year == 2024].county_fips) - acs_fips)
    say(f"- 2024 return counties without ACS 2024 data: {len(miss)} "
        f"(states: {', '.join(sorted(r[r.county_fips.isin(miss)].state_po.unique()))}); "
        "Connecticut publishes ACS 2024 by planning region instead of its 8 counties, so the 2020 ACS "
        "values are used for Connecticut.")
    say()


# ---------------------------------------------------------------- 2. early votes
def early_vote_figures(v) -> None:
    say("## 2. North Carolina early votes")
    say()
    day = v.groupby(["election", "days_to_election", "ballot_type"]).n_ballots.sum().unstack(fill_value=0)
    fig, axes = plt.subplots(1, 2, figsize=(11, 4), sharey=False)
    for year in ELECTIONS:
        d = day.loc[year].reindex(range(0, 60), fill_value=0)
        axes[0].plot(d.index, d.IN_PERSON / 1e3, color=COLORS[year], label=str(year))
        axes[1].plot(d.index, d.MAIL / 1e3, color=COLORS[year], label=str(year))
    for ax, title in zip(axes, ["In-person early votes (one-stop)", "Mail ballots returned"]):
        ax.invert_xaxis()
        ax.set_xlabel("Days before election day")
        ax.set_ylabel("Ballots per day (thousands)")
        ax.set_title(title)
    axes[0].set_xlim(22, -1)  # in-person voting only exists in the last ~3 weeks
    axes[0].legend(title="Election", loc="lower left")
    save(fig, "fig01_nc_daily_ballots.png")

    ip = v[v.ballot_type == "IN_PERSON"]
    span = ip.groupby("election").days_to_election.agg(["max", "min"])
    share = v.groupby(["election", "ballot_type"]).n_ballots.sum().unstack()
    share = share.IN_PERSON / share.sum(axis=1)
    say("- The calendar dominates: in-person early voting exists only in the one-stop period "
        "(first day: " + ", ".join(f"{y}: {int(r['max'])} days before" for y, r in span.iterrows()) +
        "), it peaks in the last days and drops on weekends.")
    say("- Share of in-person ballots among early votes: " +
        ", ".join(f"{y}: {s:.0%}" for y, s in share.items()) + ". 2020 (COVID) had far more mail ballots.")
    say()

    p = v.groupby(["election", "party"]).n_ballots.sum().unstack()
    p = p.div(p.sum(axis=1), axis=0)[["DEM", "REP", "UNA", "OTHER"]]
    fig, ax = plt.subplots(figsize=(6.5, 3.5))
    left = np.zeros(len(p))
    for party in p.columns:
        ax.barh(p.index.astype(str), p[party], left=left, color=PARTY_COLORS[party], label=party)
        for i, (val, l) in enumerate(zip(p[party], left)):
            if val > 0.06:
                ax.text(l + val / 2, i, f"{val:.0%}", ha="center", va="center", color="white", fontsize=9)
        left += p[party].values
    ax.set_xlabel("Share of accepted early ballots")
    ax.set_title("Early ballots by party of registration")
    ax.legend(ncol=4, loc="lower center", bbox_to_anchor=(0.5, -0.45), frameon=False)
    ax.grid(False)
    save(fig, "fig02_nc_party_shares.png")
    say("- Unaffiliated voters grow in every election; Democrats lose their early-vote lead by 2024. "
        "This is why Model 2 predicts ballots per registration party rather than one total.")
    say()


# ---------------------------------------------------------------- 3. weather and accidents
def two_way_demean(df: pd.DataFrame, col: str, g1: str, g2: str, iters: int = 20) -> pd.Series:
    """Removes two sets of fixed effects by alternating projections."""
    x = df[col].astype(float).copy()
    for _ in range(iters):
        x = x - x.groupby(df[g1]).transform("mean")
        x = x - x.groupby(df[g2]).transform("mean")
    return x


def panel(v, w, a) -> pd.DataFrame:
    """County x day panel inside the 47-day windows: ballots, weather, accidents."""
    win = v[v.days_to_election < WINDOW_DAYS]
    bal = (win.groupby(["election", "county_fips", "date", "ballot_type"]).n_ballots.sum()
           .unstack(fill_value=0).reset_index())
    grid = w[["election", "county_fips", "date", "precipitation_sum", "wind_gusts_10m_max",
              "temperature_2m_max"]]
    p = grid.merge(bal, on=["election", "county_fips", "date"], how="left").fillna({"IN_PERSON": 0, "MAIL": 0})
    p = p.merge(a[["county_fips", "date", "accidents", "accidents_rel"]], on=["county_fips", "date"], how="left")
    p["eday"] = pd.to_datetime(p.election.map(ELECTIONS))
    p["days_to_election"] = (p.eday - p.date).dt.days
    p["ce"] = p.county_fips + "_" + p.election.astype(str)
    p["ed"] = p.election.astype(str) + "_" + p.date.dt.strftime("%Y-%m-%d")
    return p


def weather_accident_figures(p) -> None:
    say("## 3. Weather and road accidents")
    say()
    fig, axes = plt.subplots(1, 3, figsize=(12, 3.6))
    for year in ELECTIONS:
        d = p[p.election == year]
        axes[0].hist(d.precipitation_sum.clip(upper=40), bins=40, histtype="step", color=COLORS[year],
                     label=str(year), density=True)
        axes[1].hist(d.wind_gusts_10m_max, bins=40, histtype="step", color=COLORS[year], density=True)
        if year != 2024:
            axes[2].hist(d.accidents_rel.clip(upper=8), bins=40, histtype="step", color=COLORS[year],
                         density=True)
    axes[0].set(xlabel="Daily precipitation (mm, clipped at 40)", ylabel="Density", yscale="log",
                title="Precipitation")
    axes[1].set(xlabel="Max wind gust (km/h)", title="Wind gusts")
    axes[2].set(xlabel="accidents_rel (clipped at 8)", title="Accidents vs county baseline")
    axes[0].legend(title="Election")
    save(fig, "fig03_weather_accident_distributions.png")

    d = p
    wet = (d.precipitation_sum >= 10).mean()
    say(f"- Precipitation is very skewed: {(d.precipitation_sum < 1).mean():.0%} of county-days are "
        f"dry (< 1 mm), {wet:.1%} have 10 mm or more. Gusts: median "
        f"{d.wind_gusts_10m_max.median():.0f} km/h, 99th percentile {d.wind_gusts_10m_max.quantile(.99):.0f} km/h.")
    stormy = d.groupby("election").apply(lambda g: (g.wind_gusts_10m_max >= 60).mean(), include_groups=False)
    say("- Share of county-days with gusts of 60 km/h or more: " +
        ", ".join(f"{y}: {s:.1%}" for y, s in stormy.items()) +
        " (2024 includes the end of Hurricane Helene, 2016 Hurricane Matthew).")
    acc = d[d.election != 2024]
    say(f"- accidents_rel has median {acc.accidents_rel.median():.2f} and mean {acc.accidents_rel.mean():.2f}; "
        f"{(acc.accidents == 0).mean():.0%} of county-days have no recorded accident, so the feature is "
        "noisy in small counties. US Accidents ends in March 2023, so 2024 has no historical accident data.")
    say()

    # Relationship after removing calendar and county effects (within-day, across counties)
    q = p[p.IN_PERSON > 0].copy()  # one-stop days only
    q["y"] = np.log(q.IN_PERSON)
    q["y_res"] = two_way_demean(q, "y", "ce", "ed")
    q["rain_res"] = two_way_demean(q, "precipitation_sum", "ce", "ed")
    q["gust_res"] = two_way_demean(q, "wind_gusts_10m_max", "ce", "ed")
    fig, axes = plt.subplots(1, 3, figsize=(12, 3.6), sharey=True)
    specs = [("precipitation_sum", [0, 1, 5, 10, 20, 400], "Daily precipitation (mm)"),
             ("wind_gusts_10m_max", [0, 20, 30, 40, 50, 200], "Max wind gust (km/h)"),
             ("accidents_rel", [0, 0.5, 1, 1.5, 2.5, 100], "accidents_rel")]
    effects = {}
    for ax, (col, bins, label) in zip(axes, specs):
        d = q.dropna(subset=[col])
        b = pd.cut(d[col], bins, right=False)
        g = d.groupby(b, observed=True).y_res.agg(["mean", "sem", "size"])
        x = np.arange(len(g))
        ax.errorbar(x, 100 * g["mean"], yerr=196 * g["sem"], fmt="o-", capsize=3, color="#333333")
        ax.axhline(0, color="grey", lw=0.8)
        ax.set_xticks(x, [str(i) for i in g.index.astype(str)], rotation=30, fontsize=8)
        ax.set_xlabel(label)
        effects[col] = g
    axes[0].set_ylabel("In-person ballots vs expected (%)")
    fig.suptitle("In-person early votes after removing county and day effects (95% CI)", y=1.02)
    save(fig, "fig04_votes_vs_weather_accidents.png")

    def slope(xcol):
        x, y = q[xcol], q.y_res
        return (x * y).sum() / (x * x).sum()
    say(f"- After removing each county's level and each day's statewide level (calendar, weekends, "
        f"statewide weather), the within-day effects are small: {100 * slope('rain_res') * 10:+.1f}% "
        f"in-person ballots per 10 mm of rain and {100 * slope('gust_res') * 10:+.1f}% per 10 km/h of gusts. "
        f"County-day noise (residual SD {q.y_res.std():.2f} log points) is much larger than these effects, "
        "and the 95% intervals of the binned means include zero for heavy rain, strong gusts and high "
        "accident levels.")
    heavy = effects["precipitation_sum"]
    say(f"- Days with 20 mm or more: {100 * heavy['mean'].iloc[-1]:+.1f}% vs expected "
        f"({int(heavy['size'].iloc[-1])} county-days), the direction expected, but based on few days.")
    say("- Conclusion for modelling: calendar features must be in every model, and weather/accident "
        "effects must be judged against a calendar-only baseline.")
    say()


def helene_figure(v) -> None:
    say("## 4. Hurricane Helene (2024)")
    say()
    # affected counties = counties with at least 5 Helene road closures in the NCDOT list
    cl = pd.read_csv(SILVER / "nc_road_closures_daily_2024-09-20_2024-11-05.csv", dtype={"county_fips": str})
    n_new = cl.groupby("county_fips").closures_new.sum()
    hit = set(n_new[n_new >= 5].index)
    ip = v[(v.ballot_type == "IN_PERSON") & v.election.isin([2020, 2024])].copy()
    ip["helene"] = ip.county_fips.isin(hit)
    tot = ip.groupby(["election", "helene"]).n_ballots.sum().unstack()
    total_all = v[v.election.isin([2020, 2024])].copy()
    total_all["helene"] = total_all.county_fips.isin(hit)
    tot_all = total_all.groupby(["election", "helene"]).n_ballots.sum().unstack()
    ratio_ip = tot.loc[2024] / tot.loc[2020] - 1
    ratio_all = tot_all.loc[2024] / tot_all.loc[2020] - 1
    fig, ax = plt.subplots(figsize=(6, 3.5))
    x = np.arange(2)
    ax.bar(x - 0.18, 100 * ratio_all.values, 0.36, label="All early ballots", color="#8C8C8C")
    ax.bar(x + 0.18, 100 * ratio_ip.values, 0.36, label="In-person only", color="#C44E52")
    ax.set_xticks(x, ["Other counties", f"Helene counties ({len(hit)})"])
    ax.axhline(0, color="black", lw=0.8)
    ax.set_ylabel("Change 2020 -> 2024 (%)")
    ax.set_title("Early votes 2024 vs 2020")
    ax.legend(frameon=False)
    save(fig, "fig05_helene_change.png")
    say(f"- Helene counties = {len(hit)} counties with at least 5 road closures in the NCDOT list.")
    say(f"- Early ballots in the Helene counties changed by {ratio_all[True]:+.1%} from 2020 to 2024, "
        f"in the other counties by {ratio_all[False]:+.1%} (in-person only: {ratio_ip[True]:+.1%} vs "
        f"{ratio_ip[False]:+.1%}). Voters in the affected area kept voting early despite closed roads; "
        "Helene is therefore evaluated as a separate test scenario, not used as a training feature.")
    say()


# ---------------------------------------------------------------- 5. county results (Model 1)
def returns_figures(r) -> None:
    say("## 5. County presidential results (Model 1)")
    say()
    pres = r[r.year.isin([2000, 2004, 2008, 2012, 2016, 2020, 2024])].copy()
    wide = pres.pivot(index="county_fips", columns="year", values="margin")
    swing = {y: wide[y] - wide[y - 4] for y in (2008, 2012, 2016, 2020, 2024)}
    fig, axes = plt.subplots(1, 2, figsize=(11, 4))
    for y, s in swing.items():
        axes[0].hist(100 * s.dropna().clip(-30, 30), bins=60, histtype="step", label=f"{y - 4}->{y}", lw=1.2)
    axes[0].set(xlabel="Swing in D-R margin (pp, clipped at 30)", ylabel="Counties", title="County swing by cycle")
    axes[0].legend(fontsize=8)
    s20, s24 = swing[2020], swing[2024]
    both = pd.concat([s20, s24], axis=1, keys=["s20", "s24"]).dropna()
    axes[1].scatter(100 * both.s20, 100 * both.s24, s=4, alpha=0.3, color="#333333")
    axes[1].axhline(0, color="grey", lw=0.8)
    axes[1].axvline(0, color="grey", lw=0.8)
    axes[1].set(xlabel="Swing 2016->2020 (pp)", ylabel="Swing 2020->2024 (pp)", title="Is swing persistent?",
                xlim=(-25, 25), ylim=(-25, 25))
    save(fig, "fig06_county_swing.png")

    persist = wide[2024].corr(wide[2020])
    say(f"- The previous result explains almost everything: correlation of the 2020 and 2024 county margins "
        f"is {persist:.3f}. Model 1 therefore predicts the swing (change), not the level.")
    say(f"- Swing 2020->2024: median {100 * s24.median():+.1f} pp, {(s24 < 0).mean():.0%} of counties moved "
        f"towards the Republicans. Swing 2016->2020 and 2020->2024 are only weakly related "
        f"(correlation {both.s20.corr(both.s24):.2f}), so past swing alone is a poor predictor.")
    say()

    ref = pd.read_csv(REFERENCE / "county_centroids.csv", dtype={"county_fips": str})
    m = ref.merge(s24.rename("swing").reset_index(), on="county_fips")
    m = m[(m.lon > -125) & (m.lat > 24)]  # contiguous US
    fig, ax = plt.subplots(figsize=(11, 5.5))
    sc = ax.scatter(m.lon, m.lat, c=100 * m.swing.clip(-0.15, 0.15), cmap="RdBu", vmin=-15, vmax=15, s=7)
    fig.colorbar(sc, ax=ax, label="Swing 2020->2024 in D-R margin (pp)", shrink=0.7)
    ax.set_title("County swing 2020 -> 2024 (one dot per county centroid)")
    ax.set_axis_off()
    save(fig, "fig07_swing_map.png")

    acs = pd.read_csv(SILVER / "census_acs_2020.csv", dtype={"county_fips": str})
    acs["log_pop"] = np.log(acs.total_pop)
    acs["pct_bachelor_plus"] = (acs.edu_bachelors + acs.edu_masters + acs.edu_professional
                                + acs.edu_doctorate) / acs.edu_pop_25plus
    acs["pct_transit"] = acs.commuters_public_transit / acs.commuters_total
    acs["unemp_rate_acs"] = acs.unemployed / acs.civilian_labor_force
    unemp = pd.read_csv(SILVER / "unemployment_election_features.csv", dtype={"county_fips": str})
    unemp = unemp[unemp.election_year == 2024][["county_fips", "unemp_rate_oct", "unemp_change_12m"]]
    feats = ["log_pop", "median_age", "median_hh_income", "pct_bachelor_plus", "pct_transit",
             "unemp_rate_acs", "unemp_rate_oct", "unemp_change_12m"]
    df = (acs.merge(unemp, on="county_fips", how="left")
          .merge(wide[[2020]].rename(columns={2020: "margin_2020"}).reset_index(), on="county_fips")
          .merge(s24.rename("swing_2024").reset_index(), on="county_fips"))
    corr = df[feats + ["margin_2020", "swing_2024"]].corr(method="spearman").loc[feats, ["margin_2020", "swing_2024"]]
    fig, ax = plt.subplots(figsize=(6.5, 4.5))
    im = ax.imshow(corr.values, cmap="RdBu", vmin=-0.8, vmax=0.8, aspect=0.5)
    ax.set_xticks([0, 1], ["Margin\n2020", "Swing\n2020->2024"])
    ax.set_yticks(range(len(feats)), feats)
    for i in range(len(feats)):
        for j in range(2):
            ax.text(j, i, f"{corr.values[i, j]:.2f}", ha="center", va="center", fontsize=9)
    ax.grid(False)
    fig.colorbar(im, ax=ax, shrink=0.8, label="Spearman correlation")
    ax.set_title("County features (ACS 2020, BLS) vs results")
    save(fig, "fig08_feature_correlations.png")
    top = corr.swing_2024.abs().sort_values(ascending=False).head(3)
    say("- Strongest Spearman correlations with the 2024 swing: " +
        ", ".join(f"{k} ({corr.swing_2024[k]:+.2f})" for k in top.index) +
        ". Education and population size also explain the 2020 level strongly "
        f"(pct_bachelor_plus {corr.margin_2020['pct_bachelor_plus']:+.2f}, log_pop {corr.margin_2020['log_pop']:+.2f}).")
    say()


def main() -> None:
    FIG.mkdir(parents=True, exist_ok=True)
    say("# ElectoralDrift US - Exploratory Data Analysis (Milestone 3)")
    say()
    say("Generated by `src/analytics/eda.py`.")
    say()
    v, w, a, r = load_early_votes(), load_weather(), load_accidents(), load_returns()
    inventory(v, w, a, r)
    early_vote_figures(v)
    weather_accident_figures(panel(v, w, a))
    helene_figure(v)
    returns_figures(r)
    SUMMARY.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Summary -> {SUMMARY}")


if __name__ == "__main__":
    main()
