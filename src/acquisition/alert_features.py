"""NWS alert features shared by the batch layer (IEM archive) and the speed layer (live NWS API).

Both layers describe an alert in the same way - one row per alert and NWS area:

    office, phenom, sig, etn, ugc, start, end      (start/end: UTC timestamps)

and this module turns those rows into one row per county and day with the Model 2 features.
Using one implementation in both layers keeps the training features and the live features
identical (the same idea as road_features.py).

Matching key: the VTEC code (phenomenon + significance, e.g. FF.W = flash flood warning). The live
API's `event`/`severity` texts are not used, because the IEM archive does not have them.

Areas: alerts are issued for counties (UGC 'NCC063') or forecast zones (UGC 'NCZ041').
- county UGC -> FIPS = state FIPS + the 3-digit county number,
- zone UGC   -> counties via the NWS zone-county correlation file (one zone may cover several
                counties and one county may be split into several zones).

Day definition: an alert counts on a county-day if it is in effect at any time during that day's
voting hours (07:00-19:30 local time; North Carolina is entirely in America/New_York).
"""
from __future__ import annotations

import re

import pandas as pd

# VTEC phenomenon codes grouped into the hazards that can affect getting to a polling place.
# Codes not listed here (marine, rip currents, fire weather, air quality, frost ...) are ignored.
GROUPS: dict[str, set[str]] = {
    "flood": {"FA", "FF", "FL", "CF"},          # areal / flash / river / coastal flood
    "wind": {"WI", "HW", "EW"},                 # wind advisory, high wind, extreme wind
    "winter": {"WS", "WW", "BZ", "IS", "LE", "ZR", "WC", "EC"},
    "tropical": {"TR", "HU", "TI", "HI", "SS"},  # tropical storm, hurricane, storm surge
    "heat": {"HT", "EH", "XH"},
    "storm": {"SV", "TO"},                      # severe thunderstorm, tornado
    "fog": {"FG"},                              # dense fog (road visibility)
}
PHENOM_GROUP = {code: g for g, codes in GROUPS.items() for code in codes}
# significance rank for max_significance: 0 none, 1 advisory, 2 watch, 3 warning
SIG_RANK = {"Y": 1, "A": 2, "W": 3}
FEATURES = ["n_warnings", "n_watches", "n_advisories", "max_significance",
            *[f"{g}_alert" for g in GROUPS]]

VOTING_START_H = 7.0     # 07:00 local time
VOTING_END_H = 19.5      # 19:30 local time
TZ = "America/New_York"

# /O.NEW.KRAH.FF.W.0012.241027T1800Z-241027T2300Z/
_VTEC = re.compile(r"/[OTEX]\.(\w{3})\.(\w{4})\.(\w{2})\.(\w)\.(\d{4})\.(\d{6}T\d{4}Z)-(\d{6}T\d{4}Z)/")
_NO_TIME = "000000T0000Z"


def _vtec_time(t: str) -> pd.Timestamp:
    return pd.to_datetime(t, format="%y%m%dT%H%MZ").tz_localize("UTC")


def parse_vtec(text: str) -> list[dict]:
    """All VTEC codes in a string -> list of dicts (action, office, phenom, sig, etn, begin, end).
    begin/end are None when VTEC uses 000000T0000Z ('already in effect' / 'until further notice')."""
    out = []
    for action, office, phenom, sig, etn, begin, end in _VTEC.findall(text or ""):
        out.append({
            "action": action, "office": office[-3:], "phenom": phenom, "sig": sig, "etn": int(etn),
            "begin": None if begin == _NO_TIME else _vtec_time(begin),
            "end": None if end == _NO_TIME else _vtec_time(end),
        })
    return out


# ------------------------------------------------------------------ areas (UGC -> county FIPS)

def read_zone_county(path) -> pd.DataFrame:
    """NWS zone-county correlation file (bpDDmmYY.dbx, pipe-delimited, no header):
    STATE|ZONE|CWA|NAME|STATE_ZONE|COUNTY|FIPS|TIME_ZONE|FE_AREA|LAT|LON
    -> DataFrame ugc ('NCZ041'), county_fips ('37063'), unique pairs."""
    cols = ["state", "zone", "cwa", "name", "state_zone", "county", "fips",
            "time_zone", "fe_area", "lat", "lon"]
    df = pd.read_csv(path, sep="|", header=None, names=cols, dtype=str, encoding="latin-1")
    df = df[df["fips"].fillna("").str.fullmatch(r"\d{5}")]
    if df.empty:
        raise ValueError(f"No valid rows in zone-county file {path}")
    df["ugc"] = df["state"].str.strip() + "Z" + df["zone"].str.strip().str.zfill(3)
    return df[["ugc", "fips"]].rename(columns={"fips": "county_fips"}).drop_duplicates().reset_index(drop=True)


