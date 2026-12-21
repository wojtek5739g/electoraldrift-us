"""Model 1 - county baseline for every US county (swing and turnout change).

The national swing of an election (2016: strongly Republican, 2020: slightly Democratic, ...) cannot be
learnt from county features, so the result is split into two parts:

    predicted margin = previous margin + national swing + relative swing(county)

* relative swing (county) is learnt by the model from county history and structure;
* national swing is an input: in the application it is a scenario slider (default 0); in the
  evaluation we show both "national swing known" (upper bound) and "national swing = 0".

The spread of county swings changes a lot between elections (SD 10 pp in 2016, 5 pp in 2020, 3 pp in
2024), so the model learns the standardised relative swing z = (rel_swing - median) / SD of each
election, and z is converted back to percentage points with a scale chosen on a validation election:

    validation: train on 2016, choose the scale on 2020
    test:       train on the most recent election (2020), predict 2024 (never used for any choice)
    final:      train on 2024 for the application; scale re-estimated on 2020 -> 2024

Models: uniform swing (relative swing = 0, the standard baseline), ridge regression, LightGBM,
random forest and CatBoost (the last two added in Milestone 3); the one with the lowest validation
error is used by the application.
Sensitivity: LightGBM trained on 2016 + 2020; ablation: LightGBM without the race/ethnicity and
density features added in Milestone 3.

Outputs
  reports/model1_metrics.md, reports/model1_metrics.json, reports/figures/model1/*.png,
  data/gold/model1_predictions_2024.csv, data/gold/model1_predictions_nowcast.csv (input of the app:
  every county, previous election 2024, national swing = 0), models/model1_swing.joblib,
  models/model1_swing_config.json, models/model1_lgbm_turnout.txt

Run from the repository root:  python src/analytics/model1_county_swing.py
"""
from __future__ import annotations

import json
from pathlib import Path

import joblib
import lightgbm as lgb
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from catboost import CatBoostRegressor
from sklearn.ensemble import RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import RidgeCV
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parents[2]
GOLD = ROOT / "data" / "gold"
REPORTS = ROOT / "reports"
FIG = REPORTS / "figures" / "model1"
MODELS = ROOT / "models"

VALID_TRAIN, VALID_YEAR, TEST_TRAIN, TEST_YEAR = 2016, 2020, 2020, 2024
# unemp_change_12m is excluded: in 2020 it is dominated by the COVID shock (SD twice the usual)
FEATURES_BASE = ["margin_lag1", "margin_lag2", "rel_swing_lag1", "log_votes_lag1", "log_pop", "median_age",
            "log_income", "pct_bachelor_plus", "pct_transit", "unemp_rate_acs", "unemp_rate_aug"]
# Milestone 3: race/ethnicity (ACS B03002) and population density (ACS population / Gazetteer land area)
FEATURES_NEW = ["pct_hispanic", "pct_black", "pct_white_nonhisp", "log_density"]
FEATURES = FEATURES_BASE + FEATURES_NEW
RF_PARAMS = dict(n_estimators=500, min_samples_leaf=20, max_features=0.5, n_jobs=-1, random_state=42)
CB_PARAMS = dict(loss_function="MAE", iterations=1000, learning_rate=0.03, depth=6, random_seed=42,
                 verbose=0, thread_count=-1)
PARAMS = dict(objective="regression_l1", learning_rate=0.03, num_leaves=15, min_data_in_leaf=40,
              feature_fraction=0.8, bagging_fraction=0.8, bagging_freq=1, lambda_l2=1.0,
              n_estimators=700, verbose=-1, seed=42)
SWING_STATES = {"PA": 19, "GA": 16, "NC": 16, "MI": 15, "AZ": 11, "WI": 10, "NV": 6}  # 93 electoral votes

lines: list[str] = []


def say(text: str = "") -> None:
    print(text)
    lines.append(text)


def save(fig, name: str) -> None:
    fig.tight_layout()
    fig.savefig(FIG / name, bbox_inches="tight")
    plt.close(fig)
    say(f"![{name}](figures/model1/{name})")
    say()


def national(values: pd.Series, weights: pd.Series) -> float:
    ok = values.notna() & weights.notna()
    return float(np.average(values[ok], weights=weights[ok]))


