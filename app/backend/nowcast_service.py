"""Nowcast for North Carolina, computed live from the serving tables in Postgres.

Same formulas as src/analytics/nowcast.py (the batch version that writes the report); this copy uses numpy
only, so the API image stays small. The inputs are loaded by src/batch/load_serving.py on the data VM.

  - early and mail ballots per county x registration group: fixed (base election 2024);
  - election-day ballots: x exp(sum_f coef_f * (today_f - base_f) / unit_f), Model 2 effects;
  - P(vote Democratic) per group: statewide ecological regression, shifted per county on the logit scale
    so that at base conditions the county reproduces the Model 1 margin (+ national swing).
margin_pp = (rep - dem) / (dem + rep) * 100: > 0 = Republican lead (as everywhere in the app).
"""
from __future__ import annotations

import os
import threading
import time

import numpy as np
import psycopg

DATABASE_URL = os.getenv("DATABASE_URL", "")
RELOAD_S = 60          # how often to check whether the batch job loaded new inputs
WEATHER = {"precipitation_sum": ("precip_10mm", 10.0), "wind_gusts_10m_max": ("gust_10kmh", 10.0),
           "temperature_2m_max": ("temp_10c", 10.0)}
ALERTS = {"warning_any": ("warning_any", 1.0), "advisory_any": ("advisory_any", 1.0),
          "flood_alert": ("flood_alert", 1.0), "wind_alert": ("wind_alert", 1.0)}
CONDITIONS = {**WEATHER, **ALERTS}
LIMITS = {"swing_pp": (-15.0, 15.0), "rain_mm": (0.0, 75.0), "gust_kmh": (-30.0, 60.0),
          "temp_c": (-20.0, 20.0), "accidents_rel": (-2.0, 5.0)}

_lock = threading.Lock()
_cache: dict = {"data": None, "checked": 0.0, "version": None}


class Unavailable(Exception):
    """Serving tables missing or database unreachable."""


def _expit(x):
    return 1.0 / (1.0 + np.exp(-x))


def _logit(p):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def _fetch() -> dict:
    with psycopg.connect(DATABASE_URL, connect_timeout=5) as conn, conn.cursor() as cur:
        meta = dict(cur.execute("SELECT key, value FROM serving.nowcast_meta").fetchall())
        cols = ["county_fips", "name", "dem", "rep", "other", "total", "margin_pred_nat0", "two_party_base",
                "other_share", *CONDITIONS]
        rows = cur.execute(f"SELECT {', '.join(cols)} FROM serving.nowcast_county ORDER BY county_fips").fetchall()
        support = dict(cur.execute("SELECT party, p_dem FROM serving.nowcast_support").fetchall())
        ballots = cur.execute("SELECT county_fips, party, early, eday FROM serving.nowcast_ballots").fetchall()
        effects = cur.execute("SELECT feature, model, coef, se, irr, irr_low, irr_high, p_value "
                              "FROM serving.nowcast_effects ORDER BY feature").fetchall()
    fips = [r[0] for r in rows]
    idx = {f: i for i, f in enumerate(fips)}
    parties = sorted(support)
    pidx = {p: j for j, p in enumerate(parties)}
    early, eday = np.zeros((len(fips), len(parties))), np.zeros((len(fips), len(parties)))
    for f, p, e, d in ballots:
        early[idx[f], pidx[p]], eday[idx[f], pidx[p]] = e, d
    col = lambda name: np.array([np.nan if r[cols.index(name)] is None else float(r[cols.index(name)])
                                 for r in rows])
    return {
        "meta": meta, "fips": fips, "names": [r[1] for r in rows], "parties": parties,
        "dem": col("dem"), "rep": col("rep"), "other": col("other"),
        "margin_model1": col("margin_pred_nat0"), "two_party": col("two_party_base"), "other_share": col("other_share"),
        "base": {c: col(c) for c in CONDITIONS},
        "base_logit": _logit(np.array([support[p] for p in parties])), "support": support,
        "early": early, "eday": eday,
        "effects": {r[0]: {"model": r[1], "coef": r[2], "se": r[3], "irr": r[4], "irr_low": r[5],
                           "irr_high": r[6], "p_value": r[7]} for r in effects},
    }


