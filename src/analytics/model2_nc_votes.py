"""Model 2 - daily early ballots in North Carolina per county, day and registration party.

Two parts:
  1. Prediction (LightGBM, Poisson loss) - benchmark, evaluated with leave-one-election-out CV:
       A  calendar        - calendar + county/party scale + county structure (baseline)
       B  + weather       - A + precipitation, wind, temperature
       D  + alerts        - B + NWS alerts in effect during voting hours (IEM archive)
       C  + accidents     - B + road accidents (2016-2022 only: no accident data for 2024)
     Every variant is compared with A, and D and C also with B, on the same folds and rows
     (C vs B is fitted on 2016-2022 only, so the accident comparison is fair).
  2. Effect sizes (Poisson GLM) - the model used by the application:
       early days     offset log mean of county x party x election, election x day fixed effects;
                      weather, weather + alerts, weather + accidents, and weather per party
       election day   offset log mean daily in-person early ballots of county x party x election,
                      election and county x party fixed effects (2020, 2022, 2024: NC voter history)
     Standard errors are clustered by county. The incidence-rate ratios drive the nowcast and sliders.

Outputs
  reports/model2_metrics.md, reports/model2_metrics.json, reports/figures/model2/*.png,
  data/gold/model2_effects.csv (slider effects), data/gold/model2_predictions.csv (out-of-fold),
  models/model2_lgbm_<variant>.txt (models trained on all elections)

Run from the repository root:  python src/analytics/model2_nc_votes.py
"""
from __future__ import annotations

import json
from pathlib import Path

import lightgbm as lgb
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import statsmodels.api as sm

ROOT = Path(__file__).resolve().parents[2]
GOLD = ROOT / "data" / "gold"
REPORTS = ROOT / "reports"
FIG = REPORTS / "figures" / "model2"
MODELS = ROOT / "models"

CALENDAR = ["days_to_election", "day_of_week", "one_stop_open", "days_since_one_stop_start",
            "is_last_one_stop_day", "is_midterm"]
CONTEXT = ["party_code", "log_scale", "log_pop", "median_age", "pct_bachelor_plus"]
WEATHER = ["precipitation_sum", "snowfall_sum", "temperature_2m_max", "temperature_2m_min",
           "wind_gusts_10m_max"]
ACCIDENTS = ["accidents_rel", "accidents_severe"]
ALERTS = ["n_warnings", "n_watches", "n_advisories", "max_significance", "flood_alert", "wind_alert",
          "tropical_alert", "storm_alert", "fog_alert"]
VARIANTS = {"A_calendar": CALENDAR + CONTEXT,
            "B_weather": CALENDAR + CONTEXT + WEATHER,
            "D_alerts": CALENDAR + CONTEXT + WEATHER + ALERTS,
            "C_accidents": CALENDAR + CONTEXT + WEATHER + ACCIDENTS}
# variants each one is compared with on identical folds and rows
COMPARE = {"B_weather": ["A_calendar"], "D_alerts": ["A_calendar", "B_weather"],
           "C_accidents": ["A_calendar", "B_weather"]}
GAIN_COL = {"A_calendar": "gain_vs_calendar_pct", "B_weather": "gain_vs_weather_pct"}
PARTIES = ["DEM", "REP", "UNA", "OTHER"]
NOWCAST_MODEL = "weather + alerts (2016-2024)"
ACCIDENT_MODEL = "weather + accidents (2016-2022)"   # accident slider only (no live accident data)
PARTY_CODE = {"DEM": 0, "REP": 1, "UNA": 2, "OTHER": 3}
PARAMS = dict(objective="poisson", learning_rate=0.05, num_leaves=31, min_data_in_leaf=50,
              feature_fraction=0.9, bagging_fraction=0.8, bagging_freq=1, lambda_l2=1.0,
              n_estimators=600, verbose=-1, seed=42)
COLORS = {2016: "#4C72B0", 2020: "#DD8452", 2022: "#55A868", 2024: "#C44E52"}

