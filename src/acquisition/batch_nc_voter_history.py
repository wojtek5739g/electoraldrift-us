"""NCSBE voter history (North Carolina) - who voted, how and where, for every election of the
last 10 years. Used for ELECTION-DAY votes, which the absentee files (early + mail) do not contain.

File:   https://s3.amazonaws.com/dl.ncsbe.gov/data/ncvhis_Statewide.zip  (tab-delimited, refreshed weekly;
        layout: https://s3.amazonaws.com/dl.ncsbe.gov/data/layout_ncvhis.txt)
        NCSBE advises the statewide file + voted_county_desc (county files hold only current registrants).
Privacy: rows identify voters (ncid, registration number), so only counts are written to silver/.
Output: data/bronze/nc_voter_history/ncvhis_Statewide.zip
        data/silver/nc_voter_history_counts.csv   election x county x voting_method x party -> n_voters
        data/silver/nc_election_day_votes.csv     same, election-day methods only (Model 2 election-day rows)
        reports/nc_voter_history_methods.md       voting methods found per election (check before modelling)
The file keeps 10 years of history, so the oldest general election (2016) may be missing.
"""
from __future__ import annotations

import argparse
import zipfile

import pandas as pd

from common import BRONZE, REPORTS, SILVER, download, get_logger, make_session

SOURCE = "nc_voter_history"
URL = "https://s3.amazonaws.com/dl.ncsbe.gov/data/ncvhis_Statewide.zip"
ELECTIONS = {"11/08/2016": 2016, "11/03/2020": 2020, "11/08/2022": 2022, "11/05/2024": 2024}
# Methods counted as voting ON election day (labels checked in reports/nc_voter_history_methods.md, Dec 2026).
# Early in-person ("ABSENTEE ONESTOP" until 2022, "EARLY VOTING IN-PERSON" from 2024), curbside and mail
# ballots are already in the absentee files. PROVISIONAL and TRANSFER (~2% of election-day voters) are
# left out: they cannot be split reliably between early voting and election day.
ELECTION_DAY_METHODS = {"ELECTION DAY IN-PERSON", "ELECTION DAY CURBSIDE"}
PARTIES = ("DEM", "REP", "UNA")
NEEDED = ["election_lbl", "voting_method", "voted_party_cd", "voted_county_desc"]
log = get_logger(SOURCE)


def run(chunksize: int = 1_000_000) -> str | None:
    dest = download(URL, BRONZE / SOURCE / "ncvhis_Statewide.zip", SOURCE, make_session(), timeout=1800)
    if dest is None:
        return None
    with zipfile.ZipFile(dest) as z:
        member = [n for n in z.namelist() if n.lower().endswith(".txt")][0]
        with z.open(member) as f:
            head = pd.read_csv(f, sep="\t", nrows=0, encoding="latin-1")
    names = {c.strip().strip('"').lower(): c for c in head.columns}
    missing = [c for c in NEEDED if c not in names]
    if missing:
        raise ValueError(f"Missing voter-history columns: {missing}; found {list(names)}")

    parts, n_rows = [], 0
    with zipfile.ZipFile(dest) as z:
        with z.open(member) as f:
            for chunk in pd.read_csv(f, sep="\t", usecols=[names[c] for c in NEEDED], dtype=str,
                                     encoding="latin-1", chunksize=chunksize):
                n_rows += len(chunk)
                chunk.columns = [c.strip().strip('"').lower() for c in chunk.columns]
                chunk = chunk[chunk.election_lbl.str.strip().isin(ELECTIONS)]
                if len(chunk):
                    parts.append(chunk.assign(
                        election=chunk.election_lbl.str.strip().map(ELECTIONS),
                        county_desc=chunk.voted_county_desc.str.strip().str.upper(),
                        voting_method=chunk.voting_method.fillna("").str.strip().str.upper(),
                        party=chunk.voted_party_cd.fillna("").str.strip().str.upper(),
                    ).groupby(["election", "county_desc", "voting_method", "party"]).size())
                if n_rows % (10 * chunksize) == 0:
                    log.info("Read %d rows", n_rows)
    if not parts:
        log.error("None of the general elections %s found in %d rows", list(ELECTIONS), n_rows)
        return None
    counts = pd.concat(parts).groupby(level=[0, 1, 2, 3]).sum().reset_index(name="n_voters")
    counts["party"] = counts.party.where(counts.party.isin(PARTIES), "OTHER")
    counts = counts.groupby(["election", "county_desc", "voting_method", "party"], as_index=False).n_voters.sum()
    out = SILVER / "nc_voter_history_counts.csv"
    counts.to_csv(out, index=False)

    # which methods exist per election -> decide what "election day" means before modelling
    methods = counts.pivot_table(index="voting_method", columns="election", values="n_voters",
                                 aggfunc="sum", fill_value=0)
    lines = ["# NC voter history: voters per voting method and election", "",
             f"Rows read: {n_rows:,}. Elections found: {sorted(int(e) for e in counts.election.unique())}. "
             f"Counted as election day: {sorted(ELECTION_DAY_METHODS)}.", "",
             "| voting_method | " + " | ".join(str(c) for c in methods.columns) + " |",
             "|---|" + "---|" * len(methods.columns)]
    lines += [f"| {m} | " + " | ".join(f"{v:,}" for v in row) + " |" for m, row in methods.iterrows()]
    (REPORTS / "nc_voter_history_methods.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("Voting methods per election:\n%s", methods.to_string())

    eday = counts[counts.voting_method.isin(ELECTION_DAY_METHODS)]
    if eday.empty:
        log.error("No election-day methods found; adjust ELECTION_DAY_METHODS using %s", sorted(methods.index))
        return str(out)
    eday = eday.groupby(["election", "county_desc", "party"], as_index=False).n_voters.sum()
    eout = SILVER / "nc_election_day_votes.csv"
    eday.to_csv(eout, index=False)
    log.info("Election-day voters per election: %s -> %s",
             eday.groupby("election").n_voters.sum().to_dict(), eout)
    return str(eout)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--chunksize", type=int, default=1_000_000)
    run(p.parse_args().chunksize)