def data() -> dict:
    """Serving inputs, reloaded when the batch job has loaded a new version (checked every RELOAD_S)."""
    with _lock:
        now = time.monotonic()
        if _cache["data"] is not None and now - _cache["checked"] < RELOAD_S:
            return _cache["data"]
        if not DATABASE_URL:
            raise Unavailable("DATABASE_URL is not set")
        try:
            if _cache["data"] is not None:
                with psycopg.connect(DATABASE_URL, connect_timeout=5) as conn:
                    v = conn.execute("SELECT value FROM serving.nowcast_meta WHERE key = 'generated_at'").fetchone()
                if v and v[0] == _cache["version"]:
                    _cache["checked"] = now
                    return _cache["data"]
            d = _fetch()
        except psycopg.Error as e:
            if _cache["data"] is not None:          # keep serving the last good inputs
                _cache["checked"] = now
                return _cache["data"]
            raise Unavailable(f"serving tables not available: {e.__class__.__name__}") from e
        if not d["fips"]:
            raise Unavailable("serving tables are empty: run src/batch/load_serving.py")
        _cache.update(data=d, checked=now, version=d["meta"].get("generated_at"))
        return d


def _offsets(d: dict, target_dem: np.ndarray) -> np.ndarray:
    """Per-county logit shift (vectorised bisection; the share is increasing in the shift)."""
    n = d["early"] + d["eday"]
    tot = n.sum(axis=1)
    lo, hi = np.full(len(tot), -15.0), np.full(len(tot), 15.0)
    for _ in range(60):
        mid = (lo + hi) / 2
        share = (n * _expit(d["base_logit"][None, :] + mid[:, None])).sum(axis=1) / np.maximum(tot, 1e-9)
        up = share < target_dem
        lo, hi = np.where(up, mid, lo), np.where(up, hi, mid)
    return np.where(tot > 0, (lo + hi) / 2, 0.0)


def _multiplier(d: dict, rain_mm, gust_kmh, temp_c, alerts, accidents_rel):
    base = d["base"]
    today = {c: np.nan_to_num(v.copy(), nan=0.0) for c, v in base.items()}
    today["precipitation_sum"] = np.clip(today["precipitation_sum"] + rain_mm, 0, None)
    today["wind_gusts_10m_max"] = today["wind_gusts_10m_max"] + gust_kmh
    today["temperature_2m_max"] = today["temperature_2m_max"] + temp_c
    for a in alerts:
        today[a] = np.ones_like(today[a])
    dxs = {feat: np.nan_to_num((today[c] - np.nan_to_num(base[c], nan=0.0)) / unit)
           for c, (feat, unit) in CONDITIONS.items()}
    dxs["accidents_rel_c"] = np.full(len(d["fips"]), float(accidents_rel))
    point = np.zeros(len(d["fips"]))
    lo, hi = point.copy(), point.copy()
    for feat, dx in dxs.items():
        e = d["effects"].get(feat)
        if e is None:
            continue
        a, z = (e["coef"] - 1.96 * e["se"]) * dx, (e["coef"] + 1.96 * e["se"]) * dx
        point, lo, hi = point + e["coef"] * dx, lo + np.minimum(a, z), hi + np.maximum(a, z)
    return np.exp(point), np.exp(lo), np.exp(hi), today


def _votes(d: dict, delta: np.ndarray, mult: np.ndarray):
    p = _expit(d["base_logit"][None, :] + delta[:, None])
    ballots = d["early"] + d["eday"] * mult[:, None]
    base_ballots = (d["early"] + d["eday"]).sum(axis=1)
    scale = np.where(base_ballots > 0, d["two_party"] / np.maximum(base_ballots, 1), 0)
    dem = (ballots * p).sum(axis=1) * scale
    rep = (ballots * (1 - p)).sum(axis=1) * scale
    other = (dem + rep) * d["other_share"] / (1 - d["other_share"])
    return dem, rep, other


