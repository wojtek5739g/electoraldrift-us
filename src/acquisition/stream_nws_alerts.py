"""NOAA NWS - active weather alerts, live (REST, GeoJSON), polled every 60 s.

API: https://api.weather.gov/alerts/active  (no key, but a User-Agent header with contact
info is REQUIRED - set env var EDUS_CONTACT to your e-mail).
Counties: properties.geocode.SAME = '0' + 5-digit FIPS (e.g. 037183 -> 37183).
Output: data/bronze/nws_alerts/alerts_<YYYYmmdd_HHMMSS>.jsonl - one line = one alert in one poll
        (with a list of county_fips, the VTEC codes and the UGC areas used by alert_features.py).
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime

import pandas as pd

from alert_features import county_day_features, from_live, to_county_rows, zone_map_from
from common import BRONZE, REFERENCE, SILVER, get_json, get_logger, make_session, now_utc, write_manifest

SOURCE = "nws_alerts"
URL = "https://api.weather.gov/alerts/active"
log = get_logger(SOURCE)


def same_to_fips(codes) -> list[str]:
    return sorted({c[-5:] for c in (codes or []) if len(c) == 6 and c.isdigit()})


def run(polls: int = 3, interval: int = 60, area: str | None = None) -> str:
    s = make_session()
    out = BRONZE / SOURCE / f"alerts_{datetime.now():%Y%m%d_%H%M%S}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with open(out, "w", encoding="utf-8") as f:
        for i in range(polls):
            params = {"area": area} if area else None
            data = get_json(URL, SOURCE, s, params=params, headers={"Accept": "application/geo+json"})
            polled = now_utc()
            for feat in data.get("features", []):
                p = feat.get("properties", {})
                geo = p.get("geocode", {})
                rec = {
                    "polled_at": polled, "id": p.get("id"), "event": p.get("event"),
                    "severity": p.get("severity"), "urgency": p.get("urgency"),
                    "effective": p.get("effective"), "onset": p.get("onset"),
                    "ends": p.get("ends"), "expires": p.get("expires"),
                    # VTEC + UGC: the same keys as the IEM history (see alert_features.py)
                    "vtec": (p.get("parameters") or {}).get("VTEC", []),
                    "ugc": geo.get("UGC", []),
                    "county_fips": same_to_fips(geo.get("SAME")),
                    "area_desc": p.get("areaDesc"),
                }
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            total += len(data.get("features", []))
            log.info("Poll %d/%d: %d active alerts", i + 1, polls, len(data.get("features", [])))
            if i < polls - 1:
                time.sleep(interval)
    write_manifest(SOURCE, URL, out, "ok", polls=polls, records=total)
    return str(out)


def aggregate_daily(state: str = "NC") -> str | None:
    """All saved polls -> county x day alert features with the same code as the history
    (batch_nws_history.py). Needs data/reference/nws_zone_county.csv from that script."""
    zc_path = REFERENCE / "nws_zone_county.csv"
    files = sorted((BRONZE / SOURCE).glob("alerts_*.jsonl"))
    if not zc_path.exists() or not files:
        log.error("Need %s (run batch_nws_history.py) and saved polls in %s", zc_path, BRONZE / SOURCE)
        return None
    recs = pd.concat([pd.read_json(f, lines=True) for f in files], ignore_index=True)
    if "vtec" not in recs.columns:
        log.error("Saved polls have no VTEC field - poll again with the current version of this script")
        return None
    ref = pd.read_csv(REFERENCE / "county_centroids.csv", dtype={"county_fips": str})
    state_fips = ref.assign(st=ref["county_fips"].str[:2]).groupby("state")["st"].first().to_dict()
    counties = sorted(ref.loc[ref["state"] == state, "county_fips"])
    zmap = zone_map_from(pd.read_csv(zc_path, dtype=str))
    alerts = from_live(recs)
    alerts = alerts[alerts["ugc"].str.startswith(state)]
    rows, unmapped = to_county_rows(alerts, zmap, state_fips)
    polled = pd.to_datetime(recs["polled_at"], utc=True).dt.tz_convert("America/New_York")
    feat = county_day_features(rows, counties, polled.min().strftime("%Y-%m-%d"),
                               polled.max().strftime("%Y-%m-%d"))
    out = SILVER / f"{state.lower()}_alerts_daily_live.csv"
    feat.to_csv(out, index=False)
    log.info("Live alerts: %d polls files, %d alert-county rows, %d unmapped UGC -> %s",
             len(files), len(rows), unmapped, out)
    return str(out)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--polls", type=int, default=3)
    p.add_argument("--interval", type=int, default=60)
    p.add_argument("--area", default=None, help="e.g. NC (default: whole US)")
    p.add_argument("--aggregate", action="store_true", help="only build daily features from saved polls")
    a = p.parse_args()
    aggregate_daily() if a.aggregate else run(a.polls, a.interval, a.area)
