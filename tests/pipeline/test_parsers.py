import pandas as pd

from volstrat_pipeline.sources import cboe_indices, cboe_putcall, fred, treasury


def test_cboe_index_parse_drops_zero_placeholders():
    text = "DATE,OPEN,HIGH,LOW,CLOSE\n01/02/1990,17.24,17.24,17.24,17.24\n01/03/1990,0,0,0,0\n"
    s = cboe_indices.parse(text, "CLOSE")
    assert len(s) == 1 and s.iloc[0] == 17.24


def test_putcall_static_parse_and_stitch_priority():
    text = (
        "Cboe disclaimer line\n, PRODUCT: EQUITY,,EXCHANGE: Cboe,\n"
        "DATE,CALL,PUT,TOTAL,P/C Ratio\n11/1/2006,976510,623929,1600439,0.64\n"
        "11/2/2006, 1, 2, 3, 0.70\n"
    )
    df = cboe_putcall.parse_static(text)
    assert df["P/C RATIO"].tolist() == [0.64, 0.70]
    alt = cboe_putcall.parse_static(
        "x\nIndex P/C Ratios,,,,\nTrade_date,Call,Put,Total,P/C Ratio\n10/17/2003,1,2,3,2\n"
    )
    assert alt["P/C RATIO"].tolist() == [2.0]
    older = pd.DataFrame({"equity": [0.5, 0.6]}, index=pd.to_datetime(["2006-11-01", "2006-10-31"]))
    newer = pd.DataFrame({"equity": [0.64]}, index=pd.to_datetime(["2006-11-01"]))
    out = cboe_putcall.stitch([("pc", newer), ("pcarchive", older)])
    assert out.loc["2006-11-01", "equity"] == 0.64 and out.loc["2006-11-01", "src"] == "pc"
    assert out.loc["2006-10-31", "src"] == "pcarchive"


def test_treasury_parse_handles_missing_tenors():
    text = 'Date,"3 Mo","2 Yr","10 Yr"\n12/31/1990,6.63,7.15,8.08\n'
    df = treasury.parse(text)
    assert df.loc["1990-12-31", "y10y"] == 8.08 and pd.isna(df.loc["1990-12-31", "y1m"])


def test_fred_parse_drops_missing_markers():
    s = fred.parse_graph_csv("observation_date,X\n2024-01-01,.\n2024-01-02,3.5\n")
    assert len(s) == 1 and s.iloc[0] == 3.5


def test_eod_cutoff_excludes_live_and_provisional_days():
    from volstrat_pipeline.sources.base import cut, eod_cutoff

    ny = "America/New_York"
    # Wednesday 21 Oct 2026, market open: the 21st is live -> cutoff is the 20th
    assert eod_cutoff(pd.Timestamp("2026-10-21 11:00", tz=ny)) == pd.Timestamp("2026-10-20")
    # 16:30: closed but still provisional
    assert eod_cutoff(pd.Timestamp("2026-10-21 16:30", tz=ny)) == pd.Timestamp("2026-10-20")
    # 18:05: end-of-day confirmed
    assert eod_cutoff(pd.Timestamp("2026-10-21 18:05", tz=ny)) == pd.Timestamp("2026-10-21")
    # Monday morning -> previous Friday; Saturday -> Friday
    assert eod_cutoff(pd.Timestamp("2026-10-26 09:00", tz=ny)) == pd.Timestamp("2026-10-23")
    assert eod_cutoff(pd.Timestamp("2026-10-24 12:00", tz=ny)) == pd.Timestamp("2026-10-23")
    # UTC input is converted (23:30 UTC = 19:30 EDT)
    assert eod_cutoff(pd.Timestamp("2026-10-21 23:30", tz="UTC")) == pd.Timestamp("2026-10-21")
    s = pd.Series([1.0, 2.0], index=pd.to_datetime(["2026-10-20", "2026-10-21"]))
    assert len(cut(s, pd.Timestamp("2026-10-20"))) == 1


def test_cboe_blank_never_overwrites_stored_value(tmp_path, monkeypatch):
    from volstrat_pipeline.sources import cboe_indices
    from volstrat_pipeline.storage import read_cache, safe_write

    idx = pd.bdate_range("2026-10-19", periods=4)
    stored = pd.DataFrame({k: [20.0, 21.0, 22.0, 19.03] for k in cboe_indices.SYMBOLS}, index=idx)
    safe_write(stored, tmp_path / cboe_indices.CACHE)
    blank_today = stored.copy()
    blank_today.loc[idx[-1], "VIX"] = float("nan")  # CDN served a stale version
    monkeypatch.setattr(
        cboe_indices, "parse", lambda text, col: blank_today["VIX" if col == "CLOSE" else col]
    )
    monkeypatch.setattr(cboe_indices, "get", lambda url: type("R", (), {"text": ""})())
    monkeypatch.setattr(cboe_indices, "SYMBOLS", {"VIX": ("CLOSE", (5, 150))})
    st = cboe_indices.update(tmp_path, cutoff=idx[-1])
    assert read_cache(tmp_path / cboe_indices.CACHE).loc[idx[-1], "VIX"] == 19.03
    assert any("blank" in w for w in st.warnings)