lines: list[str] = []


def say(text: str = "") -> None:
    print(text)
    lines.append(text)


def load() -> pd.DataFrame:
    df = pd.read_csv(GOLD / "model2_nc_daily.csv", dtype={"county_fips": str})
    df["party_code"] = df.party.map(PARTY_CODE)
    return df


def load_election_day() -> pd.DataFrame | None:
    path = GOLD / "model2_nc_election_day.csv"
    return pd.read_csv(path, dtype={"county_fips": str}) if path.exists() else None


def add_scale(train: pd.DataFrame, test: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """County x party scale = log of mean daily ballots in the TRAINING elections only."""
    s = train.groupby(["county_fips", "party"]).n_ballots.mean().rename("scale")
    out = []
    for d in (train, test):
        d = d.drop(columns="log_scale", errors="ignore").join(s, on=["county_fips", "party"])
        d["log_scale"] = np.log(d.scale.fillna(s.mean()) + 0.1)
        out.append(d.drop(columns="scale"))
    return out[0], out[1]


def poisson_deviance(y: np.ndarray, mu: np.ndarray) -> float:
    mu = np.maximum(mu, 1e-9)
    ratio = np.where(y > 0, y / mu, 1.0)
    term = y * np.log(ratio)
    return float(np.mean(2 * (term - (y - mu))))


def metrics(d: pd.DataFrame, col: str) -> dict:
    """Raw metrics, and metrics after scaling the predictions to the actual statewide total.

    The statewide level of an election (e.g. a midterm, or 2020 with its mail-ballot surge) cannot be
    learnt from three other elections; in the application it comes from live counts or Model 1. The
    calibrated metrics measure how well the model distributes ballots over counties, days and parties.
    """
    y, p = d.n_ballots.to_numpy(float), d[col].to_numpy(float)
    pc = p * y.sum() / p.sum()
    day = d.assign(_pc=pc).groupby("date")[["n_ballots", col, "_pc"]].sum()
    busy = day[day.n_ballots >= 20_000]  # in-person voting days
    return {"poisson_deviance": poisson_deviance(y, p),
            "mae": float(np.mean(np.abs(y - p))),
            "statewide_total_error_pct": float(100 * (p.sum() - y.sum()) / y.sum()),
            "cal_poisson_deviance": poisson_deviance(y, pc),
            "cal_mae": float(np.mean(np.abs(y - pc))),
            "cal_daily_mape_pct": float(100 * np.mean(np.abs(busy._pc - busy.n_ballots) / busy.n_ballots)),
            "cal_county_total_mape_pct": float(100 * np.mean(
                (lambda c: np.abs(c._pc - c.n_ballots) / c.n_ballots)(
                    d.assign(_pc=pc).groupby("county_fips")[["n_ballots", "_pc"]].sum())))}


# ------------------------------------------------------------------------ 1. prediction
def cross_validate(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    rows, preds = [], []
    for name, feats in VARIANTS.items():
        data = df[df.has_accident_data == 1] if name == "C_accidents" else df
        for holdout in sorted(data.election.unique()):
            train, test = data[data.election != holdout], data[data.election == holdout].copy()
            train, test = add_scale(train, test)
            model = lgb.LGBMRegressor(**PARAMS).fit(train[feats], train.n_ballots)
            test["pred"] = model.predict(test[feats])
            m = metrics(test, "pred")
            # same-fold, same-row reference models (C vs B uses 2016-2022 for both: a fair comparison)
            for ref in COMPARE.get(name, []):
                base = lgb.LGBMRegressor(**PARAMS).fit(train[VARIANTS[ref]], train.n_ballots)
                test["pred_base"] = base.predict(test[VARIANTS[ref]])
                b = metrics(test, "pred_base")
                m[GAIN_COL[ref]] = 100 * (b["cal_poisson_deviance"] - m["cal_poisson_deviance"]) / b["cal_poisson_deviance"]
            rows.append({"variant": name, "holdout": int(holdout), **m})
            preds.append(test[["election", "county_fips", "date", "party", "n_ballots", "pred"]]
                         .assign(variant=name))
    return pd.DataFrame(rows), pd.concat(preds, ignore_index=True)


def fit_final(df: pd.DataFrame) -> None:
    """Models trained on all available elections, used by the application."""
    MODELS.mkdir(exist_ok=True)
    for name, feats in VARIANTS.items():
        data = df[df.has_accident_data == 1] if name == "C_accidents" else df
        data, _ = add_scale(data, data.head(1))
        model = lgb.LGBMRegressor(**PARAMS).fit(data[feats], data.n_ballots)
        model.booster_.save_model(str(MODELS / f"model2_lgbm_{name}.txt"))
        if name == "B_weather":
            imp = pd.Series(model.booster_.feature_importance("gain"), index=feats)
            imp = (imp / imp.sum()).sort_values()
            fig, ax = plt.subplots(figsize=(6, 4.5))
            ax.barh(imp.index, 100 * imp.values, color="#4C72B0")
            ax.set_xlabel("Share of total gain (%)")
            ax.set_title("Model 2B feature importance (LightGBM gain)")
            save(fig, "fig_m2_importance.png")
            say("- Feature importance of model B (share of gain): " +
                ", ".join(f"{k} {100 * v:.1f}%" for k, v in imp.sort_values(ascending=False).head(6).items()) +
                f"; all weather features together {100 * imp[WEATHER].sum():.1f}%.")
            say()


# ------------------------------------------------------------------------ 2. effects
W3 = ["precip_10mm", "gust_10kmh", "temp_10c"]
ALERT_X = ["warning_any", "advisory_any", "flood_alert", "wind_alert"]


def prepare(d: pd.DataFrame) -> pd.DataFrame:
    d = d.copy()
    d["precip_10mm"] = d.precipitation_sum / 10
    d["gust_10kmh"] = d.wind_gusts_10m_max / 10
    d["temp_10c"] = d.temperature_2m_max / 10
    if "accidents_rel" in d:
        d["accidents_rel_c"] = d.accidents_rel.clip(upper=5)
    d["warning_any"] = (d.n_warnings > 0).astype(float)
    d["advisory_any"] = (d.n_advisories > 0).astype(float)
    return d


def usable(d: pd.DataFrame, xs: list[str], min_nonzero: int = 30) -> list[str]:
    """Binary alert indicators that are almost never on cannot be estimated: leave them out."""
    keep = []
    for x in xs:
        if x in W3 or x == "accidents_rel_c" or (d[x] != 0).sum() >= min_nonzero:
            keep.append(x)
    return keep


def glm(y: pd.Series, X: pd.DataFrame, offset: pd.Series, groups) -> sm.GLM:
    X = sm.add_constant(X.reset_index(drop=True))
    return sm.GLM(y.reset_index(drop=True), X, family=sm.families.Poisson(),
                  offset=offset.reset_index(drop=True)).fit(
        cov_type="cluster", cov_kwds={"groups": pd.factorize(pd.Series(groups).reset_index(drop=True))[0]})


def collect(res, xs, label, scope, n) -> list[dict]:
    out = []
    for x in xs:
        b, se = res.params[x], res.bse[x]
        out.append({"scope": scope, "model": label, "feature": x, "coef": b, "se": se, "irr": np.exp(b),
                    "irr_low": np.exp(b - 1.96 * se), "irr_high": np.exp(b + 1.96 * se),
                    "p_value": res.pvalues[x], "n_rows": n})
    return out


def early_effects(df: pd.DataFrame) -> list[dict]:
    """Early days: log E[ballots] = offset(log mean of county x party x election) + election x day effect + b*X.

    Only days with in-person voting open (where weather can plausibly matter for turnout).
    """
    out = []
    specs = {"weather (2016-2024)": (df, W3),
             "weather + alerts (2016-2024)": (df, W3 + ALERT_X),
             "weather + accidents (2016-2022)": (df[df.has_accident_data == 1], W3 + ["accidents_rel_c"])}
    specs.update({f"weather, {p} voters (2016-2024)": (df[df.party == p], W3) for p in PARTIES})
    for label, (data, xs) in specs.items():
        d = prepare(data[data.one_stop_open == 1])
        grp = d.groupby(["county_fips", "party", "election"]).n_ballots.transform("mean")
        d, offset = d[grp > 0], np.log(grp[grp > 0])
        xs = usable(d, xs)
        ed = pd.get_dummies(d.election.astype(str) + "_" + d.date.astype(str), drop_first=True, dtype=float)
        X = pd.concat([d[xs].reset_index(drop=True), ed.reset_index(drop=True)], axis=1)
        out += collect(glm(d.n_ballots, X, offset, d.county_fips), xs, label, "early", len(d))
    return out


def election_day_effects(df: pd.DataFrame, ed: pd.DataFrame) -> list[dict]:
    """Election day: log E[voters] = offset(log mean daily in-person early ballots, same county x party x
    election) + election effect + county x party effect + b*X.

    The county x party effect absorbs how much a county votes on election day rather than early, so the
    weather effect comes from how the same county's election day differs between elections.
    """
    early = df[df.one_stop_open == 1].groupby(["county_fips", "party", "election"]).n_in_person.mean()
    d = prepare(ed).join(early.rename("early_mean"), on=["county_fips", "party", "election"])
    d = d[(d.early_mean > 0) & d.precipitation_sum.notna()]
    # robustness: without the Helene-hit counties in 2024 (cold, flooded and cut off at the same time)
    no_helene = d[~((d.election == 2024) & (d.helene_county == 1))]
    out = []
    for label, xs, data in [("weather, election day (2020-2024)", W3, d),
                            ("weather + alerts, election day (2020-2024)", W3 + ALERT_X, d),
                            ("weather, election day, without Helene counties 2024", W3, no_helene),
                            ("weather + alerts, election day, without Helene counties 2024", W3 + ALERT_X, no_helene)]:
        fe = pd.concat([pd.get_dummies(data.election.astype(str), prefix="e", drop_first=True, dtype=float),
                        pd.get_dummies(data.county_fips + "_" + data.party, prefix="cp", drop_first=True,
                                       dtype=float)], axis=1)
        xs = usable(data, xs, min_nonzero=40)
        X = pd.concat([data[xs].reset_index(drop=True), fe.reset_index(drop=True)], axis=1)
        out += collect(glm(data.n_ballots, X, np.log(data.early_mean), data.county_fips), xs, label,
                       "election_day", len(data))
    return out


LABELS = {"precip_10mm": "+10 mm rain", "gust_10kmh": "+10 km/h gusts", "temp_10c": "+10 °C max temp.",
          "accidents_rel_c": "+1 accidents_rel", "warning_any": "any NWS warning",
          "advisory_any": "any NWS advisory", "flood_alert": "flood alert", "wind_alert": "wind alert"}


# ------------------------------------------------------------------------ figures
def save(fig, name: str) -> None:
    fig.tight_layout()
    fig.savefig(FIG / name, bbox_inches="tight")
    plt.close(fig)
    say(f"![{name}](figures/model2/{name})")
    say()


def plot_statewide(preds: pd.DataFrame) -> None:
    p = preds[preds.variant == "B_weather"]
    fig, axes = plt.subplots(1, 4, figsize=(15, 3.4), sharey=False)
    for ax, (year, g) in zip(axes, p.groupby("election")):
        g = g.assign(pred=g.pred * g.n_ballots.sum() / g.pred.sum())  # calibrated to the statewide total
        day = g.groupby("date")[["n_ballots", "pred"]].sum() / 1e3
        x = pd.to_datetime(day.index)
        ax.plot(x, day.n_ballots, color="black", lw=1.5, label="Actual")
        ax.plot(x, day.pred, color=COLORS[year], lw=1.5, ls="--", label="Predicted (out-of-fold, calibrated)")
        ax.set_title(f"{year} (held out)")
        ax.tick_params(axis="x", rotation=45, labelsize=8)
    axes[0].set_ylabel("Ballots per day, NC (thousands)")
    axes[0].legend(fontsize=8)
    save(fig, "fig_m2_statewide_daily.png")


def plot_effects(eff: pd.DataFrame, name: str, title: str) -> None:
    fig, ax = plt.subplots(figsize=(8, 0.42 * len(eff) + 1.2))
    y = np.arange(len(eff))[::-1]
    models = list(dict.fromkeys(eff.model))
    palette = ["#4C72B0", "#DD8452", "#55A868", "#C44E52", "#8172B3", "#937860", "#DA8BC3", "#8C8C8C"]
    for yi, (_, r) in zip(y, eff.iterrows()):
        ax.errorbar(100 * (r.irr - 1), yi, xerr=[[100 * (r.irr - r.irr_low)], [100 * (r.irr_high - r.irr)]],
                    fmt="o", color=palette[models.index(r.model) % len(palette)], capsize=3)
    ax.axvline(0, color="grey", lw=0.8)
    ax.set_yticks(y, [f"{LABELS[f]}  [{m}]" for f, m in zip(eff.feature, eff.model)], fontsize=8)
    ax.set_xlabel("Change in ballots (%), 95% CI")
    ax.set_title(title)
    save(fig, name)


# ------------------------------------------------------------------------ main
def main() -> None:
    FIG.mkdir(parents=True, exist_ok=True)
    df = load()
    say("# Model 2 - daily early ballots in North Carolina")
    say()
    say("Generated by `src/analytics/model2_nc_votes.py`. Target: accepted early ballots per county, "
        "day and registration party. Validation: leave-one-election-out (train on the other elections, "
        "test on the held-out one). County x party scale is computed from the training elections only.")
    say()

    cv, preds = cross_validate(df)
    preds.to_csv(GOLD / "model2_predictions.csv", index=False)
    say("## Prediction (LightGBM, Poisson loss)")
    say()
    say("Raw = predictions as produced; calibrated = predictions scaled so that the statewide total of the "
        "held-out election matches (the level comes from live counts or Model 1 in the application). "
        "Deviance gain compares calibrated deviance with model A on the same rows.")
    say()
    for c in GAIN_COL.values():
        if c not in cv:
            cv[c] = np.nan
    fmt = lambda v: "" if pd.isna(v) else f"{v:+.1f}%"
    say("| Variant | Held-out | Raw deviance | Raw MAE | Statewide total error (raw) | Calibrated deviance | "
        "Calibrated MAE | Daily statewide MAPE | County total MAPE | Gain vs calendar | Gain vs weather |")
    say("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for _, r in cv.iterrows():
        say(f"| {r.variant} | {r.holdout} | {r.poisson_deviance:.1f} | {r.mae:.1f} | "
            f"{r.statewide_total_error_pct:+.1f}% | {r.cal_poisson_deviance:.1f} | {r.cal_mae:.1f} | "
            f"{r.cal_daily_mape_pct:.1f}% | {r.cal_county_total_mape_pct:.1f}% | "
            f"{fmt(r.gain_vs_calendar_pct)} | {fmt(r.gain_vs_weather_pct)} |")
    say()
    mean = cv.groupby("variant", sort=False)[["cal_poisson_deviance", "cal_mae", "cal_daily_mape_pct",
                                              "cal_county_total_mape_pct", *GAIN_COL.values()]].mean()
    say("Mean over folds (calibrated):")
    say()
    for v, r in mean.iterrows():
        say(f"- {v}: deviance {r.cal_poisson_deviance:.1f}, MAE {r.cal_mae:.1f}, daily MAPE "
            f"{r.cal_daily_mape_pct:.1f}%, county MAPE {r.cal_county_total_mape_pct:.1f}%"
            + ("" if pd.isna(r.gain_vs_calendar_pct) else f", gain vs calendar {r.gain_vs_calendar_pct:+.1f}%")
            + ("" if pd.isna(r.gain_vs_weather_pct) else f", gain vs weather {r.gain_vs_weather_pct:+.1f}%"))
    say()
    say("C_accidents is fitted on 2016-2022 only (no accident data for 2024); its gain vs weather compares it "
        "with model B fitted on exactly the same elections and rows.")
    say()
    plot_statewide(preds)

    fit_final(df)

    say("## Effect sizes (Poisson GLM)")
    say()
    rows = early_effects(df)
    ed = load_election_day()
    if ed is not None and len(ed):
        rows += election_day_effects(df, ed)
    else:
        say("- No election-day file (data/gold/model2_nc_election_day.csv): election-day effects skipped.")
    eff = pd.DataFrame(rows)
    eff.to_csv(GOLD / "model2_effects.csv", index=False)
    # effects used by the nowcast for the election-day share of votes: the early-day weather + alerts model,
    # plus the accident effect for the what-if slider. Assumption: election-day voters react like in-person
    # early voters. The direct election-day estimate (3 elections, one day each) is too unstable to use.
    early_eff = eff[eff.scope == "early"]
    nowcast = pd.concat([early_eff[early_eff.model == NOWCAST_MODEL],
                         early_eff[(early_eff.model == ACCIDENT_MODEL) & (early_eff.feature == "accidents_rel_c")]]
                        ).assign(applied_to="election_day")
    nowcast.to_csv(GOLD / "model2_nowcast_effects.csv", index=False)
    say("Early days: same-day comparison across counties (election x day fixed effects). Election day: "
        "the same county's election day compared across 2020, 2022 and 2024 (county x party fixed effects), "
        "relative to its in-person early voting. Alert indicators switched on in fewer than 30 (early) or "
        "40 (election day) rows are left out.")
    say()
    say("| Scope | Model | Change | Effect on ballots | 95% CI | p-value | Rows |")
    say("|---|---|---|---:|---|---:|---:|")
    for _, r in eff.iterrows():
        say(f"| {r.scope} | {r.model} | {LABELS[r.feature]} | {100 * (r.irr - 1):+.2f}% | "
            f"[{100 * (r.irr_low - 1):+.2f}%, {100 * (r.irr_high - 1):+.2f}%] | {r.p_value:.3f} | {r.n_rows:,} |")
    say()
    say(f"- Nowcast effects (`data/gold/model2_nowcast_effects.csv`): the early-day model '{NOWCAST_MODEL}' "
        f"(weather and alerts), plus the accident effect from '{ACCIDENT_MODEL}' for the what-if slider only "
        "(no live accident data), applied to the election-day share of votes. Assumption: election-day voters react to weather like "
        "in-person early voters; the direct election-day estimates rest on three election days only and are "
        "unstable (compare the rows with and without the Helene counties).")
    say("- All three nowcast effects are used as estimated, including the positive effect of wind gusts. "
        "A causal reading (wind bringing voters out) is implausible: the gust coefficient most likely picks up "
        "something that comes with windy days in late October (e.g. fronts passing on otherwise dry, mild days, "
        "or regional differences that the election x day effects do not fully remove). Dropping it only because "
        "of its sign would be selecting effects after seeing them, so it stays in, and the application shows "
        "every effect with its 95% interval. The same holds for the alert indicators: most are not significant and "
        "are used as estimated, with their intervals. The effects are small: a typical forecast changes election-day "
        "votes in a county by a few percent at most.")
    say()
    main_models = ~eff.model.str.contains("voters")
    plot_effects(eff[main_models], "fig_m2_effects.png",
                 "Effect sizes (Poisson GLM): early days and election day")
    plot_effects(eff[eff.model.str.contains("voters")], "fig_m2_effects_party.png",
                 "Weather effects on early ballots by registration party")

    json.dump({"cv": cv.to_dict(orient="records"), "effects": eff.to_dict(orient="records")},
              open(REPORTS / "model2_metrics.json", "w"), indent=2, default=float)
    (REPORTS / "model2_metrics.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
