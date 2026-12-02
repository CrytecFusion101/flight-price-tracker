"""Offline tests: no network. Fake fast-flights results drive the full pipeline."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fast_flights.model import Airport, CarbonEmission, Flights, SimpleDatetime, SingleFlight

from flight_tracker import analyze, baggage, store
from flight_tracker import config as config_mod
from flight_tracker import main as main_mod
from flight_tracker.fetch import RETRY_PAUSES, build_specs, fetch_all, to_option

CFG = config_mod.load()
NOW = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)


def seg(frm, to, dep, arr):
    def sdt(s):
        d, t = s.split(" ")
        y, m, dd = map(int, d.split("-"))
        hh, mm = map(int, t.split(":"))
        return SimpleDatetime((y, m, dd), (hh, mm))

    return SingleFlight(Airport(frm, frm), Airport(to, to), sdt(dep), sdt(arr), 300, "A321")


def flight(price, airline, *segs):
    return Flights("x", price, [airline], list(segs), CarbonEmission(0, 0))


AI_OUT = flight(51046, "Air India", seg("DEL", "DPS", "2027-03-28 20:45", "2027-03-29 07:20"))
AI_RET = flight(54117, "Air India", seg("DPS", "DEL", "2027-04-03 15:10", "2027-04-03 20:45"))
AI_RT = flight(96096, "Air India", seg("DEL", "DPS", "2027-03-28 20:45", "2027-03-29 07:20"))


def fake_fetch(prices=None, fail_ids=()):
    """Return a fetch_fn that serves canned results keyed by query kind."""
    prices = prices or {}

    def fn(q):
        url = q.url()
        # Identify the query by which spec produced it.
        for spec in build_specs(CFG):
            from flight_tracker.fetch import to_query

            if to_query(spec, CFG).url() == url:
                if spec.id in fail_ids:
                    raise ConnectionError("blocked")
                base = {"out": AI_OUT, "ret": AI_RET, "rt": AI_RT}[spec.kind]
                if spec.kind in ("out", "rt") and spec.legs[0][0] != "2027-03-28":
                    # 29 Mar departures: valid flights that land on the 30th, so they don't "fit".
                    seg29 = seg("DEL", "DPS", "2027-03-29 20:45", "2027-03-30 07:20")
                    return [flight(prices.get(spec.kind, 97608 if spec.kind == "rt" else 55046), "Air India", seg29)]
                f = Flights(base.type, prices.get(spec.kind, base.price), base.airlines, base.flights, base.carbon)
                return [f]
        raise AssertionError("unknown query")

    return fn


@pytest.fixture
def tmp_store(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DATA", tmp_path / "data")
    monkeypatch.setattr(store, "DOCS", tmp_path / "docs")
    sent = []
    monkeypatch.setattr(main_mod.notify, "send", lambda *a, **k: sent.append((a, k)) or True)
    return tmp_path, sent


# ---------- config ----------
def test_config_valid():
    assert CFG.adults == 2 and CFG.origin == "DEL" and CFG.destination == "DPS"
    assert len(build_specs(CFG)) == 8


def test_config_rejects_typo(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(Path(config_mod.CONFIG_PATH).read_text().replace("adults", "adutls"))
    with pytest.raises(ValueError):
        config_mod.load(p)


# ---------- parsing / validation ----------
def test_to_option_fits_and_ideal():
    spec = next(s for s in build_specs(CFG) if s.id == "out-0328-0s")
    o = to_option(AI_OUT, spec, CFG, "u")
    assert o.fits and o.ideal and o.nonstop and o.bag == "yes"
    assert o.duration_min == 485  # 20:45 IST -> 07:20 WITA = 10h35 local - 2h30 tz


def test_return_morning_not_fit():
    spec = next(s for s in build_specs(CFG) if s.kind == "ret")
    f = flight(52214, "Air India", seg("DPS", "DEL", "2027-04-03 08:40", "2027-04-03 14:15"))
    assert not to_option(f, spec, CFG, "u").fits


@pytest.mark.parametrize("bad", [
    flight(500, "Air India", seg("DEL", "DPS", "2027-03-28 20:45", "2027-03-29 07:20")),       # price too low
    flight(51046, "Air India", seg("BOM", "DPS", "2027-03-28 20:45", "2027-03-29 07:20")),     # wrong origin
    flight(51046, "Air India", seg("DEL", "DPS", "2027-03-27 20:45", "2027-03-28 07:20")),     # wrong date
    flight(51046, "Air India", seg("DEL", "DPS", "2027-03-28 20:45", "2027-03-28 20:50")),     # impossible duration
])
def test_to_option_rejects_garbage(bad):
    spec = next(s for s in build_specs(CFG) if s.id == "out-0328-0s")
    with pytest.raises(ValueError):
        to_option(bad, spec, CFG, "u")


def test_fetch_all_retries_then_records_error():
    calls = []

    def boom(q):
        calls.append(1)
        raise ConnectionError("nope")

    opts, errors = fetch_all(build_specs(CFG)[:1], CFG, fetch_fn=boom, sleep=lambda s: None)
    assert opts == [] and len(errors) == 1 and len(calls) == 3 + len(RETRY_PAUSES)  # 3 tries, then 1 per extra pass


# ---------- baggage ----------
@pytest.mark.parametrize("airlines,expected", [
    (["Air India"], "yes"), (["Air India Express"], "likely"), (["IndiGo"], "likely"),
    (["Singapore Airlines", "Scoot"], "no"), (["Vietjet"], "no"), (["THAI"], "yes"), (["Zzz Air"], "unknown"),
])
def test_baggage(airlines, expected):
    assert baggage.classify(airlines) == expected


# ---------- change detection ----------
def test_detect_drop_rise_newlow_target():
    state = {"last": {"best_trip": 100000}, "lows": {"best_trip": 98000}}
    ev = analyze.detect_changes({"best_trip": {"price": 95000}}, state, CFG)
    kinds = {e.kind for e in ev}
    assert "new_low" in kinds
    ev = analyze.detect_changes({"best_trip": {"price": 89000}}, state, CFG)
    assert "target" in {e.kind for e in ev}
    ev = analyze.detect_changes({"best_trip": {"price": 100500}}, state, CFG)
    assert ev == []  # below thresholds
    ev = analyze.detect_changes({"best_trip": {"price": 104000}}, state, CFG)
    assert [e.kind for e in ev] == ["rise"]


# ---------- end to end ----------
def test_pipeline_first_run_then_drop(tmp_store):
    tmp, sent = tmp_store
    state: dict = {}
    assert main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch(), sleep=lambda s: None) == 0
    assert state["last"]["best_trip"] == 96096
    assert "started" in sent[-1][0][0]

    sent.clear()
    assert main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch({"rt": 90000}), sleep=lambda s: None) == 0
    assert sent and "LOW" in sent[0][0][0]
    data = json.loads((tmp / "docs" / "data.json").read_text())
    assert data["current"]["best_trip"]["price"] == 90000
    assert len(data["history"]["best_trip"]) == 2
    assert (tmp / "data" / "series.csv").exists()


def test_partial_failure_does_not_fake_alert(tmp_store):
    _, sent = tmp_store
    state: dict = {}
    main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch(), sleep=lambda s: None)
    sent.clear()
    # RT query fails -> best_trip would "jump" to the pricier combo; must not alert or overwrite.
    fails = {s.id for s in build_specs(CFG) if s.kind == "rt"}
    assert main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch(fail_ids=fails), sleep=lambda s: None) == 0
    assert sent == [] and state["last"]["best_trip"] == 96096


def test_total_failure_alerts_after_threshold(tmp_store):
    _, sent = tmp_store
    state: dict = {}
    every = {s.id for s in build_specs(CFG)}
    codes = [main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch(fail_ids=every), sleep=lambda s: None)
             for _ in range(CFG.failure_alert_after)]
    assert codes[-1] == 1 and codes[0] == 0
    assert len(sent) == 1 and "FAILING" in sent[0][0][0]
    main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch(), sleep=lambda s: None)
    assert any("recovered" in s[0][0] for s in sent)


def test_stops_after_trip():
    assert main_mod.run(CFG, {}, datetime(2027, 4, 4, tzinfo=UTC), fetch_fn=lambda q: 1 / 0) == 0


def test_corrupt_state_recovers(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    (d / "state.json").write_text("{not json")
    assert store.load_state(d) == {}
    assert (d / "state.corrupt.json").exists()


def test_empty_page_is_retried_then_succeeds():
    from flight_tracker.fetch import EmptyResult

    calls = []

    def flaky(q):
        calls.append(1)
        if len(calls) == 1:
            raise EmptyResult("consent wall")
        return [AI_OUT]

    spec = [s for s in build_specs(CFG) if s.id == "out-0328-0s"]
    opts, errors = fetch_all(spec, CFG, fetch_fn=flaky, sleep=lambda s: None)
    assert len(opts) == 1 and not errors and len(calls) == 2


def test_persistently_empty_is_an_error():
    from flight_tracker.fetch import EmptyResult

    def empty(q):
        raise EmptyResult("none")

    opts, errors = fetch_all(build_specs(CFG)[:1], CFG, fetch_fn=empty, sleep=lambda s: None)
    assert opts == [] and "EmptyResult" in next(iter(errors.values()))


def _s(p):
    return {"price": p, "desc": str(p), "url": "u"}


def test_stabilize_flicker_rise_is_held_then_reverted():
    state = {"last": {"best_trip": 96000}, "last_detail": {"best_trip": _s(96000)}}
    eff = analyze.stabilize({"best_trip": _s(103000)}, {"best_trip"}, state)
    assert eff["best_trip"]["price"] == 96000 and state["pending_rise"] == {"best_trip": 103000}
    assert analyze.detect_changes(eff, state, CFG) == []
    analyze.update_state_prices(eff, state)
    eff = analyze.stabilize({"best_trip": _s(96000)}, {"best_trip"}, state)  # data back: flicker gone
    assert eff["best_trip"]["price"] == 96000 and state["pending_rise"] == {}
    assert analyze.detect_changes(eff, state, CFG) == []


def test_stabilize_rise_confirmed_on_second_run():
    state = {"last": {"best_trip": 96000}, "last_detail": {"best_trip": _s(96000)}}
    analyze.update_state_prices(analyze.stabilize({"best_trip": _s(100000)}, {"best_trip"}, state), state)
    eff = analyze.stabilize({"best_trip": _s(100000)}, {"best_trip"}, state)
    assert eff["best_trip"]["price"] == 100000
    assert [e.kind for e in analyze.detect_changes(eff, state, CFG)] == ["rise"]


def test_stabilize_drop_is_immediate_and_failed_series_is_omitted():
    state = {"last": {"best_trip": 96000, "out_any_fit": 50000},
             "last_detail": {"best_trip": _s(96000), "out_any_fit": _s(50000)}}
    eff = analyze.stabilize({"best_trip": _s(90000), "out_any_fit": _s(70000)}, {"best_trip"}, state)
    assert eff["best_trip"]["price"] == 90000 and "out_any_fit" not in eff  # gap, not a stale value


def test_pending_rise_is_labelled():
    state = {"last": {"best_trip": 96000}, "last_detail": {"best_trip": _s(96000)}}
    eff = analyze.stabilize({"best_trip": _s(103000)}, {"best_trip"}, state)
    assert eff["best_trip"] == {**_s(96000), "pending_rise": 103000}


def test_failed_searches_recorded_as_gaps_with_source(tmp_store):
    tmp, _ = tmp_store
    state: dict = {}
    main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch(), sleep=lambda s: None, source="cron-job")
    fails = {s.id for s in build_specs(CFG) if s.kind == "rt"}
    main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch(fail_ids=fails), sleep=lambda s: None, source="retry")
    every = {s.id for s in build_specs(CFG)}
    main_mod.run(CFG, state, NOW, fetch_fn=fake_fetch(fail_ids=every), sleep=lambda s: None, source="github-schedule")
    data = json.loads((tmp / "docs" / "data.json").read_text())
    rt = data["history"]["rt_nonstop_fit"]
    assert [p[1] for p in rt] == [96096, None, None]
    assert rt[0][2] == "cron-job" and rt[1][2] == "retry" and "search failed" in rt[1][3]
    assert [r[1:3] for r in data["runs"]] == [["cron-job", "ok"], ["retry", "partial"], ["github-schedule", "failed"]]
    assert data["source"] == "github-schedule" and data["status"] == "failed"


def test_old_series_csv_header_is_migrated(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    (d / "series.csv").write_text("ts,key,price,desc\n2026-11-16T12:00:00Z,best_trip,96096,x\n")
    store.append_run("2026-11-17T00:00:00Z", [], {"best_trip": _s(95000)}, "cron-job", "ok", {}, data=d)
    hist = store.read_series(d)["best_trip"]
    assert hist[0][:3] == ["2026-11-16T12:00:00Z", 96096, ""]
    assert hist[1][:3] == ["2026-11-17T00:00:00Z", 95000, "cron-job"]


def test_blocked_page_is_an_error():
    from flight_tracker.fetch import BlockedPage

    def blocked(q):
        raise BlockedPage("captcha")

    _, errors = fetch_all(build_specs(CFG)[:1], CFG, fetch_fn=blocked, sleep=lambda s: None)
    assert "BlockedPage" in next(iter(errors.values()))


def test_whole_run_retry_recovers(tmp_store):
    state: dict = {}
    good = fake_fetch()
    n = {"c": 0}
    total = len(build_specs(CFG))

    def first_pass_empty(q):
        n["c"] += 1
        return [] if n["c"] <= total else good(q)

    assert main_mod.run(CFG, state, NOW, fetch_fn=first_pass_empty, sleep=lambda s: None) == 0
    assert state["fail_count"] == 0 and state["last"]["best_trip"] == 96096


def test_main_passes_track_source(monkeypatch):
    seen = {}
    monkeypatch.setenv("TRACK_SOURCE", "cron-job")
    monkeypatch.setattr(main_mod.store, "load_state", dict)
    monkeypatch.setattr(main_mod, "run", lambda cfg, state, now, **kw: seen.update(kw) or 0)
    assert main_mod.main([]) == 0 and seen["source"] == "cron-job"


def test_google_error_payload_is_retried_not_treated_as_no_flights():
    from fast_flights import FlightsNotFound

    calls = []

    def errpayload(q):
        calls.append(1)
        if len(calls) < 3:
            raise FlightsNotFound("no flights found; received error")
        return [AI_OUT]

    spec = [s for s in build_specs(CFG) if s.id == "out-0328-0s"]
    opts, errors = fetch_all(spec, CFG, fetch_fn=errpayload, sleep=lambda s: None)
    assert len(opts) == 1 and not errors and len(calls) == 3


def test_failed_search_is_retried_in_a_later_pass():
    state = {"n": 0}

    def flaky_first_pass(q):
        state["n"] += 1
        return [] if state["n"] <= len(build_specs(CFG)) else fake_fetch()(q)

    opts, errors = fetch_all(build_specs(CFG), CFG, fetch_fn=flaky_first_pass, sleep=lambda s: None)
    assert not errors and {o.query for o in opts} == {s.id for s in build_specs(CFG)}


def test_empty_answer_is_a_failure_not_no_flights():
    opts, errors = fetch_all(build_specs(CFG)[:1], CFG, fetch_fn=lambda q: [], sleep=lambda s: None)
    assert opts == [] and "EmptyResult" in next(iter(errors.values()))
