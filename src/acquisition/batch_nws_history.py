"""NOAA NWS alerts - history for the early-voting windows (Iowa Environmental Mesonet VTEC archive).

The NWS API keeps only about seven days of alerts, so the history comes from the IEM archive of
parsed watch/warning/advisory (VTEC) events (non-convective products from 12 Nov 2005).
API:    https://mesonet.agron.iastate.edu/cgi-bin/request/gis/watchwarn.py  (no key)
        docs: same URL with ?help
Areas:  NWS zone-county correlation files (pipe-delimited, no key), newest first; an older file is
        only used for zones missing from the newer ones (zones are renumbered from time to time):
        https://www.weather.gov/source/gis/Shapefiles/County/bp18mr25.dbx, .../bp10nv20.dbx
        (versions are listed on https://www.weather.gov/gis/ZoneCounty)
        Zones retired before both files can be added by hand in
        data/reference/nws_zone_county_manual.csv (columns ugc,county_fips); unmapped zones are logged.

Windows: the same 47-day windows as the early votes, weather and accidents (2016, 2020, 2022, 2024).
Output: data/bronze/nws_history/<state>_<start>_<end>.csv     raw IEM rows, unchanged (.zip kept if
                                                              the server returned a ZIP)
        data/reference/nws_zone_county.csv                    zone UGC -> county FIPS
        data/silver/nc_alerts_events.csv                      one row per alert x county
        data/silver/nc_alerts_election_windows.csv            county x day features (alert_features.py)
"""
from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

import pandas as pd

from alert_features import (county_day_features, from_iem, read_zone_county, to_county_rows,
                            ugc_to_fips, zone_map_from)
from batch_open_meteo import SAMPLE_END, SAMPLE_START
from batch_us_accidents import election_windows
from common import BRONZE, REFERENCE, SILVER, download, get_logger, make_session, write_manifest

SOURCE = "nws_history"
URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/gis/watchwarn.py"
ZC_BASE = "https://www.weather.gov/source/gis/Shapefiles/County/"
ZC_FILES = ["bp18mr25.dbx", "bp10nv20.dbx"]   # newest first
MANUAL_ZC = REFERENCE / "nws_zone_county_manual.csv"
LOOKBACK_DAYS = 3  # alerts issued shortly before the window can still be in effect inside it
log = get_logger(SOURCE)


def windows() -> dict[str, tuple[str, str]]:
    w = election_windows()            # 2016, 2020, 2022
    w["2024"] = (SAMPLE_START, SAMPLE_END)
    return dict(sorted(w.items()))


def reference_tables(state: str) -> tuple[list[str], dict[str, str]]:
    ref = pd.read_csv(REFERENCE / "county_centroids.csv", dtype={"county_fips": str})
    state_fips = ref.assign(st=ref["county_fips"].str[:2]).groupby("state")["st"].first().to_dict()
    return sorted(ref.loc[ref["state"] == state, "county_fips"]), state_fips


def zone_county(session, files: list[str] = ZC_FILES) -> pd.DataFrame:
    """Zone -> county pairs; a zone is taken from the newest file that contains it."""
    parts, known = [], set()
    for name in files:
        raw = download(ZC_BASE + name, REFERENCE / name, SOURCE, session)
        if raw is None:
            raise RuntimeError(f"Zone-county file not available: {ZC_BASE + name}. Download it from "
                               "https://www.weather.gov/gis/ZoneCounty and save it in data/reference/")
        zc = read_zone_county(raw)
        zc = zc[~zc["ugc"].isin(known)].assign(source=name)
        known |= set(zc["ugc"])
        parts.append(zc)
    if MANUAL_ZC.exists():
        man = pd.read_csv(MANUAL_ZC, dtype=str)[["ugc", "county_fips"]]
        parts.append(man[~man["ugc"].isin(known)].assign(source=MANUAL_ZC.name))
    out = pd.concat(parts, ignore_index=True)
    out.to_csv(REFERENCE / "nws_zone_county.csv", index=False)
    return out


def as_csv(path: Path) -> Path:
    """accept=csv returns a CSV; the shapefile option returns a ZIP with a CSV inside.
    A ZIP is kept unchanged (renamed to .zip) and its CSV is extracted next to it."""
    csv = path.with_suffix(".csv")
    if path.read_bytes()[:2] != b"PK":
        return path.replace(csv) if path != csv else csv
    zpath = path.replace(path.with_suffix(".zip"))
    with zipfile.ZipFile(zpath) as z:
        member = next(m for m in z.namelist() if m.lower().endswith(".csv"))
        csv.write_bytes(z.read(member))
    return csv


def fetch_window(session, state: str, start: str, end: str) -> Path | None:
    csv = BRONZE / SOURCE / f"{state}_{start}_{end}.csv"
    if csv.exists() and csv.stat().st_size > 0:
        log.info("Already downloaded, skipping: %s", csv.name)
        return csv
    sts = (pd.Timestamp(start) - pd.Timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%dT00:00Z")
    ets = (pd.Timestamp(end) + pd.Timedelta(days=1)).strftime("%Y-%m-%dT12:00Z")
    params = {"accept": "csv", "timeopt": "1", "sts": sts, "ets": ets,
              "location_group": "states", "states": state}
    raw = download(URL, csv.with_suffix(".download"), SOURCE, session, params=params, timeout=300)
    return as_csv(raw) if raw else None


def run(state: str = "NC") -> str | None:
    if not (REFERENCE / "county_centroids.csv").exists():
        log.error("Missing data/reference/county_centroids.csv - run batch_county_centroids.py first")
        return None
    s = make_session()
    counties, state_fips = reference_tables(state)
    zmap = zone_map_from(zone_county(s))

    events, days = [], []
    for year, (start, end) in windows().items():
        path = fetch_window(s, state, start, end)
        if path is None:
            raise RuntimeError(f"IEM download failed for {state} {start}..{end}")
        raw = pd.read_csv(path, dtype=str)
        alerts = from_iem(raw, state)
        rows, unmapped = to_county_rows(alerts, zmap, state_fips)
        missing = sorted({u for u in alerts["ugc"] if not ugc_to_fips(u, zmap, state_fips)})
        if missing:
            log.warning("%s: %d alert rows in zones without a county mapping: %s (add them to %s)",
                        year, unmapped, ", ".join(missing), MANUAL_ZC.name)
        feat = county_day_features(rows, counties, start, end)
        log.info("%s %s..%s: %d raw rows, %d county/zone rows, %d unmapped UGC, %d alert-county rows, "
                 "%d county-days with an alert", year, start, end, len(raw), len(alerts), unmapped,
                 len(rows), int((feat["max_significance"] > 0).sum()))
        write_manifest(SOURCE, URL, path, "ok", election=year, raw_rows=len(raw),
                       ugc_rows=len(alerts), unmapped_ugc=unmapped, unmapped_zones=missing,
                       alert_county_rows=len(rows))
        if alerts.empty:
            raise ValueError(f"No county/zone alerts for {state} {start}..{end} - check the IEM request")
        events.append(rows.assign(election=year))
        days.append(feat.assign(election=year))

    ev = pd.concat(events, ignore_index=True)
    ev.to_csv(SILVER / f"{state.lower()}_alerts_events.csv", index=False)
    out = SILVER / f"{state.lower()}_alerts_election_windows.csv"
    pd.concat(days, ignore_index=True).to_csv(out, index=False)
    log.info("Alerts: %d alert-county rows; features -> %s", len(ev), out)
    return str(out)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--state", default="NC")
    run(p.parse_args().state)
