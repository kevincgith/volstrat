"""US Treasury daily par yield curve (home.treasury.gov), 1990 onwards.

Primary source for the 3-month bill (cash yield) and the 10y-2y slope.
Past years are immutable and fetched once; the current and previous year are
refreshed each run.

Treasury redesigned the Daily Treasury Rates page on 2026-12-01 and the old
`daily-treasury-rates.csv/{year}/all?...` export now returns 404. The page reads one
static CSV per year instead (same columns and date format). Verified 2026-12-02: the
2025 and 2026 files exist; 1990 returns 404 at this path, so a rebuild from an empty
cache cannot get the early years here. The committed cache carries them.

A year's file does not exist until Treasury publishes that year's first rates (the
evening of the first business day): from 2027-01-01 18:00 New York time the 2027 file
returned 404 and the source failed on every run. A missing current-year file is
therefore accepted for the first NEW_YEAR_GRACE_DAYS days of the year; after that it is
a failure again, so a moved URL cannot go unnoticed.
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

import pandas as pd

from ..http import get
from ..storage import RECONCILE_BDAYS, read_cache, reconcile, safe_write
from .base import SourceStatus, cut, drop_bad, eod_cutoff

log = logging.getLogger(__name__)

URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rate-archives/par-yield-curve-rates-{y}.csv"
)
FIRST_YEAR = 1990
NEW_YEAR_GRACE_DAYS = 10
CACHE = "treasury_curve.csv"
KEEP = {"1 Mo": "y1m", "3 Mo": "y3m", "6 Mo": "y6m", "1 Yr": "y1y", "2 Yr": "y2y",
        "5 Yr": "y5y", "10 Yr": "y10y", "30 Yr": "y30y"}  # fmt: skip


def parse(text: str) -> pd.DataFrame:
    df = pd.read_csv(io.StringIO(text))
    df.columns = [c.strip().strip('"') for c in df.columns]
    if "Date" not in df:
        raise ValueError(f"unexpected Treasury columns {list(df.columns)[:5]}")
    out = pd.DataFrame(index=pd.to_datetime(df["Date"], format="%m/%d/%Y"))
    for src, dst in KEEP.items():
        out[dst] = pd.to_numeric(df[src], errors="coerce").values if src in df else float("nan")
    return out.sort_index()


def update(raw_dir: Path, cutoff: pd.Timestamp | None = None) -> SourceStatus:
    st = SourceStatus("treasury_curve", required=True)
    cutoff = cutoff if cutoff is not None else eod_cutoff()
    path = raw_dir / CACHE
    cached = read_cache(path)
    year = cutoff.year
    years = range(FIRST_YEAR, year + 1) if cached is None else range(year - 1, year + 1)
    frames = []
    for y in years:
        grace = y == year and cutoff.day_of_year <= NEW_YEAR_GRACE_DAYS
        r = get(URL.format(y=y), timeout=90, missing_ok=(404,) if grace else ())
        if r is None:
            st.warnings.append(f"no {y} file yet: Treasury creates it with the year's first rates")
            continue
        frames.append(parse(r.text))
    new = cut(pd.concat(frames), cutoff)
    if cached is not None:
        st.revisions = reconcile(cached, new, ["y3m", "y2y", "y10y"])
        st.reconciled_days = RECONCILE_BDAYS
        new = new.combine_first(cached)
    new = new[~new.index.duplicated(keep="first")].sort_index()
    for c in KEEP.values():
        new[c], n = drop_bad(new[c], -1.5, 25, c)
        if n:
            st.warnings.append(f"{c}: {n} implausible values removed")
    safe_write(new, path, columns=["y3m", "y2y", "y10y"], rtol=1e-3)
    st.ok, st.rows, st.last_date = True, len(new), new.index[-1].date().isoformat()
    return st


def load(raw_dir: Path) -> pd.DataFrame | None:
    return read_cache(raw_dir / CACHE)
