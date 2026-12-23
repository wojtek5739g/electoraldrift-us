"""ElectoralDrift US - serving API (Milestone 3).

- Certified 2024 presidential results for North Carolina (county polygons, GeoJSON file).
- Nowcast "the election held today" for NC, computed live from the serving collections in MongoDB
  (loaded by src/batch/load_serving.py on the data VM): Model 1 county margins + Model 2 election-day
  effects of weather, NWS alerts and accidents; the what-if sliders are query parameters.
Features planned for later milestones are listed in /api/features so the UI can show them as "coming soon".
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

import live_service
import nowcast_service as ns

ASSETS = Path(os.getenv("EDUS_ASSETS", Path(__file__).parent / "assets"))
AVAILABLE = {("NC", 2024): "nc_2024_counties.geojson"}

app = FastAPI(title="ElectoralDrift US API", version="0.4.0", root_path=os.getenv("ROOT_PATH", ""))
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "http://localhost:5173").split(","),
    allow_methods=["GET"],
    allow_headers=["*"],
)


@lru_cache(maxsize=8)
def _load(filename: str) -> dict:
    path = ASSETS / filename
    if not path.exists():
        raise HTTPException(503, f"Data file {filename} not deployed")
    return json.loads(path.read_text(encoding="utf-8"))


@app.get("/api/health")
def health() -> dict:
    """Liveness: always ok while the process runs; `nowcast` says whether the serving data are usable."""
    try:
        meta = ns.data()["meta"]
        nowcast = {"ok": True, "generated_at": meta.get("generated_at")}
    except ns.Unavailable as e:
        nowcast = {"ok": False, "error": str(e)}
    return {"status": "ok", "datasets": [f"{s}-{y}" for s, y in AVAILABLE], "nowcast": nowcast}


@app.get("/api/results/{year}/{state}/counties")
def county_results(year: int, state: str) -> dict:
    """County polygons with 2024 presidential results as GeoJSON properties."""
    key = (state.upper(), year)
    if key not in AVAILABLE:
        raise HTTPException(404, f"No results for {state.upper()} {year} yet")
    return _load(AVAILABLE[key])


@app.get("/api/results/{year}/{state}/summary")
def state_summary(year: int, state: str) -> dict:
    data = county_results(year, state)
    tot = {"dem": 0, "rep": 0, "other": 0, "total": 0}
    for f in data["features"]:
        for k in tot:
            tot[k] += f["properties"].get(k) or 0
    two = tot["dem"] + tot["rep"]
    return {**tot, "state": state.upper(), "year": year,
            "margin_pp": round((tot["rep"] - tot["dem"]) / two * 100, 2) if two else None,
            "counties": len(data["features"])}


def _nowcast_state(state: str) -> None:
    if state.upper() != "NC":
        raise HTTPException(404, f"Nowcast for {state.upper()} not available yet (North Carolina only)")


def _bounded(name: str, value: float) -> float:
    lo, hi = ns.LIMITS[name]
    if not lo <= value <= hi:
        raise HTTPException(422, f"{name} must be between {lo} and {hi}")
    return value


@app.get("/api/nowcast/{state}")
def nowcast(state: str,
            swing_pp: float = Query(0.0, description="statewide swing in pp, > 0 = towards Republicans"),
            rain_mm: float = Query(0.0, description="extra precipitation on election day, every county (mm)"),
            gust_kmh: float = Query(0.0, description="change in max wind gusts (km/h)"),
            temp_c: float = Query(0.0, description="change in max temperature (degC)"),
            alerts: str = Query("", description="comma-separated NWS alerts switched on in every county: "
                                               "warning_any, advisory_any, flood_alert, wind_alert"),
            accidents_rel: float = Query(0.0, description="what-if change in relative road-accident level")) -> dict:
    """County predictions for "the election held today" under the given scenario (Model 1 + Model 2)."""
    _nowcast_state(state)
    picked = tuple(a for a in alerts.split(",") if a)
    bad = [a for a in picked if a not in ns.ALERTS]
    if bad:
        raise HTTPException(422, f"unknown alerts {bad}; use {list(ns.ALERTS)}")
    args = {k: _bounded(k, v) for k, v in {"swing_pp": swing_pp, "rain_mm": rain_mm, "gust_kmh": gust_kmh,
                                           "temp_c": temp_c, "accidents_rel": accidents_rel}.items()}
    try:
        return ns.nowcast(alerts=picked, **args)
    except ns.Unavailable as e:
        raise HTTPException(503, str(e)) from e


@app.get("/api/nowcast/{state}/info")
def nowcast_info(state: str) -> dict:
    """Model 2 effects with 95% intervals, party support, slider limits and model metadata."""
    _nowcast_state(state)
    try:
        return ns.info()
    except ns.Unavailable as e:
        raise HTTPException(503, str(e)) from e


@app.get("/api/live/{state}/road-events")
def live_road_events(state: str,
                     minutes: int = Query(5, ge=0, le=60, description="events that appeared in the last N minutes; "
                                                                       "0 = all events active now")) -> dict:
    """Live road events (DriveNC), updated every minute by the collector on the data VM."""
    _nowcast_state(state)
    try:
        return live_service.road_events(minutes)
    except ns.Unavailable as e:
        raise HTTPException(503, str(e)) from e


@app.get("/api/features")
def features() -> list[dict]:
    """Feature flags shown in the UI. Only enabled ones are clickable."""
    return [
        {"id": "results_2024", "label": "2024 results by county", "enabled": True},
        {"id": "nowcast", "label": "Nowcast: the election held today (Model 1 + Model 2)", "enabled": True},
        {"id": "scenario_sliders", "label": "Scenario sliders (swing, weather, NWS alerts, accidents)", "enabled": True},
        {"id": "road_events", "label": "Live road events (DriveNC)", "enabled": True},
        {"id": "live_feeds", "label": "Live weather forecast and NWS alerts (streaming)", "enabled": False},
        {"id": "nws_alerts", "label": "NWS weather alerts overlay", "enabled": False},
        {"id": "faa_status", "label": "FAA airport status overlay", "enabled": False},
        {"id": "nc_absentee", "label": "NC early & mail ballot model", "enabled": False},
        {"id": "history", "label": "Historical elections 2000-2020", "enabled": False},
        {"id": "all_states", "label": "All states + 270 EV bar", "enabled": False},
        {"id": "disinfo", "label": "Disinformation signals", "enabled": False},
    ]