def test_treasury_reads_the_yearly_archive_file():
    # the layout Treasury serves since its 2026-12-01 redesign
    assert treasury.URL.format(y=2026).endswith(
        "/daily-treasury-rate-archives/par-yield-curve-rates-2026.csv"
    )
    text = (
        'Date,"1 Mo","1.5 Month","2 Mo","3 Mo","4 Mo","6 Mo","1 Yr","2 Yr","3 Yr","5 Yr",'
        '"7 Yr","10 Yr","20 Yr","30 Yr"\n'
        "12/01/2026,4.30,4.32,4.30,4.32,4.41,4.52,4.69,4.84,4.85,4.89,4.96,5.06,5.46,5.41\n"
        "01/02/2025,4.45,,4.36,4.36,4.31,4.25,4.17,4.25,4.29,4.38,4.47,4.57,4.86,4.79\n"
    )
    df = treasury.parse(text)
    assert list(df.index) == [pd.Timestamp("2025-01-02"), pd.Timestamp("2026-12-01")]
    row = df.loc["2026-12-01"]
    assert (row["y3m"], row["y2y"], row["y10y"], row["y30y"]) == (4.32, 4.84, 5.06, 5.41)


def _fred_setup(tmp_path, monkeypatch, fresh):
    """Store a small fred.csv, then run fred.update with `fresh(sid, stored)` as the download."""
    import numpy as np

    from volstrat_pipeline.storage import read_cache, safe_write

    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.setattr(fred.time, "sleep", lambda s: None)
    days = pd.bdate_range("2024-01-01", periods=300)
    rng = np.random.default_rng(0)
    stored = pd.DataFrame(
        {sid: np.round(rng.normal(3.0, 1.0, len(days)), 3) for sid in fred.SERIES}, index=days
    )
    safe_write(stored, tmp_path / fred.CACHE)
    nxt = days[-1] + pd.tseries.offsets.BDay(1)

    def fake_fetch(sid):
        s = fresh(sid, stored[sid]).iloc[10:].copy()  # the download's window has moved on
        s.loc[nxt] = 9.0  # one new observation
        return s

    monkeypatch.setattr(fred, "fetch", fake_fetch)
    statuses = fred.update(tmp_path, cutoff=nxt)
    return stored, read_cache(tmp_path / fred.CACHE), {s.name: s for s in statuses}, nxt


def test_fred_reestimated_history_is_stored(tmp_path, monkeypatch):
    # every weekly NFCI/STLFSI4 release moves the whole history a little: the new vintage
    # is the data, and it must not stop the other series from updating
    def fresh(sid, s):
        return s + 0.05 if sid in fred.REESTIMATED else s

    stored, out, st, nxt = _fred_setup(tmp_path, monkeypatch, fresh)
    assert all(not s.warnings for s in st.values())
    assert out.index[-1] == nxt and (out.loc[nxt] == 9.0).all()
    # a re-estimated index is stored as downloaded; a market series keeps what rolled out
    assert out["NFCI"].dropna().index[0] == stored.index[10]
    assert ((out["NFCI"].dropna().iloc[:-1] - stored["NFCI"].iloc[10:]).round(6) == 0.05).all()
    assert (out.loc[stored.index, "DFF"] == stored["DFF"]).all()


def test_fred_bad_download_keeps_that_series_only(tmp_path, monkeypatch):
    # a restated market series, or an index moved by more than any revision, is a bad
    # download: that series stays as stored, the rest are written
    def fresh(sid, s):
        return s * 1.5 if sid == "BAA10Y" else s + 1.0 if sid == "NFCI" else s

    stored, out, st, nxt = _fred_setup(tmp_path, monkeypatch, fresh)
    for sid in ("BAA10Y", "NFCI"):
        assert "cache not updated" in st[f"fred:{sid}"].warnings[0]
        assert pd.isna(out.loc[nxt, sid])
        assert (out.loc[stored.index, sid] == stored[sid]).all()
    for sid in ("BAMLH0A0HYM2", "BAMLC0A0CM", "STLFSI4", "DFF"):
        assert not st[f"fred:{sid}"].warnings and out.loc[nxt, sid] == 9.0


def test_treasury_new_year_file_may_be_missing_for_a_few_days(tmp_path, monkeypatch):
    # the 2027 file does not exist until the first 2027 rates are published
    import pytest

    from volstrat_pipeline.http import FetchError
    from volstrat_pipeline.storage import read_cache

    y2026 = 'Date,"3 Mo","2 Yr","10 Yr"\n12/30/2026,4.46,4.83,5.06\n12/31/2026,4.46,4.98,5.21\n'

    def fake_get(url, *, timeout=45, missing_ok=()):
        if url.endswith("-2026.csv"):
            return type("R", (), {"text": y2026})()
        if 404 in missing_ok:
            return None
        raise FetchError(f"{url}: HTTP 404")

    monkeypatch.setattr(treasury, "get", fake_get)
    monkeypatch.setattr(treasury, "FIRST_YEAR", 2026)
    st = treasury.update(tmp_path, cutoff=pd.Timestamp("2027-01-01"))
    assert st.ok and st.last_date == "2026-12-31" and "no 2027 file yet" in st.warnings[0]
    assert read_cache(tmp_path / treasury.CACHE).loc["2026-12-31", "y10y"] == 5.21
    # past the first days of January a missing file is a failure again
    with pytest.raises(FetchError):
        treasury.update(tmp_path, cutoff=pd.Timestamp("2027-01-20"))
