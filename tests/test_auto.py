from datetime import datetime
from pathlib import Path

import pytest

from vnmkt import auto
from vnmkt.config import VN_TZ

SAMPLE_LAKE = Path(__file__).resolve().parents[1] / "data_sample" / "lake"


class FakeMD:
    def __init__(self, published=False):
        self.published = published

    def summary(self, start, end, symbol=None, index=None):
        return [{"tradingDate": start, "symbol": symbol}] if self.published else []


@pytest.fixture
def calls(monkeypatch, tmp_path):
    log = {"record": [], "update": 0}

    class FakeRecorder:
        def __init__(self, md, writer, symbols, indices):
            self.symbols = symbols

        def run(self, seconds):
            log["record"].append((len(self.symbols), seconds))
            return {"trade": 1}

    monkeypatch.setattr(auto.recorder, "Recorder", FakeRecorder)
    monkeypatch.setattr(auto, "update_lake", lambda md, root: log.__setitem__("update", log["update"] + 1))
    monkeypatch.setattr(auto.AutoRunner, "symbols", lambda self: ["HPG", "VCB"])
    monkeypatch.setattr(auto, "lake_has_session", lambda lake, day: log["update"] >= log.get("needed", 1))
    return log


def runner(md, when):
    return auto.AutoRunner(md, root=Path("unused"), clock=lambda: when)


def test_weekend_does_nothing(calls):
    r = runner(FakeMD(), datetime(2026, 11, 28, 10, 0, tzinfo=VN_TZ))   # thứ Bảy
    r.step()
    assert calls["record"] == [] and calls["update"] == 0


def test_records_until_session_end_once_per_day(calls):
    r = runner(FakeMD(), datetime(2026, 11, 26, 13, 40, tzinfo=VN_TZ))
    r.step()
    r.step()
    assert calls["record"] == [(2, (15 * 60 + 2 - (13 * 60 + 40)) * 60)]   # ghi đến 15:02, chỉ một lần


def test_updates_only_after_ssi_publishes_stock_prices(calls):
    md = FakeMD(published=False)
    r = runner(md, datetime(2026, 11, 26, 16, 0, tzinfo=VN_TZ))
    assert r.step() == auto.PUBLISH_POLL_SECONDS and calls["update"] == 0
    md.published = True
    r.step()
    r.step()
    assert calls["update"] == 1 and r.updated == datetime(2026, 11, 26).date()


def test_errors_do_not_kill_the_loop(calls, monkeypatch):
    r = runner(FakeMD(), datetime(2026, 11, 26, 16, 0, tzinfo=VN_TZ))
    monkeypatch.setattr(auto, "stock_data_published", lambda md, day: (_ for _ in ()).throw(RuntimeError("mạng")))
    monkeypatch.setattr(r.stop_event, "wait", lambda s: r.stop_event.set())
    r.run()                                                     # không ném lỗi ra ngoài
    assert "lỗi" in r.state


def test_watchlist_adds_most_traded_hose_stocks():
    w = auto.watchlist(SAMPLE_LAKE, ["PVS"], top=10)
    assert "PVS" in w and 10 <= len(w) <= 11


def test_keeps_polling_when_update_did_not_bring_the_session(calls):
    calls["needed"] = 2                                      # lần cập nhật đầu chưa có phiên hôm nay trong kho
    r = runner(FakeMD(published=True), datetime(2026, 11, 26, 16, 0, tzinfo=VN_TZ))
    assert r.step() == auto.PUBLISH_POLL_SECONDS and r.updated is None
    r.step()
    assert calls["update"] == 2 and r.updated is not None


def test_lake_has_session_on_sample_lake():
    from vnmkt import store
    with store.Warehouse(SAMPLE_LAKE, read_only=True) as wh:
        last = wh.scalar("SELECT max(date) FROM index_daily WHERE symbol = 'VNINDEX'")
    from datetime import timedelta
    assert auto.lake_has_session(SAMPLE_LAKE, last) is True
    assert auto.lake_has_session(SAMPLE_LAKE, last + timedelta(days=1)) is False