def load() -> pd.DataFrame:
    df = pd.read_csv(GOLD / "model1_county.csv", dtype={"county_fips": str})
    df["w"] = np.exp(df.log_votes_lag1)  # weight = votes in the previous election (known in advance)
    nat_swing = df.groupby("year").apply(lambda g: national(g.swing, g.w), include_groups=False)
    nat_turn = df.groupby("year").apply(lambda g: national(g.turnout_change, g.w), include_groups=False)
    df["nat_swing"] = df.year.map(nat_swing)
    df["nat_turnout"] = df.year.map(nat_turn)
    df["rel_swing"] = df.swing - df.nat_swing                 # target 1
    df["rel_turnout"] = df.turnout_change - df.nat_turnout    # target 2
    med, sd = df.groupby("year").rel_swing.median(), df.groupby("year").rel_swing.std()
    df["z"] = (df.rel_swing - df.year.map(med)) / df.year.map(sd)  # standardised relative swing
    # previous relative swing: previous swing minus that election's national swing
    lag_nat = df.year.map(lambda y: nat_swing.get(y - 4, np.nan))
    prev = df[["county_fips", "year", "swing"]].assign(year=df.year + 4)
    df = df.merge(prev.rename(columns={"swing": "_s"}), on=["county_fips", "year"], how="left")
    df["rel_swing_lag1"] = df.swing_lag1 - lag_nat
    # 2016 rows: national swing 2008->2012 is not in the table, use the vote-weighted mean of swing_lag1
    m16 = df.year == 2016
    df.loc[m16, "rel_swing_lag1"] = df.loc[m16, "swing_lag1"] - national(df.loc[m16, "swing_lag1"], df.loc[m16, "w"])
    return df.drop(columns="_s")


def wmae(y, p, w) -> float:
    """Mean absolute error weighted by the previous election's votes, in percentage points."""
    return float(100 * np.average(np.abs(np.asarray(y) - np.asarray(p)), weights=w))


def center(pred: np.ndarray, w: pd.Series) -> np.ndarray:
    """Relative swings have a vote-weighted mean of 0 by definition (the national part is separate)."""
    return pred - np.average(pred, weights=w)


def state_results(d: pd.DataFrame, margin_col: str, weight_col: str = "w") -> pd.DataFrame:
    """State margin = county margins weighted by votes (previous election's votes, known in advance)."""
    g = d.groupby("state_po").apply(lambda s: pd.Series({
        "pred": np.average(s[margin_col], weights=s[weight_col]),
        "actual": np.average(s.margin, weights=np.exp(s.log_votes_lag1 + s.turnout_change))}),
        include_groups=False)
    return g


def evaluate(test: pd.DataFrame, rel_pred: np.ndarray, nat: float, label: str) -> dict:
    margin = test.margin_lag1 + nat + rel_pred
    st = state_results(test.assign(_m=margin), "_m")
    sw = st.loc[st.index.isin(SWING_STATES)]
    ev = sum(SWING_STATES[s] for s in sw.index if np.sign(sw.loc[s, "pred"]) == np.sign(sw.loc[s, "actual"]))
    return {"scenario": label,
            "wmae_rel_swing_pp": wmae(test.rel_swing, rel_pred, test.w),
            "mae_rel_swing_pp": float(100 * np.mean(np.abs(test.rel_swing - rel_pred))),
            "mae_margin_pp": float(100 * np.mean(np.abs(test.margin - margin))),
            "counties_called_pct": float(100 * np.mean(np.sign(margin) == np.sign(test.margin))),
            "states_called": int((np.sign(st.pred) == np.sign(st.actual)).sum()),
            "states_total": int(len(st)),
            "state_margin_mae_pp": float(100 * np.mean(np.abs(st.pred - st.actual))),
            "swing_state_ev_correct": int(ev)}


