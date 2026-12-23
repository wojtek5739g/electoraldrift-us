"""DriveNC - continuous collection of road events into Bronze files and the lakehouse bucket.

DriveNC publishes only what is happening now, without history. The live accident feature needs the usual number
of accidents per county (road_features.py: at least 28 days), so this service polls the API every minute, day and
night, until the streaming job of Milestone 4 (Redpanda + Spark) takes over.

Files, one per UTC day, in data/bronze/drivenc_events/ and s3://<LAKE_BUCKET>/bronze/drivenc_events/:
  events_<YYYYMMDD>.jsonl  one line per NEW or CHANGED event (all active events once at the start of the day and after
                           a restart); same records as stream_drivenc_events.py, so its --aggregate reads them
  polls_<YYYYMMDD>.csv     one line per poll: time, ok / error, active events, lines written. Shows for which hours
                           there is no data, so that a gap is never mistaken for "no accidents"
Changed files are uploaded every UPLOAD_EVERY_S seconds and when the service stops. A failed poll or upload is
logged and tried again; it never stops the service.

With DATABASE_URL set, every poll also updates the live view of the web application in MongoDB: live_road_events (one
document per event, removed a day after it was last seen) and live_status (time of the last poll).

Needs DRIVENC_API_KEY (and for the upload LAKE_BUCKET, S3_ENDPOINT and the AWS_* keys) in .env.
Runs on the data VM as the service `drivenc-collector` (deploy/data/docker-compose.yml):
    docker compose --env-file .env -f deploy/data/docker-compose.yml --profile collect up -d drivenc-collector
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common import BRONZE, get_json, get_logger, make_session
from stream_drivenc_events import ACCIDENT_PATTERN, BASE_URL, SOURCE, _RedactKey, county_lookup, to_record

UPLOAD_EVERY_S = 3600
GAP = timedelta(minutes=5)      # longer since the last poll: events found now did not necessarily appear now
FOLDER = BRONZE / SOURCE
log = get_logger("drivenc_collector")


class LiveStore:
    """Current road events in MongoDB, for the map of the web application."""

    def __init__(self, db):
        self.db, self.ready = db, False

    @staticmethod
    def document(rec: dict) -> dict | None:
        """Fields shown on the map, or None without usable coordinates."""
        try:
            lat, lon = float(rec["Latitude"]), float(rec["Longitude"])
        except (TypeError, ValueError):
            return None
        if not (24 < lat < 50 and -125 < lon < -66):
            return None
        text = (rec.get("EventSubType") or "").strip() or rec.get("EventType") or ""
        closed = bool(rec.get("IsFullClosure"))
        kind = "accident" if re.search(ACCIDENT_PATTERN, text, re.I) else "closure" if closed else "other"
        return {"kind": kind, "type": text, "road": rec.get("RoadwayName"), "direction": rec.get("DirectionOfTravel"),
                "county": rec.get("County"), "severity": rec.get("Severity"), "full_closure": closed, "lat": lat, "lon": lon,
                "start": rec.get("StartDate"), "planned_end": rec.get("PlannedEndDate")}

    def save(self, records: list[dict], now: datetime) -> None:
        from pymongo import UpdateOne
        if not self.ready:
            self.db.live_road_events.create_index("last_seen", expireAfterSeconds=24 * 3600)
            self.db.live_road_events.create_index("first_seen")
            self.ready = True
        now = now.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)
        status = self.db.live_status.find_one({"_id": "drivenc"})
        continuous = status is not None and now - status["polled_at"] <= GAP
        ops = []
        for rec in records:
            doc = self.document(rec)
            if doc is None or rec["ID"] is None:
                continue
            first = now
            if not continuous:        # first poll or after a pause: use the official start, so old events are not "new"
                try:
                    start = datetime.fromisoformat(rec["StartDate"]).astimezone(timezone.utc).replace(tzinfo=None)
                except (TypeError, ValueError):
                    start = now - GAP
                first = min(start, now)
            ops.append(UpdateOne({"_id": rec["ID"]}, {"$set": {**doc, "last_seen": now}, "$setOnInsert": {"first_seen": first}},
                                 upsert=True))
        if ops:
            self.db.live_road_events.bulk_write(ops, ordered=False)
        self.db.live_status.update_one({"_id": "drivenc"}, {"$set": {"polled_at": now, "active": len(ops)}}, upsert=True)


class Collector:
    def __init__(self, fetch, lookup: dict[str, str], folder: Path = FOLDER, upload=None, live=None):
        self.fetch, self.lookup, self.folder, self.upload_file = fetch, lookup, folder, upload
        self.live = live                          # LiveStore or None
        self.day, self.seen = None, {}            # event ID -> last written content (without times of the poll)
        self.uploaded: dict[Path, float] = {}     # file -> modification time at its last upload
        folder.mkdir(parents=True, exist_ok=True)

    def poll(self, now: datetime | None = None) -> int:
        """One poll. Returns the number of lines written, or -1 if the API call failed."""
        now = now or datetime.now(timezone.utc)
        day, stamp = now.strftime("%Y%m%d"), now.isoformat(timespec="seconds")
        if day != self.day:                       # every day file starts with all active events
            self.day, self.seen = day, {}
        status, n_events, lines, records, seen = "ok", 0, [], [], dict(self.seen)
        try:
            events = self.fetch()
            if not isinstance(events, list):      # e.g. an error message instead of the event list
                raise ValueError("the API did not return a list of events")
            n_events = len(events)
            for ev in events:
                rec = to_record(ev, stamp, self.lookup)
                records.append(rec)
                content = {k: v for k, v in rec.items() if k not in ("polled_at", "LastUpdated")}
                if seen.get(rec["ID"]) != content:
                    seen[rec["ID"]] = content
                    lines.append(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001  network, API or data error: note the gap, go on
            status, lines, seen = type(e).__name__, [], self.seen
            log.warning("Poll failed: %s: %s", status, e)
        if lines:
            with open(self.folder / f"events_{day}.jsonl", "a", encoding="utf-8") as f:
                f.writelines(lines)
        self.seen = seen
        path = self.folder / f"polls_{day}.csv"
        is_new = not path.exists()
        with open(path, "a", encoding="utf-8") as f:
            f.write(("polled_at,status,events,written\n" if is_new else "") + f"{stamp},{status},{n_events},{len(lines)}\n")
        if status == "ok" and self.live is not None:
            try:
                self.live.save(records, now)
            except Exception as e:  # noqa: BLE001  the files are complete; only the live map is late
                log.warning("Live view not updated: %s", type(e).__name__)
        return len(lines) if status == "ok" else -1

    def upload(self) -> int:
        """Upload the day files changed since their last upload. Returns the number of uploaded files."""
        if self.upload_file is None:
            return 0
        n = 0
        # day files only (events_20261224.jsonl), not the snapshots of stream_drivenc_events.py
        for path in sorted([*self.folder.glob("events_????????.jsonl"), *self.folder.glob("polls_????????.csv")]):
            mtime = path.stat().st_mtime
            if self.uploaded.get(path) == mtime:
                continue
            try:
                self.upload_file(path)
                self.uploaded[path] = mtime
                n += 1
            except Exception as e:  # noqa: BLE001  tried again at the next upload
                log.warning("Upload of %s failed: %s", path.name, type(e).__name__)
        return n


def s3_uploader():
    """Function that uploads one file to bronze/drivenc_events/ in the bucket, or None without LAKE_BUCKET."""
    bucket = os.environ.get("LAKE_BUCKET")
    if not bucket:
        log.warning("LAKE_BUCKET is not set: files stay on the local disk only")
        return None
    import boto3
    s3 = boto3.client("s3", endpoint_url=os.environ.get("S3_ENDPOINT"))
    return lambda path: s3.upload_file(str(path), bucket, f"bronze/{SOURCE}/{path.name}")


def live_store():
    """LiveStore for the application database, or None without DATABASE_URL."""
    url = os.environ.get("DATABASE_URL", "")
    if not url.startswith("mongodb"):
        log.warning("DATABASE_URL is not set: the live map is not updated")
        return None
    from pymongo import MongoClient
    return LiveStore(MongoClient(url, serverSelectionTimeoutMS=5000).get_default_database())


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--interval", type=int, default=60, help="seconds between polls (the API allows 10 calls per 60 s)")
    p.add_argument("--once", action="store_true", help="one poll and one upload, to check the key and the bucket")
    a = p.parse_args()
    if a.interval < 6:
        p.error("the API allows 10 calls per 60 s; use an interval of at least 6 s")
    key = os.environ.get("DRIVENC_API_KEY")
    if not key:
        log.error("DRIVENC_API_KEY is not set (add it to .env)")
        return 1
    for logger in (log, get_logger(SOURCE)):      # the key is part of the request URL: keep it out of the logs
        logger.addFilter(_RedactKey(key))
    session = make_session()
    url = f"{BASE_URL}/api/v2/get/event"
    c = Collector(lambda: get_json(url, SOURCE, session, params={"key": key, "format": "json"}),
                  county_lookup(), upload=s3_uploader(), live=live_store())
    if a.once:
        written = c.poll()
        uploaded = c.upload()
        log.info("One poll: %s, %d files uploaded", "FAILED" if written < 0 else f"{written} events written", uploaded)
        return 0 if written >= 0 and (uploaded or c.upload_file is None) else 1

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):   # "docker stop": finish and upload
        signal.signal(sig, lambda *_: stop.set())
    log.info("Collecting every %d s into %s", a.interval, FOLDER)
    next_upload = time.monotonic() + 60           # first upload soon after the start, then every hour
    while not stop.is_set():
        t0 = time.monotonic()
        c.poll()
        if time.monotonic() >= next_upload:
            log.info("Uploaded %d files", c.upload())
            next_upload = time.monotonic() + UPLOAD_EVERY_S
        stop.wait(max(1.0, a.interval - (time.monotonic() - t0)))
    log.info("Stopping, uploaded %d files", c.upload())
    return 0


if __name__ == "__main__":
    sys.exit(main())
