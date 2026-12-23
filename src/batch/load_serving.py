"""Load the nowcast inputs for North Carolina into the serving database (MongoDB on the app VM).

The web app computes the nowcast live from these documents (each slider move = one request, < 50 ms),
with the same formulas as src/analytics/nowcast.py. Collections:
  nowcast_counties  one document per county and version: certified 2024 votes, Model 1 margin (national
                    swing 0), weather and NWS alerts on the base election day, and the early + mail and
                    election-day ballots per registration group (DEM, REP, UNA incl. OTHER) embedded
  nowcast_models    one document per version: Model 2 effects (coef, se, IRR, 95% CI), statewide
                    P(vote Democratic) per registration group, and when / from what they were built
  serving_current   one document per state: the version the app must read
A load writes a complete new version first and then switches the pointer in serving_current. Updating one
document is atomic in MongoDB, so the app never sees a half-loaded state and no transaction (which would
need a replica set) is required. The last KEEP_VERSIONS versions stay for readers in progress and rollback.

Run on the data VM (DATABASE_URL points to the app VM over the private network):
  python src/batch/load_serving.py
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from pymongo import ASCENDING, MongoClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "analytics"))
import nowcast as nc  # noqa: E402

STATE = "NC"
KEEP_VERSIONS = 3
COUNTY_COLS = ["name", "dem", "rep", "other", "total", "margin_pred_nat0", "two_party_base", "other_share"]


def _plain(v):
    """numpy / pandas scalar -> plain Python value (BSON does not accept numpy types); NaN -> None."""
    if pd.isna(v):
        return None
    return v.item() if hasattr(v, "item") else v


def build(version: str) -> tuple[list[dict], dict]:
    """County documents and the model document of one version."""
    b = nc.load()
    eff = pd.read_csv(nc.GOLD / "model2_nowcast_effects.csv")
    m1 = pd.read_csv(nc.GOLD / "model1_predictions_nowcast.csv", usecols=["model"]).model.iloc[0]
    counties = [{
        "state": STATE, "version": version, "county_fips": fips,
        **{c: _plain(row[c]) for c in COUNTY_COLS},
        "base_conditions": {c: _plain(row[c]) for c in nc.CONDITIONS},
        "ballots": {p: {"early": float(b.early.loc[fips, p]), "eday": float(b.eday.loc[fips, p])}
                    for p in nc.PARTIES},
    } for fips, row in b.counties.iterrows()]
    cols = ["model", "coef", "se", "irr", "irr_low", "irr_high", "p_value"]
    model = {
        "state": STATE, "version": version,
        "support": {p: float(v) for p, v in b.support.items()},
        "effects": {r["feature"]: {c: _plain(r[c]) for c in cols} for r in eff.to_dict("records")},
        "meta": {"generated_at": version, "state": STATE, "base_year": str(nc.BASE_YEAR), "model1": str(m1),
                 "model2": "Poisson GLM, " + ", ".join(sorted(eff.model.unique())),
                 "support_bounds": f"{nc.SUPPORT_BOUNDS[0]}-{nc.SUPPORT_BOUNDS[1]}"},
    }
    return counties, model


def load(db, counties: list[dict], model: dict) -> None:
    """Write one version, check it, switch the pointer, drop old versions."""
    version = model["version"]
    key = {"state": STATE, "version": version}
    index = [("state", ASCENDING), ("version", ASCENDING)]
    db.nowcast_counties.create_index([*index, ("county_fips", ASCENDING)], unique=True)
    db.nowcast_models.create_index(index, unique=True)
    db.nowcast_counties.insert_many(counties)
    db.nowcast_models.insert_one(model)
    n = db.nowcast_counties.count_documents(key)
    if n != len(counties):
        raise RuntimeError(f"only {n} of {len(counties)} counties stored; the app keeps the previous version")
    db.serving_current.update_one({"_id": STATE}, {"$set": {"version": version}}, upsert=True)
    versions = sorted(db.nowcast_models.distinct("version", {"state": STATE}), reverse=True)
    old = {"state": STATE, "version": {"$in": versions[KEEP_VERSIONS:]}}
    db.nowcast_counties.delete_many(old)
    db.nowcast_models.delete_many(old)


def main() -> int:
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 1
    version = datetime.now(timezone.utc).isoformat(timespec="seconds")
    counties, model = build(version)
    if len(counties) != 100:
        print(f"expected 100 counties, got {len(counties)}: nothing loaded", file=sys.stderr)
        return 1
    with MongoClient(url, serverSelectionTimeoutMS=5000) as client:
        load(client.get_default_database(), counties, model)
    print(f"Loaded version {version}: {len(counties)} counties, {len(model['support'])} registration groups, "
          f"{len(model['effects'])} effects")
    return 0


if __name__ == "__main__":
    sys.exit(main())
