"""Nowcast for North Carolina: "the election held today".

Every day in the application is treated as election day:
  - early and mail ballots are fixed: as cast in the base election (2024), per county x registration party;
  - election-day ballots of the base election are scaled by today's weather and NWS alerts, relative to
    those on the base election day, with the Model 2 effects (data/gold/model2_nowcast_effects.csv);
    road accidents are a what-if slider only (no live accident data; base = no change);
  - each registration party votes Democratic with a probability: a statewide ecological regression over
    the 100 counties (2024), shifted per county (logit offset) so that at base weather the county reproduces
    the Model 1 margin (+ the national-swing slider).
So weather moves the margin only through who votes: if election-day voters in a county lean Republican
and rain keeps some of them home, the county margin moves towards the Democrats, and vice versa.

Sign convention: margin_pp = (rep - dem) / (dem + rep) * 100 (as in the web app; > 0 = Republican lead);
swing_pp moves every county by the same amount in that convention (> 0 = towards Republicans).

Inputs (data/gold): model1_predictions_nowcast.csv, model2_nc_daily.csv, model2_nc_election_day.csv,
model2_nowcast_effects.csv; certified 2024 county results from app/backend/assets/nc_2024_counties.geojson.

Run from the repository root:  python src/analytics/nowcast.py [--weather today.csv] [--swing-pp 1.5]
        [--rain-mm 10] [--gust-kmh 0] [--temp-c 0] [--alert flood_alert --alert wind_alert] [--accidents-rel 1]
today.csv: county_fips + any of precipitation_sum, wind_gusts_10m_max, temperature_2m_max, warning_any,
advisory_any, flood_alert, wind_alert (missing columns = as on the base election day).
Writes data/gold/nowcast_nc.csv (counties), data/gold/nowcast_nc_summary.json and reports/nowcast_nc.md.
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.optimize import brentq, lsq_linear

ROOT = Path(__file__).resolve().parents[2]
GOLD = ROOT / "data" / "gold"
REPORTS = ROOT / "reports"
GEOJSON = ROOT / "app" / "backend" / "assets" / "nc_2024_counties.geojson"
BASE_YEAR = 2024
# registration groups: OTHER (Libertarian, Green, ... ~1% of ballots) is merged into UNA, it cannot be
# estimated on its own in the ecological regression
PARTIES = ["DEM", "REP", "UNA"]
SUPPORT_BOUNDS = (0.03, 0.97)   # no group votes for one side with certainty (keeps county calibration working)
# input column -> Model 2 feature and its unit (effects are per 10 mm / 10 km/h / 10 degC; alerts 0/1)
WEATHER = {"precipitation_sum": ("precip_10mm", 10.0),
           "wind_gusts_10m_max": ("gust_10kmh", 10.0),
           "temperature_2m_max": ("temp_10c", 10.0)}
ALERTS = {"warning_any": ("warning_any", 1.0), "advisory_any": ("advisory_any", 1.0),
          "flood_alert": ("flood_alert", 1.0), "wind_alert": ("wind_alert", 1.0)}
CONDITIONS = {**WEATHER, **ALERTS}


def logit(p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def expit(x):
    return 1 / (1 + np.exp(-x))


@dataclass
class Baseline:
    counties: pd.DataFrame        # one row per county (fips, name, votes, other share, Model 1 margin, base weather)
    early: pd.DataFrame           # county x party early + mail ballots (fixed)
    eday: pd.DataFrame            # county x party election-day ballots of the base election
    effects: pd.DataFrame         # Model 2 nowcast effects (feature, coef, se)
    support: pd.Series            # statewide P(vote Democratic | registration party)


# ------------------------------------------------------------------------ loading
def _certified() -> pd.DataFrame:
    g = json.loads(GEOJSON.read_text(encoding="utf-8"))
    rows = [{k: f["properties"][k] for k in ("fips", "name", "dem", "rep", "other", "total")} for f in g["features"]]
    return pd.DataFrame(rows).rename(columns={"fips": "county_fips"}).astype({"county_fips": str})


def _by_party(df: pd.DataFrame, value: str) -> pd.DataFrame:
    df = df.assign(party=df.party.replace({"OTHER": "UNA"}))
    return (df.pivot_table(index="county_fips", columns="party", values=value, aggfunc="sum")
            .reindex(columns=PARTIES).fillna(0.0))


def load(base_year: int = BASE_YEAR) -> Baseline:
    m1 = pd.read_csv(GOLD / "model1_predictions_nowcast.csv", dtype={"county_fips": str})
    m1 = m1[m1.state_po == "NC"][["county_fips", "margin_pred_nat0", "margin_lag1"]]
    early = pd.read_csv(GOLD / "model2_nc_daily.csv", dtype={"county_fips": str})
    early = _by_party(early[early.election == base_year], "n_ballots")
    ed = pd.read_csv(GOLD / "model2_nc_election_day.csv", dtype={"county_fips": str})
    ed = ed[ed.election == base_year]
    eday = _by_party(ed, "n_ballots")
    ed = ed.assign(warning_any=(ed.n_warnings > 0).astype(float), advisory_any=(ed.n_advisories > 0).astype(float))
    base_weather = ed.groupby("county_fips")[list(CONDITIONS)].first()
    eff = pd.read_csv(GOLD / "model2_nowcast_effects.csv").set_index("feature")[["coef", "se", "irr"]]

    c = (_certified().merge(m1, on="county_fips", how="left")
         .join(base_weather, on="county_fips").set_index("county_fips"))
    missing = c.index[c.margin_pred_nat0.isna()].tolist()
    if missing:   # no Model 1 prediction: keep the base-election margin
        c.loc[missing, "margin_pred_nat0"] = (c.dem - c.rep) / (c.dem + c.rep)
    c["two_party_base"] = c.dem + c.rep
    c["other_share"] = c.other / c.total
    early, eday = early.reindex(c.index).fillna(0.0), eday.reindex(c.index).fillna(0.0)
    support = fit_support(c, early + eday)
    return Baseline(c, early, eday, eff, support)


# ------------------------------------------------------------------------ party -> candidate
def fit_support(c: pd.DataFrame, ballots: pd.DataFrame) -> pd.Series:
    """Ecological regression: county Democratic two-party share = sum_p (party share of ballots) * b_p,
    b_p within SUPPORT_BOUNDS, weighted by sqrt(two-party votes). One statewide b per registration group.
    The party shares add up to 1 and are strongly correlated, so without bounds the fit runs to 0 or 1;
    at exactly 0/1 the per-county logit offset could not move that group at all."""
    w = ballots.div(ballots.sum(axis=1), axis=0).fillna(0.0)
    y = c.dem / c.two_party_base
    sw = np.sqrt(c.two_party_base.to_numpy())
    fit = lsq_linear(w.to_numpy() * sw[:, None], y.to_numpy() * sw, bounds=SUPPORT_BOUNDS)
    return pd.Series(fit.x, index=PARTIES)


def county_offsets(b: Baseline, target_dem_share: pd.Series) -> pd.Series:
    """Per-county logit shift so that base ballots x shifted support = the target Democratic share."""
    base = logit(b.support.to_numpy())
    ballots = (b.early + b.eday).to_numpy()
    out = {}
    for i, fips in enumerate(b.counties.index):
        n = ballots[i]
        if n.sum() <= 0:
            out[fips] = 0.0
            continue
        f = lambda d: float((n * expit(base + d)).sum() / n.sum() - target_dem_share[fips])
        out[fips] = brentq(f, -15, 15)
    return pd.Series(out)


# ------------------------------------------------------------------------ weather
def election_day_multiplier(b: Baseline, weather: pd.DataFrame | None, rain_mm: float = 0.0,
                            gust_kmh: float = 0.0, temp_c: float = 0.0, alerts: tuple[str, ...] = (),
                            accidents_rel: float = 0.0) -> pd.DataFrame:
    """Multiplier of election-day ballots per county (point, and the low/high end of the 95% intervals).

    weather: today's county conditions (columns as in CONDITIONS), or None = the base election day's;
    rain_mm / gust_kmh / temp_c: slider shifts added everywhere; alerts: alert indicators switched on in every
    county; accidents_rel: change in relative accident level (slider only).
    """
    base = b.counties[list(CONDITIONS)].astype(float)
    today = base.copy()
    if weather is not None:
        w = weather.set_index("county_fips").reindex(base.index)
        for col in CONDITIONS:
            if col in w:
                today[col] = w[col].astype(float).fillna(base[col])
    today["precipitation_sum"] = (today.precipitation_sum + rain_mm).clip(lower=0)
    today["wind_gusts_10m_max"] += gust_kmh
    today["temperature_2m_max"] += temp_c
    for a in alerts:
        today[a] = 1.0
    dxs = {feat: ((today[col] - base[col]) / unit).fillna(0.0) for col, (feat, unit) in CONDITIONS.items()}
    dxs["accidents_rel_c"] = pd.Series(float(accidents_rel), index=base.index)
    point = lo = hi = pd.Series(0.0, index=base.index)
    for feat, dx in dxs.items():
        if feat not in b.effects.index:      # e.g. an alert type too rare to estimate
            continue
        coef, se = b.effects.loc[feat, "coef"], b.effects.loc[feat, "se"]
        a, z = (coef - 1.96 * se) * dx, (coef + 1.96 * se) * dx
        point, lo, hi = point + coef * dx, lo + np.minimum(a, z), hi + np.maximum(a, z)
    return pd.DataFrame({"mult": np.exp(point), "mult_low": np.exp(lo), "mult_high": np.exp(hi),
                         **{f"today_{k}": today[k] for k in CONDITIONS}})


# ------------------------------------------------------------------------ nowcast
def _votes(b: Baseline, delta: pd.Series, mult: pd.Series) -> pd.DataFrame:
    """Expected candidate votes per county for given offsets and election-day multiplier."""
    p = expit(logit(b.support.to_numpy())[None, :] + delta.to_numpy()[:, None])
    ballots = b.early.to_numpy() + b.eday.to_numpy() * mult.to_numpy()[:, None]
    base_ballots = (b.early + b.eday).sum(axis=1).to_numpy()
    scale = np.where(base_ballots > 0, b.counties.two_party_base / np.maximum(base_ballots, 1), 0)
    dem = (ballots * p).sum(axis=1) * scale        # ballots -> certified two-party votes
    rep = (ballots * (1 - p)).sum(axis=1) * scale
    other = (dem + rep) * b.counties.other_share / (1 - b.counties.other_share)
    return pd.DataFrame({"dem": dem, "rep": rep, "other": other}, index=b.counties.index)


def nowcast(b: Baseline, swing_pp: float = 0.0, weather: pd.DataFrame | None = None,
            rain_mm: float = 0.0, gust_kmh: float = 0.0, temp_c: float = 0.0, alerts: tuple[str, ...] = (),
            accidents_rel: float = 0.0) -> tuple[pd.DataFrame, dict]:
    """County table in the web-app shape plus a statewide summary."""
    margin_dr = (b.counties.margin_pred_nat0 - swing_pp / 100).clip(-0.99, 0.99)   # Model 1 convention: D - R
    delta = county_offsets(b, (1 + margin_dr) / 2)
    m = election_day_multiplier(b, weather, rain_mm, gust_kmh, temp_c, tuple(alerts), accidents_rel)
    v = _votes(b, delta, m.mult)
    lo, hi = _votes(b, delta, m.mult_low), _votes(b, delta, m.mult_high)
    mpp = lambda d: (d.rep - d.dem) / (d.rep + d.dem) * 100
    out = pd.DataFrame({
        "fips": b.counties.index, "name": b.counties.name,
        "dem": v.dem.round().astype(int), "rep": v.rep.round().astype(int), "other": v.other.round().astype(int),
        "margin_pp": mpp(v).round(2),
        "margin_pp_low": np.minimum(mpp(lo), mpp(hi)).round(2), "margin_pp_high": np.maximum(mpp(lo), mpp(hi)).round(2),
        "margin_pp_model1": (-margin_dr * 100).round(2),
        "margin_pp_2024": ((b.counties.rep - b.counties.dem) / b.counties.two_party_base * 100).round(2),
        "election_day_multiplier": m.mult.round(4),
        "early_ballots": b.early.sum(axis=1).round().astype(int),
        "election_day_ballots": (b.eday.sum(axis=1) * m.mult).round().astype(int),
        **{c: m[c].round(1) for c in m if c.startswith("today_")}})
    out["active_alerts"] = [", ".join(a for a in ALERTS if r[f"today_{a}"] > 0) for _, r in m.iterrows()]
    out["total"] = out.dem + out.rep + out.other
    out["winner"] = np.where(out.rep > out.dem, "REP", "DEM")
    tot = {k: int(out[k].sum()) for k in ("dem", "rep", "other", "total")}
    summary = {**tot, "margin_pp": round((tot["rep"] - tot["dem"]) / (tot["rep"] + tot["dem"]) * 100, 2),
               "margin_pp_low": round(min(_state(lo), _state(hi)), 2),
               "margin_pp_high": round(max(_state(lo), _state(hi)), 2),
               "winner": "REP" if tot["rep"] > tot["dem"] else "DEM",
               "counties_rep": int((out.winner == "REP").sum()), "counties_dem": int((out.winner == "DEM").sum()),
               "inputs": {"swing_pp": swing_pp, "rain_mm": rain_mm, "gust_kmh": gust_kmh, "temp_c": temp_c,
                          "alerts": list(alerts), "accidents_rel": accidents_rel,
                          "weather": "today" if weather is not None else "base election day"},
               "party_support_dem": b.support.round(4).to_dict(),
               "effects": {f: round(float(r.irr), 4) for f, r in b.effects.iterrows()}}
    return out.reset_index(drop=True), summary


def _state(d: pd.DataFrame) -> float:
    return float((d.rep.sum() - d.dem.sum()) / (d.rep.sum() + d.dem.sum()) * 100)


# ------------------------------------------------------------------------ CLI
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--weather", type=Path, help="CSV: county_fips, precipitation_sum, wind_gusts_10m_max, "
                                                 "temperature_2m_max (default: base election day)")
    ap.add_argument("--swing-pp", type=float, default=0.0, help="statewide swing, > 0 = towards Republicans")
    ap.add_argument("--rain-mm", type=float, default=0.0)
    ap.add_argument("--gust-kmh", type=float, default=0.0)
    ap.add_argument("--temp-c", type=float, default=0.0)
    ap.add_argument("--alert", action="append", default=[], choices=list(ALERTS),
                    help="switch this NWS alert on in every county (repeatable)")
    ap.add_argument("--accidents-rel", type=float, default=0.0, help="what-if change in relative accident level")
    a = ap.parse_args()

    b = load()
    weather = pd.read_csv(a.weather, dtype={"county_fips": str}) if a.weather else None
    table, summary = nowcast(b, a.swing_pp, weather, a.rain_mm, a.gust_kmh, a.temp_c, tuple(a.alert),
                             a.accidents_rel)
    table.to_csv(GOLD / "nowcast_nc.csv", index=False)
    (GOLD / "nowcast_nc_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # report: baseline checks and a few what-if scenarios
    base_t, base_s = nowcast(b)
    calib_err = float(np.abs(base_t.margin_pp - base_t.margin_pp_model1).max())
    lines = ["# Nowcast - North Carolina", "",
             "Generated by `src/analytics/nowcast.py`. Early and mail ballots fixed as in 2024; election-day "
             "ballots scaled by the weather and NWS-alert effects of Model 2 (accidents: what-if only); party -> candidate support from an ecological "
             "regression, calibrated per county to the Model 1 margin. margin_pp > 0 = Republican lead.", "",
             "- Effects used (multiplier of election-day ballots per unit): "
             + ", ".join(f"{f} {r.irr:.3f}" for f, r in b.effects.iterrows()) + ".",
             f"- Statewide P(vote Democratic) by registration group (UNA includes OTHER; bounds {SUPPORT_BOUNDS}): "
             + ", ".join(f"{k} {v:.2f}" for k, v in b.support.items()) + ".",
             f"- Check: at the base election day's weather, county margins equal Model 1 "
             f"(largest difference {calib_err:.3f} pp).",
             f"- Model 1 baseline for NC (national swing 0): {base_s['margin_pp']:+.2f} pp, "
             f"{base_s['counties_rep']} REP / {base_s['counties_dem']} DEM counties; certified 2024: "
             f"{(lambda c: (c.rep.sum() - c.dem.sum()) / (c.rep.sum() + c.dem.sum()) * 100)(b.counties):+.2f} pp.", "",
             "| Scenario | NC margin (pp) | 95% range from weather effects | Change vs baseline | Election-day ballots |",
             "|---|---:|---|---:|---:|"]
    scen = {"baseline (base election-day weather)": {}, "+10 mm rain everywhere": {"rain_mm": 10},
            "+25 mm rain everywhere": {"rain_mm": 25}, "+50 mm rain everywhere": {"rain_mm": 50}, "+20 km/h gusts everywhere": {"gust_kmh": 20},
            "-10 degC everywhere": {"temp_c": -10}, "NWS warning in every county": {"alerts": ("warning_any",)},
            "flood alert in every county": {"alerts": ("flood_alert",)},
            "+1 relative accident level (what-if)": {"accidents_rel": 1}, "national swing +2 pp (R)": {"swing_pp": 2},
            "national swing -2 pp (D)": {"swing_pp": -2}}
    for name, kw in scen.items():
        t, s = nowcast(b, **kw)
        lines.append(f"| {name} | {s['margin_pp']:+.2f} | [{s['margin_pp_low']:+.2f}, {s['margin_pp_high']:+.2f}] | "
                     f"{s['margin_pp'] - base_s['margin_pp']:+.2f} | {int(t.election_day_ballots.sum()):,} |")
    lines += ["", f"- Requested run ({summary['inputs']}): NC margin {summary['margin_pp']:+.2f} pp, "
                  f"winner {summary['winner']}; saved to `data/gold/nowcast_nc.csv`."]
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / "nowcast_nc.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