def main() -> None:
    FIG.mkdir(parents=True, exist_ok=True)
    MODELS.mkdir(exist_ok=True)
    df = load()
    train, test = df[df.year == TEST_TRAIN].copy(), df[df.year == TEST_YEAR].copy()

    say("# Model 1 - county baseline (swing and turnout)")
    say()
    say("Generated by `src/analytics/model1_county_swing.py`. Predicted margin = previous margin + national "
        "swing + relative swing of the county. The model learns the standardised relative swing; the scale "
        f"back to percentage points is chosen on a validation election ({VALID_TRAIN} -> {VALID_YEAR}); "
        f"the test election {TEST_YEAR} is used only for the final evaluation.")
    say()
    say("National (vote-weighted) swing in the D-R two-party margin: " +
        ", ".join(f"{y}: {100 * v:+.1f} pp" for y, v in df.groupby('year').nat_swing.first().items()) +
        "; spread of county relative swings (SD): " +
        ", ".join(f"{y}: {100 * v:.1f} pp" for y, v in df.groupby('year').rel_swing.std().items()) +
        ". Both change strongly between elections.")
    say()

    def ridge_model():
        return make_pipeline(SimpleImputer(strategy="median"), StandardScaler(), RidgeCV(alphas=np.logspace(-2, 3, 20)))

    def gbm_model():
        return lgb.LGBMRegressor(**PARAMS)

    def rf_model():
        return make_pipeline(SimpleImputer(strategy="median"), RandomForestRegressor(**RF_PARAMS))

    def cb_model():
        return CatBoostRegressor(**CB_PARAMS)

    makers = {"Ridge regression": ridge_model, "LightGBM": gbm_model, "Random forest": rf_model, "CatBoost": cb_model}

    def fit(model, d, feats=FEATURES):
        """Ridge unweighted (as in Milestone 3); tree models weighted by sqrt(previous votes)."""
        sw = np.sqrt(d.w)
        if isinstance(model, (lgb.LGBMRegressor, CatBoostRegressor)):
            return model.fit(d[feats], d.z, sample_weight=sw)
        if isinstance(model[-1], RandomForestRegressor):
            return model.fit(d[feats], d.z, randomforestregressor__sample_weight=sw)
        return model.fit(d[feats], d.z)

    def choose_scale(make, feats=FEATURES) -> tuple[float, float, float]:
        """Fit on VALID_TRAIN, pick the scale (pp per unit of z) minimising MAE on VALID_YEAR."""
        va = df[df.year == VALID_YEAR]
        pv = fit(make(), df[df.year == VALID_TRAIN], feats).predict(va[feats])
        pv = pv - np.average(pv, weights=va.w)
        grid = np.linspace(0, 0.1, 101)
        k = float(min(grid, key=lambda g: wmae(va.rel_swing, g * pv, va.w)))
        return k, float(np.corrcoef(pv, va.rel_swing)[0, 1]), wmae(va.rel_swing, k * pv, va.w)

    va0 = df[df.year == VALID_YEAR]
    v_base = wmae(va0.rel_swing, 0, va0.w)
    scale, val = {}, {}
    for name, make in makers.items():
        k, c, v = choose_scale(make)
        scale[name], val[name] = k, v
        say(f"- Validation ({VALID_TRAIN} -> {VALID_YEAR}) {name}: vote-weighted MAE of relative swing {v:.2f} pp "
            f"(uniform swing {v_base:.2f} pp), scale {100 * k:.2f} pp per SD, corr {c:.2f}.")
    chosen = min(val, key=val.get)
    k_ridge, k_gbm = scale["Ridge regression"], scale["LightGBM"]
    say(f"- Model chosen on validation: **{chosen}**.")
    say()
    fitted = {name: fit(make(), train) for name, make in makers.items()}
    ridge, gbm = fitted["Ridge regression"], fitted["LightGBM"]
    sens = fit(gbm_model(), df[df.year.isin([2016, 2020])])
    k_base = choose_scale(gbm_model, FEATURES_BASE)[0]
    base_gbm = fit(gbm_model(), train, FEATURES_BASE)
    preds = {"Uniform swing (baseline)": np.zeros(len(test))}
    for name, model in fitted.items():
        preds[name] = center(scale[name] * model.predict(test[FEATURES]), test.w)
    preds["LightGBM, trained 2016+2020 (sensitivity)"] = center(k_gbm * sens.predict(test[FEATURES]), test.w)
    preds["LightGBM without race/density (ablation)"] = center(k_base * base_gbm.predict(test[FEATURES_BASE]), test.w)

    results = []
    nat_true = float(test.nat_swing.iloc[0])
    for name, p in preds.items():
        for nat, lab in [(nat_true, "national swing known"), (0.0, "national swing = 0")]:
            results.append({"model": name, **evaluate(test, p, nat, lab)})
    res = pd.DataFrame(results)

    say(f"## Results on {TEST_YEAR} (held out)")
    say()
    say("Weighted MAE = county errors weighted by votes (what matters for state results); unweighted MAE = every "
        "county counts the same. Relative-swing errors do not depend on the national swing.")
    say()
    say("| Model | National swing | Weighted MAE relative swing | Unweighted MAE relative swing | MAE margin | "
        "Counties called | States called | State margin MAE | Swing-state EV correct (of 93) |")
    say("|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for _, r in res.iterrows():
        say(f"| {r.model} | {r.scenario} | {r.wmae_rel_swing_pp:.2f} pp | {r.mae_rel_swing_pp:.2f} pp | {r.mae_margin_pp:.2f} pp | "
            f"{r.counties_called_pct:.1f}% | {r.states_called}/{r.states_total} | {r.state_margin_mae_pp:.2f} pp | "
            f"{r.swing_state_ev_correct} |")
    say()
    base = res[(res.model.str.startswith("Uniform")) & (res.scenario == "national swing known")].iloc[0]
    best = res[(res.model == chosen) & (res.scenario == "national swing known")].iloc[0]
    say(f"- The chosen model ({chosen}): weighted MAE of the county relative swing {best.wmae_rel_swing_pp:.2f} pp vs "
        f"{base.wmae_rel_swing_pp:.2f} pp for uniform swing; state margin MAE {best.state_margin_mae_pp:.2f} pp vs "
        f"{base.state_margin_mae_pp:.2f} pp. The gain over uniform swing is small: the 2024 pattern (e.g. strong "
        "Republican shifts in large urban and Hispanic counties) differs from 2016 and 2020, and uniform swing is a "
        "known strong baseline for county results.")
    say("- Correlation of predicted and actual relative swing in 2024: " + ", ".join(
        f"{n} {np.corrcoef(p, test.rel_swing)[0, 1]:.2f}" for n, p in preds.items() if not n.startswith("Uniform")) + ".")
    say("- Without the national swing, every model misses the 2024 shift to the Republicans; this is the "
        "part the application leaves to the national-swing slider.")
    say("- Alaska is excluded (no county results); state results use the previous election's votes as weights, "
        "Maine and Nebraska congressional-district electoral votes are not modelled.")
    say()

    # --- turnout model (same features, relative change in votes)
    tt = df[df.year.isin([2016, 2020])]
    gbm_t = lgb.LGBMRegressor(**PARAMS).fit(tt[FEATURES], tt.rel_turnout, sample_weight=np.sqrt(tt.w))
    pt = gbm_t.predict(test[FEATURES])
    mae_t, mae_t0 = 100 * np.mean(np.abs(test.rel_turnout - pt)), 100 * np.mean(np.abs(test.rel_turnout))
    say("## Turnout (relative log change in total votes)")
    say()
    say("Trained on 2016 + 2020, tested on 2024 (the spread of turnout changes is stable enough between elections).")
    say()
    say(f"- MAE: LightGBM {mae_t:.2f}% vs uniform change {mae_t0:.2f}% "
        f"({100 * (1 - mae_t / mae_t0):.0f}% lower); correlation {np.corrcoef(pt, test.rel_turnout)[0, 1]:.2f}.")
    say()

    # --- final models (trained on 2016-2024) for the application, and 2024 predictions for the map
    # final swing model (the one chosen on validation): trained on 2024, scale re-estimated on 2020 -> 2024
    last = df[df.year == TEST_YEAR]
    used = fitted[chosen]
    k_final = float(min(np.linspace(0, 0.1, 101), key=lambda g: wmae(test.rel_swing, g * center(used.predict(test[FEATURES]), test.w), test.w)))
    final = fit(makers[chosen](), last)
    joblib.dump(final, MODELS / "model1_swing.joblib")
    json.dump({"model": chosen, "scale_pp_per_sd": k_final, "features": FEATURES, "trained_on": TEST_YEAR,
               "usage": "p = scale * model.predict(features); relative swing = p - vote-weighted mean of p (weights = previous votes); margin = margin_lag1 + national swing + relative swing"},
              open(MODELS / "model1_swing_config.json", "w"), indent=2)
    full = df
    final_t = lgb.LGBMRegressor(**PARAMS).fit(full[FEATURES], full.rel_turnout, sample_weight=np.sqrt(full.w))
    final_t.booster_.save_model(str(MODELS / "model1_lgbm_turnout.txt"))
    out = test[["county_fips", "state_po", "margin_lag1", "margin", "swing", "rel_swing"]].copy()
    out["rel_swing_pred"] = preds[chosen]
    out["margin_pred_nat0"] = out.margin_lag1 + out.rel_swing_pred
    out["rel_turnout_pred"] = pt
    out.to_csv(GOLD / "model1_predictions_2024.csv", index=False)

    # nowcast input of the application: every county, previous election = 2024, national swing = 0
    now_path = GOLD / "model1_nowcast.csv"
    if now_path.exists():
        now = pd.read_csv(now_path, dtype={"county_fips": str})
        # same derived feature as in load(): previous swing (2020 -> 2024) minus the 2024 national swing
        now["rel_swing_lag1"] = now.swing_lag1 - float(df.loc[df.year == TEST_YEAR, "nat_swing"].iloc[0])
        now_w = np.exp(now.log_votes_lag1)
        now_out = now[["county_fips", "state_po", "margin_lag1"]].copy()
        now_out["rel_swing_pred"] = center(k_final * final.predict(now[FEATURES]), now_w)
        now_out["margin_pred_nat0"] = now_out.margin_lag1 + now_out.rel_swing_pred
        now_out["rel_turnout_pred"] = final_t.predict(now[FEATURES])
        now_out["votes_lag1"] = now_w.round().astype("int64")
        now_out["model"] = chosen
        now_out.to_csv(GOLD / "model1_predictions_nowcast.csv", index=False)
        say(f"- Nowcast: {len(now_out):,} counties predicted with {chosen} (scale {100 * k_final:.2f} pp per SD); "
            "app margin = margin_pred_nat0 + national-swing slider.")
        say()

    # --- figures
    fig, axes = plt.subplots(2, 2, figsize=(11, 8.6))
    for ax, name in zip(axes.ravel(), makers):
        ax.scatter(100 * preds[name], 100 * test.rel_swing, s=4, alpha=0.3, color="#333333")
        lim = (-12, 12)
        ax.plot(lim, lim, color="#C44E52", lw=1)
        ax.set(xlim=lim, ylim=lim, xlabel="Predicted relative swing (pp)", ylabel="Actual relative swing (pp)",
               title=f"{name}, 2024 held out")
    save(fig, "fig_m1_pred_vs_actual.png")

    if chosen == "Ridge regression":
        coef = pd.Series(ridge[-1].coef_, index=FEATURES).sort_values()
        fig, ax = plt.subplots(figsize=(6, 4.5))
        ax.barh(coef.index, coef.values, color=np.where(coef.values > 0, "#3B6FB6", "#C8102E"))
        ax.set_xlabel("Standardised coefficient (+ = more Democratic than the national swing)")
        ax.set_title("Model 1 (ridge) coefficients")
        save(fig, "fig_m1_ridge_coefficients.png")
    imp = pd.Series(gbm.booster_.feature_importance("gain"), index=FEATURES)
    imp = (imp / imp.sum()).sort_values()
    fig, ax = plt.subplots(figsize=(6, 4.5))
    ax.barh(imp.index, 100 * imp.values, color="#4C72B0")
    ax.set_xlabel("Share of total gain (%)")
    ax.set_title("Model 1 feature importance (LightGBM gain, comparison model)")
    save(fig, "fig_m1_importance.png")
    say("- Most important LightGBM features: " + ", ".join(f"{k} {100 * v:.0f}%" for k, v in
                                                   imp.sort_values(ascending=False).head(5).items()) + ".")
    say()

    st = state_results(test.assign(_m=test.margin_lag1 + nat_true + preds[chosen]), "_m")
    sw = st.loc[list(SWING_STATES)]
    fig, ax = plt.subplots(figsize=(6.5, 3.6))
    x = np.arange(len(sw))
    ax.bar(x - 0.18, 100 * sw.actual, 0.36, label="Actual 2024", color="#333333")
    ax.bar(x + 0.18, 100 * sw.pred, 0.36, label="Model 1 (national swing known)", color="#4C72B0")
    ax.axhline(0, color="black", lw=0.8)
    ax.set_xticks(x, [f"{s}\n({SWING_STATES[s]})" for s in sw.index])
    ax.set_ylabel("D-R margin (pp)")
    ax.set_title("Swing states 2024 (electoral votes in brackets)")
    ax.legend(frameon=False, fontsize=8)
    save(fig, "fig_m1_swing_states.png")

    json.dump({"results": res.to_dict(orient="records"), "chosen": chosen, "validation_wmae_pp": val,
               "scale_pp_per_sd": {**scale, "final": k_final},
               "turnout": {"mae_lgbm_pct": mae_t, "mae_uniform_pct": mae_t0},
               "national_swing": df.groupby("year").nat_swing.first().to_dict()},
              open(REPORTS / "model1_metrics.json", "w"), indent=2, default=float)
    (REPORTS / "model1_metrics.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
