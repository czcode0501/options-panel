# -*- coding: utf-8 -*-
"""
日线采集器：把成分股和指数的日线补到本地数据库，然后重算模型、存当天快照。

- 第一次运行会下载 2000 年以来的历史（约 500 只股票，需要几分钟到十几分钟，只做一次）
- 之后每次只补最后一个交易日之后的几天
- 看板启动后会在后台自动跑：启动时数据过期就补一次；每个交易日美东 16:30 以后再补一次

也可以单独运行：python -m market.collector
"""
import sys, time, threading, traceback
from datetime import date, datetime, timedelta
import pandas as pd

from . import store, sources, model

HISTORY_START = "2000-01-01"
status = {"state": "idle", "msg": "", "last_run": None, "error": "", "progress": ""}
_run_lock = threading.Lock()


def _log(msg):
    status["progress"] = msg
    print(time.strftime("%H:%M:%S"), "[market]", msg)


def last_trading_day(now=None):
    """美东时间最近一个已经收盘的交易日（只排除周末，节假日由数据本身体现）。"""
    try:
        from zoneinfo import ZoneInfo
        now = now or datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        now = now or datetime.utcnow() - timedelta(hours=5)
    d = now.date()
    if now.hour < 16 or (now.hour == 16 and now.minute < 30):
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def update_prices():
    members, src = sources.constituents()
    syms = [m[0] for m in members]
    store.set_meta("constituents", {"source": src, "count": len(syms), "symbols": syms})
    wanted = syms + list(sources.MARKET_SERIES) + sources.SECTOR_ETFS
    last = store.last_dates()
    new = [s for s in wanted if s not in last]
    old = [s for s in wanted if s in last]
    used = set()
    if new:
        _log(f"首次下载 {len(new)} 个代码 {HISTORY_START} 以来的日线，只需要做一次")
        df, u = sources.fetch_daily(new, HISTORY_START, log=_log)
        store.upsert_prices(df)
        used |= set(u)
    if old:
        start = (pd.Timestamp(min(last[s] for s in old)) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")
        _log(f"补读 {len(old)} 个代码 {start} 之后的日线")
        df, u = sources.fetch_daily(old, start, log=_log)
        store.upsert_prices(df)
        used |= set(u)
    store.set_meta("sources", sorted(used))
    return syms


def compute(syms=None):
    if syms is None:
        syms = (store.get_meta("constituents") or {}).get("symbols", [])
    _log("计算因子和风险模型")
    close = store.load_panel(syms, "close")
    volume = store.load_panel(syms, "volume")
    mk_syms = list(sources.MARKET_SERIES)
    mkc = store.load_panel(mk_syms, "close")
    mkv = store.load_panel(["SPY"], "volume")
    missing = [s for s in mk_syms if s not in mkc]
    if missing:
        raise RuntimeError("缺少这些指数 / ETF 的数据：" + "、".join(missing))
    mk = {s: mkc[s] for s in mk_syms}
    mk["SPY_vol"] = mkv["SPY"]
    # 以标普 500 指数的交易日为准
    idx = mk["^GSPC"].dropna().index
    close, volume = close.reindex(idx), volume.reindex(idx)
    meta = store.get_meta("constituents") or {}
    note = (f"宽度按当前 {meta.get('count', len(syms))} 只标普 500 成分股计算（{meta.get('source', '')}）。"
            "用今天的成分股回看历史会有幸存者偏差：早年的宽度偏乐观。")
    out = model.run(close, volume, mk, note)
    out["sources"] = store.get_meta("sources", [])
    out["generated"] = datetime.now().isoformat(timespec="minutes")
    store.save_snapshot(out["as_of"], out)
    return out


def run_once(force=False):
    """补数据并重算。已经是最新的就只返回快照。"""
    if not _run_lock.acquire(blocking=False):
        return None
    try:
        status.update(state="running", error="")
        snap = store.latest_snapshot()
        if not force and snap and snap.get("as_of") >= last_trading_day().isoformat():
            status.update(state="ok", msg="已是最新")
            return snap
        syms = update_prices()
        out = compute(syms)
        status.update(state="ok", msg="", last_run=datetime.now().isoformat(timespec="minutes"), progress="")
        return out
    except Exception as e:
        traceback.print_exc()
        status.update(state="error", error=str(e) or type(e).__name__)
        return None
    finally:
        _run_lock.release()


def scheduler():
    """后台线程：启动时补一次，之后每 15 分钟看一下有没有新的收盘数据。"""
    while True:
        try:
            run_once()
        except Exception:
            traceback.print_exc()
        time.sleep(900)


def start_background():
    t = threading.Thread(target=scheduler, daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    r = run_once(force="--force" in sys.argv)
    if r:
        m = r["model"]
        print("数据日期", r["as_of"], "| 回撤概率", m["prob"], "| 风险分", m["risk_score"], m["tier"])
    else:
        print("失败：", status["error"])
