import json
from datetime import date, timedelta
from pathlib import Path

from src.enrich import enrich_candidates, needs_enrichment


class FakeFetcher:
    def __init__(self, infos, closes, fail=()):
        self.infos, self.series, self.fail = infos, closes, set(fail)
        self.info_calls, self.close_calls, self.ends = [], [], []

    def info(self, t):
        self.info_calls.append(t)
        if t in self.fail:
            raise RuntimeError("boom")
        return self.infos.get(t, {})

    def closes(self, t, end):
        self.close_calls.append(t)
        self.ends.append(end)
        if t in self.fail:
            raise RuntimeError("boom")
        return [(d, v) for d, v in self.series[t] if d <= end.isoformat()]


def _days(n, last="2026-12-01"):
    """n weekday dates ending on `last`, oldest first."""
    out, d = [], date.fromisoformat(last)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out[::-1]


def _series(last, back21, back63, end="2026-12-01"):
    s = [back63] + [0.0] * 41 + [back21] + [0.0] * 20 + [last]  # len 64: [-1]=last, [-22]=back21, [-64]=back63
    return list(zip(_days(len(s), end), [x or 1.0 for x in s]))


def _write(tmp: Path, tickers, run_date="2026-12-01"):
    p = tmp / f"candidates_{run_date}.json"
    p.write_text(json.dumps({"run_date": run_date,
                             "buckets": {"bucket_1": [{"ticker": t, "direction": "LONG"} for t in tickers]}}),
                 encoding="utf-8")
    return p


# tail audit finding 4: a halted stock is compared with its ETF over the same calendar span
def test_halted_stock_compares_over_the_same_days_as_its_etf(tmp_path: Path) -> None:
    days = _days(80)
    etf = [(d, 100.0 + i) for i, d in enumerate(days)]
    stock = [(d, 50.0 + i) for i, d in enumerate(days) if not (40 <= i < 50)]  # ten-session halt
    p = _write(tmp_path, ["HLT"])
    enrich_candidates(p, FakeFetcher({"HLT": {"longName": "H", "sector": "Technology"}}, {"HLT": stock, "XLK": etf}))
    r = _first(p)[0]["rel_perf"]["3m"]
    common = [d for d in days if d in dict(stock)]
    a, b = days.index(common[-64]), days.index(common[-1])
    assert r == {"stock": round((50.0 + b) / (50.0 + a) - 1, 4), "etf": round((100.0 + b) / (100.0 + a) - 1, 4)}


# tail re-read finding 1: without run_date the file name's date is used; with no date at all, no comparison
def test_missing_run_date_never_falls_back_to_today(tmp_path: Path) -> None:
    infos = {"AAA": {"longName": "A", "sector": "Technology"}}
    series = {"AAA": _series(110, 100, 50, end="2026-11-20"), "XLK": _series(102, 100, 100, end="2026-11-20")}
    named = tmp_path / "candidates_2026-11-20.json"
    named.write_text(json.dumps({"buckets": {"bucket_1": [{"ticker": "AAA"}]}}), encoding="utf-8")
    f = FakeFetcher(infos, series)
    enrich_candidates(named, f)
    assert {e.isoformat() for e in f.ends} == {"2026-11-20"}
    undated = tmp_path / "candidates.json"
    undated.write_text(json.dumps({"buckets": {"bucket_1": [{"ticker": "AAA"}]}}), encoding="utf-8")
    g = FakeFetcher(infos, series)
    enrich_candidates(undated, g)
    assert g.close_calls == [] and _first(undated)[0]["rel_perf"]["1m"] == {"stock": None, "etf": None}


# tail audit finding 4: re-enriching an old report uses prices up to its own run_date, not today's
def test_old_report_uses_prices_up_to_its_run_date(tmp_path: Path) -> None:
    p = _write(tmp_path, ["AAA"], run_date="2026-11-20")
    series = {"AAA": _series(110, 100, 50, end="2026-11-20") + [("2026-11-30", 999.0)],
              "XLK": _series(102, 100, 100, end="2026-11-20") + [("2026-11-30", 999.0)]}
    f = FakeFetcher({"AAA": {"longName": "A", "sector": "Technology"}}, series)
    enrich_candidates(p, f)
    assert {e.isoformat() for e in f.ends} == {"2026-11-20"}
    assert _first(p)[0]["rel_perf"]["1m"] == {"stock": 0.1, "etf": 0.02}


def _first(p):
    return json.loads(p.read_text(encoding="utf-8"))["buckets"]["bucket_1"]


def test_fields_added_with_returns_and_etf(tmp_path: Path) -> None:
    p = _write(tmp_path, ["AAA"])
    f = FakeFetcher(
        {"AAA": {"longName": "Alpha Corp", "sector": "Technology", "industry": "Software"}},
        {"AAA": _series(110, 100, 50), "XLK": _series(102, 100, 100)},
    )
    enrich_candidates(p, f)
    c = _first(p)[0]
    assert c["company_name"] == "Alpha Corp" and c["sector"] == "Technology" and c["industry"] == "Software"
    assert c["sector_etf"] == "XLK"
    assert c["rel_perf"]["1m"] == {"stock": 0.1, "etf": 0.02}
    assert c["rel_perf"]["3m"] == {"stock": 1.2, "etf": 0.02}


def test_second_call_makes_no_fetch(tmp_path: Path) -> None:
    p = _write(tmp_path, ["AAA"])
    f = FakeFetcher({"AAA": {"longName": "A", "sector": "Energy"}}, {"AAA": _series(1, 1, 1), "XLE": _series(1, 1, 1)})
    enrich_candidates(p, f)
    assert not needs_enrichment(p)
    f2 = FakeFetcher({}, {})
    enrich_candidates(p, f2)
    assert f2.info_calls == [] and f2.close_calls == []


def test_fetch_error_leaves_nulls_and_does_not_raise(tmp_path: Path) -> None:
    p = _write(tmp_path, ["BAD"])
    enrich_candidates(p, FakeFetcher({}, {}, fail={"BAD"}))
    c = _first(p)[0]
    assert c["company_name"] is None and c["sector"] is None and c["industry"] is None
    assert c["rel_perf"]["1m"]["stock"] is None and c["rel_perf"]["3m"]["etf"] is None


def test_unknown_sector_maps_to_iwm(tmp_path: Path) -> None:
    p = _write(tmp_path, ["ZZZ"])
    f = FakeFetcher({"ZZZ": {"longName": "Z", "sector": "Mystery"}}, {"ZZZ": _series(1, 1, 1), "IWM": _series(2, 1, 1)})
    enrich_candidates(p, f)
    c = _first(p)[0]
    assert c["sector_etf"] == "IWM" and "IWM" in f.close_calls
