# -*- coding: utf-8 -*-
"""本地数据库 market.db：日线行情和每天的模型快照。页面只读这里，数据源断了也能打开。"""
import os, json, sqlite3, threading
import pandas as pd

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE, "options_data", "market.db")
_lock = threading.Lock()


def connect(path=None):
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS prices(
        symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
        PRIMARY KEY(symbol, date))""")
    con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS snapshots(date TEXT PRIMARY KEY, payload TEXT)")
    return con


def upsert_prices(df, path=None):
    """df 列：symbol, date(YYYY-MM-DD), open, high, low, close, volume。"""
    if df is None or df.empty:
        return 0
    rows = df[["symbol", "date", "open", "high", "low", "close", "volume"]].itertuples(index=False, name=None)
    with _lock:
        con = connect(path)
        with con:
            con.executemany("INSERT OR REPLACE INTO prices VALUES (?,?,?,?,?,?,?)", list(rows))
        con.close()
    return len(df)


def last_dates(path=None):
    con = connect(path)
    out = dict(con.execute("SELECT symbol, MAX(date) FROM prices GROUP BY symbol").fetchall())
    con.close()
    return out


def load_panel(symbols=None, field="close", start=None, path=None):
    """返回 日期 × 代码 的表。"""
    con = connect(path)
    q, args = f"SELECT date, symbol, {field} FROM prices", []
    conds = []
    if start:
        conds.append("date >= ?")
        args.append(start)
    if symbols:
        conds.append("symbol IN (%s)" % ",".join("?" * len(symbols)))
        args += list(symbols)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    df = pd.read_sql_query(q, con, params=args)
    con.close()
    if df.empty:
        return pd.DataFrame()
    p = df.pivot(index="date", columns="symbol", values=field)
    p.index = pd.to_datetime(p.index)
    return p.sort_index()


def set_meta(key, value, path=None):
    with _lock:
        con = connect(path)
        with con:
            con.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, json.dumps(value, ensure_ascii=False)))
        con.close()


def get_meta(key, default=None, path=None):
    con = connect(path)
    r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    con.close()
    return json.loads(r[0]) if r else default


def save_snapshot(date, payload, path=None):
    with _lock:
        con = connect(path)
        with con:
            con.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?)", (date, json.dumps(payload, ensure_ascii=False)))
        con.close()


def latest_snapshot(path=None):
    con = connect(path)
    r = con.execute("SELECT payload FROM snapshots ORDER BY date DESC LIMIT 1").fetchone()
    con.close()
    return json.loads(r[0]) if r else None
