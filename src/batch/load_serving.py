"""Load the nowcast inputs for North Carolina into the serving database (Postgres on the app VM).

The web app computes the nowcast live from these tables (each slider move = one request, < 50 ms),
with the same formulas as src/analytics/nowcast.py. Tables, in schema `serving`:
  nowcast_county   one row per county: certified 2024 votes, Model 1 margin (national swing 0),
                   weather and NWS alerts on the base election day
  nowcast_ballots  county x registration group (DEM, REP, UNA incl. OTHER): early + mail and election-day ballots
  nowcast_support  statewide P(vote Democratic) per registration group (ecological regression)
  nowcast_effects  Model 2 effects used by the nowcast (coef, se, IRR, 95% CI)
  nowcast_meta     key/value: when and from what the tables were built
Everything is replaced in one transaction, so the app never sees a half-loaded state.

Run on the data VM (DATABASE_URL points to the app VM over the private network):
  python src/batch/load_serving.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "analytics"))
import nowcast as nc  # noqa: E402

DDL = """
CREATE SCHEMA IF NOT EXISTS serving;
DROP TABLE IF EXISTS serving.nowcast_county, serving.nowcast_ballots, serving.nowcast_support,
                     serving.nowcast_effects, serving.nowcast_meta;
CREATE TABLE serving.nowcast_county (
    county_fips text PRIMARY KEY, name text NOT NULL,
    dem integer NOT NULL, rep integer NOT NULL, other integer NOT NULL, total integer NOT NULL,
    margin_pred_nat0 double precision NOT NULL,      -- Model 1, (D - R) / (D + R), national swing 0
    two_party_base double precision NOT NULL, other_share double precision NOT NULL,
    precipitation_sum double precision, wind_gusts_10m_max double precision, temperature_2m_max double precision,
    warning_any double precision, advisory_any double precision, flood_alert double precision,
    wind_alert double precision
);
CREATE TABLE serving.nowcast_ballots (
    county_fips text NOT NULL REFERENCES serving.nowcast_county, party text NOT NULL,
    early double precision NOT NULL, eday double precision NOT NULL,
    PRIMARY KEY (county_fips, party)
);
CREATE TABLE serving.nowcast_support (party text PRIMARY KEY, p_dem double precision NOT NULL);
CREATE TABLE serving.nowcast_effects (
    feature text PRIMARY KEY, model text NOT NULL, coef double precision NOT NULL, se double precision NOT NULL,
    irr double precision NOT NULL, irr_low double precision NOT NULL, irr_high double precision NOT NULL,
    p_value double precision
);
CREATE TABLE serving.nowcast_meta (key text PRIMARY KEY, value text NOT NULL);
"""


def main() -> int:
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1
    b = nc.load()
    c = b.counties.reset_index()
    eff = pd.read_csv(nc.GOLD / "model2_nowcast_effects.csv")
    m1 = pd.read_csv(nc.GOLD / "model1_predictions_nowcast.csv", usecols=["model"]).model.iloc[0]

    county_cols = ["county_fips", "name", "dem", "rep", "other", "total", "margin_pred_nat0", "two_party_base",
                   "other_share", *nc.CONDITIONS]
    county_rows = [tuple(None if pd.isna(v) else (v.item() if hasattr(v, "item") else v) for v in r)
                   for r in c[county_cols].itertuples(index=False)]
    ballot_rows = [(f, p, float(b.early.loc[f, p]), float(b.eday.loc[f, p]))
                   for f in b.counties.index for p in nc.PARTIES]
    support_rows = [(p, float(v)) for p, v in b.support.items()]
    effect_rows = [(r.feature, r.model, float(r.coef), float(r.se), float(r.irr),
                    float(r.irr_low), float(r.irr_high), float(r.p_value)) for r in eff.itertuples()]
    meta = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "state": "NC", "base_year": str(nc.BASE_YEAR), "model1": str(m1),
            "model2": "Poisson GLM, " + ", ".join(sorted(eff.model.unique())),
            "support_bounds": f"{nc.SUPPORT_BOUNDS[0]}-{nc.SUPPORT_BOUNDS[1]}"}

    with psycopg.connect(url) as conn, conn.cursor() as cur:   # one transaction: commit at the end or nothing
        cur.execute(DDL)
        cur.executemany(f"INSERT INTO serving.nowcast_county ({', '.join(county_cols)}) "
                        f"VALUES ({', '.join(['%s'] * len(county_cols))})", county_rows)
        cur.executemany("INSERT INTO serving.nowcast_ballots VALUES (%s, %s, %s, %s)", ballot_rows)
        cur.executemany("INSERT INTO serving.nowcast_support VALUES (%s, %s)", support_rows)
        cur.executemany("INSERT INTO serving.nowcast_effects VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", effect_rows)
        cur.executemany("INSERT INTO serving.nowcast_meta VALUES (%s, %s)", list(meta.items()))
        counts = {t: cur.execute(f"SELECT count(*) FROM serving.{t}").fetchone()[0]
                  for t in ("nowcast_county", "nowcast_ballots", "nowcast_support", "nowcast_effects")}
    print("Loaded serving tables:", ", ".join(f"{t} {n}" for t, n in counts.items()), "|", meta["generated_at"])
    return 0 if counts["nowcast_county"] == 100 else 1


if __name__ == "__main__":
    sys.exit(main())
