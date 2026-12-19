"""Model 2 - daily early ballots in North Carolina per county, day and registration party.

Two parts:
  1. Prediction (LightGBM, Poisson loss), evaluated with leave-one-election-out cross-validation:
       A  calendar        - calendar + county/party scale + county structure (baseline)
       B  + weather       - A + precipitation, wind, temperature
       C  + accidents     - B + road accidents (2016-2022 only: no accident data for 2024)
     Each model is compared with A on the same folds, which shows what weather/accidents add.
  2. Effect sizes (Poisson GLM with county x party x election and election x day fixed effects,
     standard errors clustered by county). The incidence-rate ratios are used by the what-if sliders.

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
VARIANTS = {"A_calendar": CALENDAR + CONTEXT,
            "B_weather": CALENDAR + CONTEXT + WEATHER,
            "C_accidents": CALENDAR + CONTEXT + WEATHER + ACCIDENTS}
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
            # same-fold calendar baseline, so B and C are compared on identical rows
            if name != "A_calendar":
                base = lgb.LGBMRegressor(**PARAMS).fit(train[VARIANTS["A_calendar"]], train.n_ballots)
                test["pred_base"] = base.predict(test[VARIANTS["A_calendar"]])
                b = metrics(test, "pred_base")
                m["deviance_gain_vs_calendar_pct"] = 100 * (b["cal_poisson_deviance"] - m["cal_poisson_deviance"]) / b["cal_poisson_deviance"]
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
def effects(df: pd.DataFrame) -> pd.DataFrame:
    """Poisson GLM: weather/accident effects within the same day, across counties.

    log E[ballots] = offset(log mean of county x party x election) + election x day effect + b * X
    Only days with in-person voting open (where weather can plausibly matter for turnout).
    """
    out = []
    specs = {"weather (2016-2024)": (df, ["precip_10mm", "gust_10kmh", "temp_10c"]),
             "weather + accidents (2016-2022)": (df[df.has_accident_data == 1],
                                                 ["precip_10mm", "gust_10kmh", "temp_10c", "accidents_rel_c"])}
    for label, (data, xs) in specs.items():
        d = data[data.one_stop_open == 1].copy()
        d["precip_10mm"] = d.precipitation_sum / 10
        d["gust_10kmh"] = d.wind_gusts_10m_max / 10
        d["temp_10c"] = d.temperature_2m_max / 10
        d["accidents_rel_c"] = d.accidents_rel.clip(upper=5)
        grp = d.groupby(["county_fips", "party", "election"]).n_ballots.transform("mean")
        d = d[grp > 0]
        offset = np.log(grp[grp > 0])
        # election x day fixed effects removed by including them as dummies
        ed = pd.get_dummies(d.election.astype(str) + "_" + d.date, drop_first=True, dtype=float)
        X = pd.concat([d[xs].reset_index(drop=True), ed.reset_index(drop=True)], axis=1)
        X = sm.add_constant(X)
        res = sm.GLM(d.n_ballots.reset_index(drop=True), X, family=sm.families.Poisson(),
                     offset=offset.reset_index(drop=True)).fit(
            cov_type="cluster", cov_kwds={"groups": pd.factorize(d.county_fips)[0]})
        for x in xs:
            b, se = res.params[x], res.bse[x]
            out.append({"model": label, "feature": x, "coef": b, "se": se, "irr": np.exp(b),
                        "irr_low": np.exp(b - 1.96 * se), "irr_high": np.exp(b + 1.96 * se),
                        "p_value": res.pvalues[x], "n_rows": len(d)})
    return pd.DataFrame(out)


LABELS = {"precip_10mm": "+10 mm rain", "gust_10kmh": "+10 km/h gusts", "temp_10c": "+10 °C max temp.",
          "accidents_rel_c": "+1 accidents_rel"}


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


def plot_effects(eff: pd.DataFrame) -> None:
    fig, ax = plt.subplots(figsize=(7, 3.8))
    y = np.arange(len(eff))[::-1]
    colors = ["#4C72B0" if m.startswith("weather (") else "#C44E52" for m in eff.model]
    for yi, (_, r), c in zip(y, eff.iterrows(), colors):
        ax.errorbar(100 * (r.irr - 1), yi, xerr=[[100 * (r.irr - r.irr_low)], [100 * (r.irr_high - r.irr)]],
                    fmt="o", color=c, capsize=3)
    ax.axvline(0, color="grey", lw=0.8)
    ax.set_yticks(y, [f"{LABELS[f]}  [{'2016-24' if m.startswith('weather (') else '2016-22'}]"
                      for f, m in zip(eff.feature, eff.model)])
    ax.set_xlabel("Change in daily early ballots (%), 95% CI")
    ax.set_title("Effect sizes (Poisson GLM, same-day comparison across counties)")
    save(fig, "fig_m2_effects.png")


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
    say("| Variant | Held-out | Raw deviance | Raw MAE | Statewide total error (raw) | Calibrated deviance | "
        "Calibrated MAE | Daily statewide MAPE | County total MAPE | Gain vs calendar |")
    say("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for _, r in cv.iterrows():
        gain = "" if pd.isna(r.get("deviance_gain_vs_calendar_pct")) else f"{r.deviance_gain_vs_calendar_pct:+.1f}%"
        say(f"| {r.variant} | {r.holdout} | {r.poisson_deviance:.1f} | {r.mae:.1f} | "
            f"{r.statewide_total_error_pct:+.1f}% | {r.cal_poisson_deviance:.1f} | {r.cal_mae:.1f} | "
            f"{r.cal_daily_mape_pct:.1f}% | {r.cal_county_total_mape_pct:.1f}% | {gain} |")
    say()
    mean = cv.groupby("variant")[["cal_poisson_deviance", "cal_mae", "cal_daily_mape_pct",
                                  "cal_county_total_mape_pct", "deviance_gain_vs_calendar_pct"]].mean()
    say("Mean over folds (calibrated): " + "; ".join(
        f"{v}: deviance {r.cal_poisson_deviance:.1f}, MAE {r.cal_mae:.1f}, daily MAPE {r.cal_daily_mape_pct:.1f}%, "
        f"county MAPE {r.cal_county_total_mape_pct:.1f}%"
        + ("" if pd.isna(r.deviance_gain_vs_calendar_pct) else f", gain vs calendar {r.deviance_gain_vs_calendar_pct:+.1f}%")
        for v, r in mean.iterrows()))
    say()
    plot_statewide(preds)

    fit_final(df)

    say("## Effect sizes (Poisson GLM)")
    say()
    eff = effects(df)
    eff.to_csv(GOLD / "model2_effects.csv", index=False)
    say("| Model | Change | Effect on daily ballots | 95% CI | p-value | Rows |")
    say("|---|---|---:|---|---:|---:|")
    for _, r in eff.iterrows():
        say(f"| {r.model} | {LABELS[r.feature]} | {100 * (r.irr - 1):+.2f}% | "
            f"[{100 * (r.irr_low - 1):+.2f}%, {100 * (r.irr_high - 1):+.2f}%] | {r.p_value:.3f} | {r.n_rows:,} |")
    say()
    plot_effects(eff)

    json.dump({"cv": cv.to_dict(orient="records"), "effects": eff.to_dict(orient="records")},
              open(REPORTS / "model2_metrics.json", "w"), indent=2, default=float)
    (REPORTS / "model2_metrics.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
