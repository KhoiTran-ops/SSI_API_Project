"""Chế độ tự động: ghi dữ liệu thời gian thực trong giờ giao dịch, cập nhật kho ngay khi SSI công bố dữ liệu ngày.

Một tiến trình, một phiên đăng nhập cho cả WebSocket và REST (mỗi khóa chỉ một phiên). Chạy kèm giao diện
(`python main.py run --auto`) hoặc riêng (`python main.py auto`). Giao diện tự chuyển từ giá trong phiên sang giá
đóng cửa chính thức khi kho có phiên mới, vì bộ nhớ đệm khóa theo thời điểm thay thư mục `daily`.
"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime, time, timedelta

from . import pipeline, portfolio, recorder, store
from .config import ROOT, VN_TZ, data_dir

log = logging.getLogger(__name__)

RECORD_FROM, RECORD_UNTIL = time(8, 58), time(15, 2)          # gồm ATC và giao dịch thỏa thuận đến 15:00
PUBLISH_FROM, PUBLISH_UNTIL = time(15, 30), time(21, 0)      # SSI công bố giá cổ phiếu ngày khoảng 17:30 (25/11/2026)
PUBLISH_POLL_SECONDS = 15 * 60
IDLE_SECONDS = 60
WATCH_TOP = 30                                               # thêm 30 mã HOSE giá trị khớp lớn nhất 20 phiên


def watchlist(lake, extra: list[str], top: int = WATCH_TOP) -> list[str]:
    """Mã cần ghi: mã trong danh mục và các mã HOSE có giá trị khớp bình quân 20 phiên lớn nhất."""
    with store.Warehouse(lake, read_only=True) as wh:
        rows = wh.rows("""
            WITH s AS (SELECT DISTINCT date FROM index_daily WHERE symbol = 'VNINDEX' ORDER BY date DESC LIMIT 20)
            SELECT d.symbol FROM daily d JOIN securities c USING (symbol)
            WHERE c.board = 'HOSE' AND d.date IN (SELECT date FROM s)
            GROUP BY d.symbol ORDER BY sum(d.match_val) DESC LIMIT ?""", [top])
    return sorted(set(extra) | {s for (s,) in rows})


def stock_data_published(md, day: date, probe: str = "VCB") -> bool:
    """SSI đã có giá cổ phiếu phiên `day` chưa (chỉ số được công bố sớm hơn giá cổ phiếu khoảng 1,5 giờ)."""
    d = day.strftime("%Y/%m/%d")
    return any(str(r.get("tradingDate", ""))[:10] == d for r in md.summary(d, d, symbol=probe))


def lake_has_session(lake, day: date) -> bool:
    """Kho đã có phiên `day` cho cả chỉ số và đa số mã (theo cùng quy tắc của `Pipeline.published_session`)."""
    with store.Warehouse(lake, read_only=True) as wh:
        if wh.scalar("SELECT max(date) FROM index_daily WHERE symbol = 'VNINDEX'") != day:
            return False
        counts = wh.rows("SELECT date, count(*) FROM daily WHERE date >= ? GROUP BY date ORDER BY date DESC LIMIT 2",
                         [day - timedelta(days=10)])
    return len(counts) == 2 and counts[0][0] == day and counts[0][1] >= 0.5 * counts[1][1]


def update_lake(md, root) -> dict:
    """Như lệnh `update` nhưng dùng phiên đăng nhập sẵn có."""
    with store.Warehouse(root / "lake") as wh:
        started, status, failures = store.now(), "failed", []
        job = pipeline.Pipeline(md, wh)
        try:
            result = job.run()
            failures = job.failures
            status = "partial" if failures else "ok"
        finally:
            pipeline.record_run(wh, started, status, getattr(md, "calls", 0), failures or job.failures)
    return result


class AutoRunner(threading.Thread):
    """Vòng lặp nền; `md` dùng chung cho các thao tác đọc tài khoản trong cùng tiến trình (giữ `lock` khi gọi)."""

    def __init__(self, md, root=None, clock=None):
        super().__init__(name="vnmkt-auto", daemon=True)
        self.md, self.root = md, root or data_dir()
        self.clock = clock or (lambda: datetime.now(VN_TZ))
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.recorded: date | None = None
        self.updated: date | None = None
        self.state = "chờ"

    def symbols(self) -> list[str]:
        path = ROOT / "data" / "portfolio.json"
        held = portfolio.load(path if path.exists() else ROOT / "data_sample" / "portfolio.json").symbols
        return watchlist(self.root / "lake", held)

    def step(self) -> float:
        """Làm một việc theo giờ, trả số giây nên chờ trước bước kế tiếp."""
        now = self.clock()
        today, t = now.date(), now.time()
        if today.weekday() >= 5:
            self.state = "nghỉ cuối tuần"
            return IDLE_SECONDS * 10
        if RECORD_FROM <= t < RECORD_UNTIL and self.recorded != today:
            until = datetime.combine(today, RECORD_UNTIL, tzinfo=now.tzinfo)
            symbols = self.symbols()
            self.state = f"đang ghi {len(symbols)} mã"
            rec = recorder.Recorder(self.md, store.TickWriter(self.root / "lake"), symbols, ["VNINDEX"])
            counts = rec.run(max((until - now).total_seconds(), 0))
            log.info("Ghi xong %s: %s", today, counts)
            self.recorded = today
            return 1
        if PUBLISH_FROM <= t < PUBLISH_UNTIL and self.updated != today:
            with self.lock:
                published = stock_data_published(self.md, today)
                if published:
                    self.state = "đang cập nhật kho"
                    log.info("SSI đã công bố dữ liệu %s: cập nhật kho", today)
                    update_lake(self.md, self.root)
                    # Hỏi một ngày thì SSI trả sớm hơn hỏi theo khoảng (cách `update` lấy): chỉ coi là xong khi kho
                    # thật sự có phiên hôm nay với đủ mã, không thì thử lại lần sau (gặp 26/11/2026).
                    if lake_has_session(self.root / "lake", today):
                        self.updated = today
                        self.state = f"đã cập nhật phiên {today:%d/%m}"
                        return IDLE_SECONDS
                    self.state = "SSI chưa trả đủ dữ liệu ngày, sẽ thử lại"
                    return PUBLISH_POLL_SECONDS
            self.state = "chờ SSI công bố dữ liệu ngày"
            return PUBLISH_POLL_SECONDS
        self.state = "chờ phiên"
        return IDLE_SECONDS

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                wait = self.step()
            except Exception:  # lỗi mạng hoặc SSI: ghi log, thử lại sau, không làm dừng giao diện
                log.exception("Chế độ tự động gặp lỗi; thử lại sau")
                self.state = "lỗi, sẽ thử lại"
                wait = PUBLISH_POLL_SECONDS
            self.stop_event.wait(wait)


RUNNER: AutoRunner | None = None


def start(md) -> AutoRunner:
    global RUNNER
    RUNNER = AutoRunner(md)
    RUNNER.start()
    return RUNNER