def _mpp(dem, rep):
    return (rep - dem) / np.maximum(rep + dem, 1e-9) * 100


def nowcast(swing_pp: float = 0.0, rain_mm: float = 0.0, gust_kmh: float = 0.0, temp_c: float = 0.0,
            alerts: tuple[str, ...] = (), accidents_rel: float = 0.0) -> dict:
    d = data()
    margin_dr = np.clip(d["margin_model1"] - swing_pp / 100, -0.99, 0.99)       # Model 1 convention: D - R
    delta = _offsets(d, (1 + margin_dr) / 2)
    mult, mlo, mhi, today = _multiplier(d, rain_mm, gust_kmh, temp_c, alerts, accidents_rel)
    dem, rep, other = _votes(d, delta, mult)
    dl, rl, _ = _votes(d, delta, mlo)
    dh, rh, _ = _votes(d, delta, mhi)
    m, ml, mh = _mpp(dem, rep), _mpp(dl, rl), _mpp(dh, rh)
    m_2024 = _mpp(d["dem"], d["rep"])
    counties = {}
    for i, f in enumerate(d["fips"]):
        dm, rp, ot = int(round(dem[i])), int(round(rep[i])), int(round(other[i]))
        counties[f] = {
            "dem": dm, "rep": rp, "other": ot, "total": dm + rp + ot,
            "margin_pp": round(float(m[i]), 2),
            "margin_pp_low": round(float(min(ml[i], mh[i])), 2), "margin_pp_high": round(float(max(ml[i], mh[i])), 2),
            "margin_pp_model1": round(float(-margin_dr[i] * 100), 2), "margin_pp_2024": round(float(m_2024[i]), 2),
            "election_day_multiplier": round(float(mult[i]), 4),
            "early_ballots": int(round(d["early"][i].sum())),
            "election_day_ballots": int(round(d["eday"][i].sum() * mult[i])),
            "weather": {c: round(float(today[c][i]), 1) for c in WEATHER},
            "alerts": [a for a in ALERTS if today[a][i] > 0],
            "winner": "REP" if rp > dm else "DEM",
        }
    tot = {k: int(sum(c[k] for c in counties.values())) for k in ("dem", "rep", "other", "total")}
    state = lambda a, b: float((b.sum() - a.sum()) / (a.sum() + b.sum()) * 100)
    sl, sh = state(dl, rl), state(dh, rh)
    return {
        "counties": counties,
        "summary": {**tot, "margin_pp": round((tot["rep"] - tot["dem"]) / (tot["rep"] + tot["dem"]) * 100, 2),
                    "margin_pp_low": round(min(sl, sh), 2), "margin_pp_high": round(max(sl, sh), 2),
                    "margin_pp_model1": round(state(*_votes(d, delta, np.ones(len(d["fips"])))[:2]), 2),
                    "margin_pp_2024": round(state(d["dem"], d["rep"]), 2),
                    "winner": "REP" if tot["rep"] > tot["dem"] else "DEM",
                    "counties_rep": sum(c["winner"] == "REP" for c in counties.values()),
                    "counties_dem": sum(c["winner"] == "DEM" for c in counties.values()),
                    "election_day_ballots": sum(c["election_day_ballots"] for c in counties.values()),
                    "early_ballots": sum(c["early_ballots"] for c in counties.values())},
        "inputs": {"swing_pp": swing_pp, "rain_mm": rain_mm, "gust_kmh": gust_kmh, "temp_c": temp_c,
                   "alerts": list(alerts), "accidents_rel": accidents_rel},
        "meta": d["meta"],
    }


def info() -> dict:
    """Effects, party support, slider limits and metadata, for the UI labels."""
    d = data()
    return {"effects": d["effects"], "support": d["support"], "limits": LIMITS, "alerts": list(ALERTS),
            "meta": d["meta"]}