def ugc_to_fips(ugc: str, zone_map: dict[str, list[str]], state_fips: dict[str, str]) -> list[str]:
    """'NCC063' -> ['37063'];  'NCZ041' -> counties of that zone;  unknown -> []."""
    ugc = (ugc or "").strip().upper()
    if len(ugc) != 6:
        return []
    if ugc[2] == "C":
        st = state_fips.get(ugc[:2])
        return [st + ugc[3:]] if st else []
    if ugc[2] == "Z":
        return zone_map.get(ugc, [])
    return []


def zone_map_from(zc: pd.DataFrame) -> dict[str, list[str]]:
    return zc.groupby("ugc")["county_fips"].apply(lambda s: sorted(set(s))).to_dict()


def to_county_rows(alerts: pd.DataFrame, zone_map: dict[str, list[str]],
                   state_fips: dict[str, str]) -> tuple[pd.DataFrame, int]:
    """alerts: office, phenom, sig, etn, ugc, start, end (one row per alert and UGC).
    Returns one row per alert and county (relevant hazards only, duplicates merged) and the
    number of UGCs that could not be mapped to a county."""
    a = alerts[alerts["phenom"].isin(PHENOM_GROUP) & alerts["sig"].isin(SIG_RANK)].copy()
    fips = a["ugc"].map(lambda u: ugc_to_fips(u, zone_map, state_fips))
    unmapped = int((fips.str.len() == 0).sum())
    a["county_fips"] = fips
    a = a.explode("county_fips").dropna(subset=["county_fips", "start", "end"])
    # one county can be reached through several zones of the same alert -> merge
    key = ["county_fips", "office", "phenom", "sig", "etn"]
    a = a.groupby(key, as_index=False).agg(start=("start", "min"), end=("end", "max"))
    a["group"] = a["phenom"].map(PHENOM_GROUP)
    return a, unmapped


# ------------------------------------------------------------------ county x day features

def county_day_features(rows: pd.DataFrame, counties: list[str], start: str, end: str,
                        tz: str = TZ) -> pd.DataFrame:
    """rows: output of to_county_rows. Returns the full county x day grid (start..end, local dates)
    with FEATURES (0 when no alert was in effect during voting hours)."""
    days = pd.date_range(start, end, freq="D")
    grid = pd.MultiIndex.from_product([sorted(counties), days.strftime("%Y-%m-%d")],
                                      names=["county_fips", "date"])
    out = pd.DataFrame(0, index=grid, columns=FEATURES)
    if not rows.empty:
        local_days = pd.DataFrame({"date": days.strftime("%Y-%m-%d")})
        local_days["v0"] = (days + pd.to_timedelta(VOTING_START_H, unit="h")).tz_localize(tz).tz_convert("UTC")
        local_days["v1"] = (days + pd.to_timedelta(VOTING_END_H, unit="h")).tz_localize(tz).tz_convert("UTC")
        hits = rows.merge(local_days, how="cross")
        hits = hits[(hits["start"] < hits["v1"]) & (hits["end"] > hits["v0"])]
        if not hits.empty:
            g = hits.groupby(["county_fips", "date"])
            agg = pd.DataFrame({
                "n_warnings": g["sig"].apply(lambda s: int((s == "W").sum())),
                "n_watches": g["sig"].apply(lambda s: int((s == "A").sum())),
                "n_advisories": g["sig"].apply(lambda s: int((s == "Y").sum())),
                "max_significance": g["sig"].apply(lambda s: max(SIG_RANK[x] for x in s)),
            })
            for grp in GROUPS:
                agg[f"{grp}_alert"] = g["group"].apply(lambda s, grp=grp: int((s == grp).any()))
            agg = agg[agg.index.isin(out.index)]
            out.loc[agg.index, FEATURES] = agg[FEATURES].astype(int).values
    return out.reset_index()


# ------------------------------------------------------------------ input adapters

