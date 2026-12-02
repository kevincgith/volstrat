"""FRED series (credit spreads, financial-conditions indices).

Fetched keyless from fredgraph.csv, one request at a time; FRED blocks bursts
of parallel requests. If FRED_API_KEY is set the official API is used instead.
All FRED inputs are optional: a failure keeps the cached data and is reported
in meta.json, and the site falls back to proxies.

Verified 2026-10-22: the keyless endpoint times out both from a home network
and from GitHub Actions runners, so without FRED_API_KEY the first failure
trips a circuit breaker and the remaining series are skipped (cached data, if
any, is kept).

History guard, one series at a time. The market series (spreads, fed funds) are not
restated, so more than 5% of stored values changing means a bad download and the
stored series is kept. NFCI and STLFSI4 are model estimates: every weekly release
re-estimates the whole history, so nearly all past values change a little and the new
vintage is the data. Measured 2026-12-02 against the 2026-10-16 vintage: 91% (NFCI) and
99% (STLFSI4) of values differed, by at most 0.064 and 0.042 index points on
unit-variance indices. For these the guard only rejects a download whose history moved
by more than REESTIMATED index points (a different series or unit, not a revision).
A re-estimated series is stored exactly as downloaded; a market series also keeps stored
observations the download no longer carries.
Until 2026-12-02 one all-columns check with a relative tolerance was used; NFCI tripped
it on every run and froze the whole file, all six series, from 2026-10-27.
"""

from __future__ import annotations

import io
import logging
import os
import time
from pathlib import Path

import pandas as pd

from ..http import FetchError, get
from ..storage import DataGuardError, check_history_stable, read_cache, safe_write
from .base import SourceStatus, cut, eod_cutoff

log = logging.getLogger(__name__)

GRAPH_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
API_URL = (
    "https://api.stlouisfed.org/fred/series/observations?series_id={sid}"
    "&api_key={key}&file_type=json"
)
SERIES = {
    "BAMLH0A0HYM2": "ICE BofA US High Yield OAS (%)",
    "BAMLC0A0CM": "ICE BofA US Corporate (IG) OAS (%)",
    "BAA10Y": "Moody's Baa yield minus 10y Treasury (%)",
    "NFCI": "Chicago Fed National Financial Conditions Index (weekly)",
    "STLFSI4": "St. Louis Fed Financial Stress Index (weekly)",
    "DFF": "Effective federal funds rate, daily (%): overnight cash accrual",
}
CACHE = "fred.csv"
# re-estimated indices -> largest plausible revision of a past value, in index points
REESTIMATED = {"NFCI": 0.25, "STLFSI4": 0.25}
MAX_CHANGED_FRAC = 0.05


def check_series(cached: pd.DataFrame | None, sid: str, s: pd.Series) -> None:
    """Raise DataGuardError if `s` restates the stored `sid` beyond what is expected."""
    if cached is None or sid not in cached:
        return
    tol = dict(rtol=0, atol=REESTIMATED[sid]) if sid in REESTIMATED else dict(rtol=1e-3)
    check_history_stable(
        cached[[sid]].dropna(), s.to_frame(sid), [sid], max_changed_frac=MAX_CHANGED_FRAC, **tol
    )


def parse_graph_csv(text: str) -> pd.Series:
    df = pd.read_csv(io.StringIO(text))
    df.columns = ["date", "value"]
    s = pd.Series(
        pd.to_numeric(df["value"], errors="coerce").values, index=pd.to_datetime(df["date"])
    )
    return s.dropna().sort_index()


def fetch(sid: str) -> pd.Series:
    key = os.environ.get("FRED_API_KEY")
    if key:
        # error messages carry the URL and end up in the public meta.json
        try:
            obs = get(API_URL.format(sid=sid, key=key), timeout=60).json()["observations"]
        except FetchError as e:
            raise FetchError(str(e).replace(key, "REDACTED")) from None
        s = pd.Series(
            pd.to_numeric([o["value"] for o in obs], errors="coerce"),
            index=pd.to_datetime([o["date"] for o in obs]),
        )
        return s.dropna().sort_index()
    return parse_graph_csv(get(GRAPH_URL.format(sid=sid), timeout=20, retries=1).text)


def update(raw_dir: Path, cutoff: pd.Timestamp | None = None) -> list[SourceStatus]:
    cutoff = cutoff if cutoff is not None else eod_cutoff()
    path = raw_dir / CACHE
    cached = read_cache(path)
    cols, statuses = {}, []
    tripped = False
    for sid in SERIES:
        st = SourceStatus(f"fred:{sid}", required=False)
        try:
            if tripped:
                raise FetchError("skipped: FRED unreachable earlier in this run")
            s = cut(fetch(sid), cutoff)
            if s.empty:
                raise FetchError("empty series")
            st.ok, st.rows, st.last_date = True, len(s), s.index[-1].date().isoformat()
            try:
                check_series(cached, sid, s)
                if sid not in REESTIMATED and cached is not None and sid in cached:
                    # FRED serves only the last 3 years of the ICE BofA spreads: keep the
                    # stored observations that have rolled out of the download
                    s = s.combine_first(cached[sid].dropna())
                    st.rows = len(s)
                cols[sid] = s
            except DataGuardError as e:
                # keep this series as stored; the others are still written
                log.error("FRED %s rejected, stored series kept: %s", sid, e)
                st.warnings.append(f"cache not updated: {e}")
                cols[sid] = cached[sid].dropna()
        except (FetchError, ValueError, KeyError) as e:
            tripped = tripped or "Timeout" in str(e) or "Connection" in str(e)
            st.message = str(e)[:200]
            log.warning("FRED %s failed: %s", sid, st.message)
            if cached is not None and sid in cached and cached[sid].notna().any():
                cols[sid] = cached[sid].dropna()
                st.rows = int(cached[sid].notna().sum())
                st.last_date = cached[sid].dropna().index[-1].date().isoformat()
                st.warnings.append("using cached data")
        statuses.append(st)
        if not tripped:
            time.sleep(1.5)
    if cols:
        df = pd.DataFrame(cols).sort_index()
        try:
            safe_write(df, path)  # history was checked per series above
        except DataGuardError as e:
            for st in statuses:
                st.warnings.append(f"cache not updated: {e}")
    return statuses


def load(raw_dir: Path) -> pd.DataFrame | None:
    return read_cache(raw_dir / CACHE)
