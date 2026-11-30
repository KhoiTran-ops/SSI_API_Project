"""Truy cập dữ liệu cho giao diện: kho Parquet (chỉ đọc), danh mục người dùng, các bảng tính sẵn có cache."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import duckdb
import pandas as pd

from .. import context, market, performance, rules, store
from ..config import ROOT, data_dir
from ..portfolio import Portfolio, load, save

SAMPLE_LAKE = ROOT / "data_sample" / "lake"
SAMPLE_PORTFOLIO = ROOT / "data_sample" / "portfolio.json"


def lake() -> tuple[Path, bool]:
    """Kho đang dùng và cờ "là dữ liệu mẫu". Không có kho thật thì dùng data_sample."""
    real = data_dir() / "lake"
    if store.scan(real, "daily") is not None:
        return real, real.resolve() == SAMPLE_LAKE.resolve()
    return SAMPLE_LAKE, True


def _key() -> str:
    """Khóa cache: đường dẫn kho + thời điểm thay thư mục daily (đổi sau mỗi lần cập nhật kho)."""
    root, _ = lake()
    daily = root / "daily"
    return f"{root}|{daily.stat().st_mtime_ns if daily.exists() else 0}"


def _root(key: str) -> Path:
    return Path(key.split("|", 1)[0])


def open_warehouse() -> store.Warehouse:
    """Mở kho đang dùng ở chế độ chỉ đọc (dùng trong `with`)."""
    return store.Warehouse(lake()[0], read_only=True)


@lru_cache(maxsize=2)
def _liquidity(key: str) -> market.FloorLiquidity:
    with store.Warehouse(_root(key), read_only=True) as wh:
        return market.floor_liquidity(wh)


def liquidity() -> market.FloorLiquidity:
    return _liquidity(_key())


@lru_cache(maxsize=2)
def _symbols(key: str) -> pd.DataFrame:
    with store.Warehouse(_root(key), read_only=True) as wh:
        return market.known_symbols(wh)


def symbols() -> pd.DataFrame:
    return _symbols(_key())


@lru_cache(maxsize=64)
def _quotes(key: str, symbols_: tuple[str, ...]) -> pd.DataFrame:
    with store.Warehouse(_root(key), read_only=True) as wh:
        return market.quotes(wh, list(symbols_))


def quotes(symbols_: list[str]) -> pd.DataFrame:
    """Giá mới nhất từng mã. Hôm nay có dữ liệu thời gian thực mà kho chưa có phiên hôm nay thì dùng giá khớp gần nhất
    (cột `live` là thời điểm khớp); khi SSI công bố dữ liệu ngày và kho được cập nhật, tự chuyển sang giá đóng cửa.
    Giá tham chiếu cho phiên kế tiếp (`ref`) lấy theo giá khớp gần nhất (UPCoM: gần đúng, chính xác là giá bình quân)."""
    q = _quotes(_key(), tuple(sorted(set(symbols_)))).copy()
    q["live"] = pd.NaT
    live = live_prices([s for s in q.index])
    for s, (price, at) in live.items():
        q.loc[s, ["price", "ref"]] = price
        q.loc[s, "date"] = pd.Timestamp(at).date()
        q.loc[s, "live"] = pd.Timestamp(at)
    return q


@lru_cache(maxsize=4)
def _path_2022(key: str, symbols_: tuple[str, ...]):
    with store.Warehouse(_root(key), read_only=True) as wh:
        start, end = market.drawdown_window(wh, 2022)
        returns, volume, replaced = market.historical_path(wh, list(symbols_), start, end)
    return start, end, returns, volume, replaced


def path_2022(symbols_: list[str]):
    start, end, returns, volume, replaced = _path_2022(_key(), tuple(symbols_))
    return start, end, returns.copy(), volume.copy(), replaced


@lru_cache(maxsize=32)
def _attribution(key: str, day_iso: str, items: tuple):
    from datetime import date
    with store.Warehouse(_root(key), read_only=True) as wh:
        try:
            return context.attribute_day(wh, dict(items), date.fromisoformat(day_iso))
        except LookupError:
            return None


def day_attribution(quantities: dict, day):
    """Phân tách lợi suất phiên `day` của danh mục (dùng chung trang Tổng quan và Thị trường, có bộ nhớ đệm)."""
    if not quantities or day is None:
        return None
    return _attribution(_key(), day.isoformat(), tuple(sorted(quantities.items())))


_LIVE: dict = {}


def _live_topic(root: Path, today, topic: str) -> pd.DataFrame:
    """Dữ liệu thời gian thực hôm nay của một topic; chỉ đọc lại khi có tệp mới hoặc tệp đổi (bộ ghi thêm tệp mỗi 30 giây)."""
    from ..tick_quality import clean_trades, read_topic
    folder = root / "ticks" / f"date={today.isoformat()}" / f"topic={topic}"
    files = sorted(folder.glob("*.parquet")) if folder.exists() else []
    sig = tuple((f.name, f.stat().st_mtime_ns) for f in files)
    cached = _LIVE.get((str(folder)))
    if cached is None or cached[0] != sig:
        frame = clean_trades(root, today) if topic == "trade" else read_topic(root, today, topic)
        _LIVE[str(folder)] = cached = (sig, frame)
    return cached[1]


def _live_trades(root: Path, today):
    return _live_topic(root, today, "trade")


def live_session():
    """Hôm nay, nếu đã có dữ liệu thời gian thực mà kho chưa có phiên hôm nay (SSI chưa công bố dữ liệu ngày)."""
    from datetime import datetime
    from ..config import VN_TZ
    today = datetime.now(VN_TZ).date()
    session = last_session()
    if session is not None and today <= session:
        return None
    folder = lake()[0] / "ticks" / f"date={today.isoformat()}"
    return today if (folder / "topic=index").exists() or (folder / "topic=trade").exists() else None


def live_index(today, index: str = "VNINDEX"):
    """Bản ghi chỉ số mới nhất trong phiên (value, change_pct, advances, declines, ...), hoặc None."""
    try:
        frame = _live_topic(lake()[0], today, "index")
    except (OSError, ValueError, duckdb.Error):
        return None
    if frame.empty:
        return None
    frame = frame[frame["index"] == index]
    return frame.sort_values(["time", "received_at"], kind="stable").iloc[-1] if len(frame) else None


def live_room(today, symbols: list[str]) -> pd.DataFrame:
    """Khối ngoại trong phiên theo mã: lũy kế mua/bán và room, bản ghi mới nhất của từng mã."""
    try:
        frame = _live_topic(lake()[0], today, "room")
    except (OSError, ValueError, duckdb.Error):
        return pd.DataFrame()
    if frame.empty:
        return frame
    frame = frame[frame["symbol"].isin(symbols)]
    return frame.sort_values(["time", "received_at"], kind="stable").groupby("symbol").tail(1).set_index("symbol")


def last_closes(symbols_: list[str]) -> pd.Series:
    """Giá đóng cửa phiên cuối trong kho (không thay bằng giá trong phiên)."""
    return _quotes(_key(), tuple(sorted(set(symbols_))))["price"]


@lru_cache(maxsize=1)
def _last_session(key: str):
    with store.Warehouse(_root(key), read_only=True) as wh:
        return wh.scalar("SELECT max(date) FROM index_daily WHERE symbol = 'VNINDEX'")


def last_session():
    return _last_session(_key())


def user_portfolio_path() -> Path:
    """Luôn trong data/ (Git bỏ qua), kể cả khi chạy bằng DATA_DIR=data_sample, để không ghi đè bộ mẫu."""
    return ROOT / "data" / "portfolio.json"


def initial_portfolio() -> Portfolio:
    path = user_portfolio_path()
    return load(path if path.exists() else SAMPLE_PORTFOLIO)


def sample_portfolio() -> Portfolio:
    return load(SAMPLE_PORTFOLIO)


def save_portfolio(p: Portfolio) -> Path:
    path = user_portfolio_path()
    save(p, path)
    return path


def rules_path() -> Path:
    return ROOT / "data" / "rules.json"


def initial_rules() -> rules.Rules:
    return rules.load(rules_path())


def save_rules(r: rules.Rules) -> Path:
    rules.save(r, rules_path())
    return rules_path()


SAMPLE_JOURNAL = ROOT / "data_sample" / "journal.json"


def journal_path() -> Path:
    return ROOT / "data" / "journal.json"


def initial_journal() -> performance.Journal:
    return performance.load(journal_path() if journal_path().exists() else SAMPLE_JOURNAL)


def sample_journal() -> performance.Journal:
    return performance.load(SAMPLE_JOURNAL)


def save_journal(j: performance.Journal) -> Path:
    performance.save(j, journal_path())
    return journal_path()


def status() -> dict:
    """Trạng thái dữ liệu cho thanh bên: phiên cuối, lần cập nhật cuối, lần ghi thời gian thực cuối."""
    root, sample = lake()
    out = {"sample": sample, "session": None, "run_at": None, "run_status": None, "tick_at": None}
    try:
        with store.Warehouse(root, read_only=True) as wh:
            out["session"] = wh.scalar("SELECT max(date) FROM index_daily WHERE symbol = 'VNINDEX'")
            row = wh.rows("SELECT finished_at, status FROM runs ORDER BY started_at DESC LIMIT 1")
            if row:
                out["run_at"], out["run_status"] = row[0]
    except Exception:  # kho hỏng hoặc đang được thay: thanh bên báo không đọc được, không làm treo trang
        out["error"] = True
    days = sorted((root / "ticks").glob("date=*"))
    if days:
        files = list(days[-1].glob("topic=*/*.parquet"))
        if files:
            import duckdb
            con = duckdb.connect(":memory:")
            try:
                paths = ", ".join("'" + f.as_posix().replace("'", "''") + "'" for f in files)
                out["tick_at"] = con.execute(f"SELECT max(received_at) FROM read_parquet([{paths}], "
                                             "union_by_name = true)").fetchone()[0]
            except duckdb.Error:
                pass
            finally:
                con.close()
    return out


def live_prices(symbols: list[str]) -> dict:
    """Giá khớp gần nhất hôm nay từ dữ liệu thời gian thực đã ghi, chỉ khi hôm nay mới hơn phiên cuối trong kho.
    Trả {mã: (giá, thời điểm)}; không có dữ liệu thì rỗng. Bỏ dòng trùng và giá không dương (tick_quality)."""
    from datetime import datetime
    from ..config import VN_TZ
    today = datetime.now(VN_TZ).date()
    session = last_session()
    if not symbols or (session is not None and today <= session):
        return {}
    try:
        trades = _live_trades(lake()[0], today)
    except (OSError, ValueError, duckdb.Error):  # tệp đang được gộp cuối phiên: lần làm mới sau sẽ đọc lại
        return {}
    if trades.empty:
        return {}
    trades = trades[trades["symbol"].isin(symbols)]
    # Nhiều lệnh cùng thời điểm (ATC 14:45:00): lấy dòng có tổng khối lượng lũy kế lớn nhất, tức lệnh khớp sau cùng.
    last = trades.sort_values(["time", "total_volume"], kind="stable").groupby("symbol").tail(1)
    return {r.symbol: (float(r.price), r.time) for r in last.itertuples()}


def sync_from_ssi(current_portfolio: dict, current_journal: dict, account_type: str = "Margin") -> tuple[dict, dict, str]:
    """Đồng bộ danh mục, ký quỹ và lệnh đã khớp từ tài khoản SSI (chỉ đọc), lưu vào data/ và trả dữ liệu mới.
    Nhật ký mẫu (mô phỏng) không được trộn vào dữ liệu thật; các dòng nạp/rút tự ghi được giữ lại."""
    from datetime import datetime
    from .. import account
    from ..config import VN_TZ, credentials
    from ..portfolio import from_dict, to_dict
    from ..ssi import MarketData
    from .. import auto
    old = performance.from_dict(current_journal)
    if old.simulated:
        old = performance.Journal()
    args = (account_type, from_dict(current_portfolio), old, lake()[0], datetime.now(VN_TZ).date())
    if auto.RUNNER is not None:   # chế độ tự động đang giữ phiên đăng nhập: dùng chung, không đăng nhập lần hai
        with auto.RUNNER.lock:
            res = account.sync(auto.RUNNER.md, *args)
    else:
        busy = ssi_session_busy()
        if busy:
            raise RuntimeError(busy)
        with MarketData(*credentials()) as md:
            res = account.sync(md, *args)
    for path in (user_portfolio_path(), journal_path()):
        if path.exists():
            path.with_suffix(".json.bak").write_bytes(path.read_bytes())
    save(res.portfolio, user_portfolio_path())
    performance.save(res.journal, journal_path())
    return to_dict(res.portfolio), performance.to_dict(res.journal), res.summary()


def ssi_session_busy() -> str | None:
    """Lý do không nên đăng nhập SSI lúc này (mỗi khóa chỉ một phiên): đang ghi thời gian thực hoặc đang cập nhật kho."""
    from datetime import datetime
    s = status()
    if s.get("tick_at") is not None and (datetime.now() - s["tick_at"]).total_seconds() < 90:
        return "Ứng dụng đang ghi dữ liệu trong phiên (lệnh record). Mỗi khóa SSI chỉ hỗ trợ một phiên đăng nhập. Hãy đồng bộ sau khi ghi xong."
    root, sample = lake()
    if not sample:
        try:
            store._WriteLock(root).release()
        except store.WarehouseBusy:
            return "Ứng dụng đang cập nhật dữ liệu thị trường (lệnh update). Hãy đồng bộ sau khi cập nhật xong."
    return None