# accept=csv uses long lowercase names; the shapefile DBF uses short ones -> map to the DBF names
IEM_CSV_NAMES = {"UTC_ISSUE": "ISSUED", "UTC_EXPIRE": "EXPIRED", "PHENOMENA": "PHENOM", "TYPE": "PHENOM",
                 "SIGNIFICANCE": "SIG", "EVENTID": "ETN", "UGC": "NWS_UGC"}


def from_iem(df: pd.DataFrame, state: str | None = None) -> pd.DataFrame:
    """IEM watch/warning archive (accept=csv, or the CSV/DBF of the shapefile ZIP) -> alert rows.
    Only county/zone-based rows (GTYPE = C) carry a UGC; polygon rows (GTYPE = P) are dropped -
    convective warnings (SV, TO, FF) are also listed as county rows, so little is lost.
    ISSUED/EXPIRED hold the final lifecycle times (after extensions or cancellation)."""
    d = df.rename(columns=str.upper).rename(columns=IEM_CSV_NAMES)
    need = {"WFO", "PHENOM", "SIG", "ETN", "GTYPE", "NWS_UGC", "ISSUED", "EXPIRED"}
    missing = need - set(d.columns)
    if missing:
        raise ValueError(f"Missing required IEM columns: {sorted(missing)}")
    d = d[d["GTYPE"] == "C"]
    if state:
        d = d[d["NWS_UGC"].astype(str).str.startswith(state)]

    def ts(col):
        return pd.to_datetime(d[col].astype(str).str.replace(r"\D", "", regex=True).str[:12],
                              format="%Y%m%d%H%M", errors="coerce", utc=True)

    return pd.DataFrame({
        "office": d["WFO"].astype(str), "phenom": d["PHENOM"].astype(str), "sig": d["SIG"].astype(str),
        "etn": pd.to_numeric(d["ETN"], errors="coerce").astype("Int64"), "ugc": d["NWS_UGC"].astype(str),
        "start": ts("ISSUED"), "end": ts("EXPIRED"),
    }).reset_index(drop=True)


def from_live(records: pd.DataFrame, poll_interval_s: int = 60) -> pd.DataFrame:
    """Live NWS records (stream_nws_alerts.py JSONL: polled_at, vtec, ugc, onset, ends, expires,
    effective) -> alert rows. The same alert repeats in every poll, so each VTEC event is kept once:
    start = earliest known start, end = its last announced end, but no later than shortly after the
    last poll in which it was still active (an alert that disappears early was cancelled)."""
    rows = []
    for r in records.to_dict("records"):
        vtecs = r.get("vtec")
        if not isinstance(vtecs, list) or not vtecs:
            continue  # alerts without VTEC (e.g. Special Weather Statements) are not modelled
        polled = pd.Timestamp(r["polled_at"]).tz_convert("UTC")
        msg_start = next((pd.Timestamp(r[k]).tz_convert("UTC") for k in ("onset", "effective")
                          if isinstance(r.get(k), str)), polled)
        msg_end = next((pd.Timestamp(r[k]).tz_convert("UTC") for k in ("ends", "expires")
                        if isinstance(r.get(k), str)), None)
        for v in parse_vtec(" ".join(vtecs)):
            if v["action"] in ("CAN", "EXP"):
                continue
            for ugc in r.get("ugc") or []:
                rows.append({"office": v["office"], "phenom": v["phenom"], "sig": v["sig"],
                             "etn": v["etn"], "ugc": ugc,
                             "start": v["begin"] or msg_start, "end": v["end"] or msg_end,
                             "polled_at": polled})
    if not rows:
        return pd.DataFrame(columns=["office", "phenom", "sig", "etn", "ugc", "start", "end"])
    df = pd.DataFrame(rows)
    key = ["office", "phenom", "sig", "etn", "ugc"]
    df = df.sort_values("polled_at")
    last = df.groupby(key).agg(start=("start", "min"), end=("end", "last"),
                               last_seen=("polled_at", "max")).reset_index()
    # an alert that is missing from the latest poll is no longer active (cancelled or expired)
    gone = last["last_seen"] < df["polled_at"].max()
    cap = last["last_seen"] + pd.Timedelta(seconds=2 * poll_interval_s)
    last["end"] = last["end"].fillna(cap)
    last.loc[gone & (last["end"] > cap), "end"] = cap[gone & (last["end"] > cap)]
    return last.drop(columns="last_seen")
