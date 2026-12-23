"""Live road events of North Carolina (DriveNC), read from MongoDB.

Written every minute by src/acquisition/collect_drivenc.py on the data VM:
  live_road_events  one document per event: fields of the event, first_seen (when it appeared), last_seen
  live_status       {_id: "drivenc", polled_at, active}: the last successful poll
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

from pymongo.errors import PyMongoError

import nowcast_service as ns

CACHE_S = 5            # many open browsers = still one database query every 5 s
_lock = threading.Lock()
_cache: dict[int, tuple[float, dict]] = {}


def _iso(t: datetime | None) -> str | None:
    return t.replace(tzinfo=timezone.utc).isoformat(timespec="seconds") if t else None      # MongoDB returns naive UTC


def road_events(minutes: int) -> dict:
    """minutes > 0: events that appeared in the last `minutes`; minutes = 0: all events active at the last poll."""
    with _lock:
        hit = _cache.get(minutes)
        if hit and time.monotonic() - hit[0] < CACHE_S:
            return hit[1]
        if not ns.DATABASE_URL:
            raise ns.Unavailable("DATABASE_URL is not set")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            db = ns._db()
            status = db.live_status.find_one({"_id": "drivenc"})
            if status is None:
                raise ns.Unavailable("no live road events yet: start the drivenc-collector on the data VM")
            query = ({"first_seen": {"$gt": now - timedelta(minutes=minutes)}} if minutes
                     else {"last_seen": {"$gte": status["polled_at"]}})
            rows = list(db.live_road_events.find(query).sort("first_seen", -1).limit(2000))
        except PyMongoError as e:
            raise ns.Unavailable(f"live data not available: {e.__class__.__name__}") from e
        events = [{"id": r["_id"], "kind": r["kind"], "type": r.get("type"), "road": r.get("road"),
                   "direction": r.get("direction"), "county": r.get("county"), "severity": r.get("severity"),
                   "full_closure": bool(r.get("full_closure")), "lon": r["lon"], "lat": r["lat"],
                   "start": r.get("start"), "planned_end": r.get("planned_end"), "first_seen": _iso(r["first_seen"]),
                   "age_s": max(0, round((now - r["first_seen"]).total_seconds()))} for r in rows]
        out = {"polled_at": _iso(status["polled_at"]), "poll_age_s": max(0, round((now - status["polled_at"]).total_seconds())),
               "active": status.get("active"), "minutes": minutes, "events": events}
        _cache[minutes] = (time.monotonic(), out)
        return out
