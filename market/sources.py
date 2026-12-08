# -*- coding: utf-8 -*-
"""
数据来源（都免费）：

- 成分股名单：GitHub 上公开维护的 S&P 500 名单（datasets/s-and-p-500-companies），读不到时用仓库里的快照
- 日线：
    * 有 Alpaca 免费账号的密钥（写在 .env 里）时，2016 年之后的股票和 ETF 日线优先用 Alpaca，更稳定
    * 其余（更早的历史、指数如 ^VIX、^TNX）用 yfinance
- IB 不参与这里的批量下载，免得占用它的请求额度
"""
import os, io, csv, json, time, urllib.request, urllib.parse
from datetime import date, datetime, timedelta
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.dirname(HERE)
SP500_URL = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
SNAPSHOT = os.path.join(HERE, "sp500_snapshot.csv")

# 模型用到的指数和 ETF：代码 -> (说明, 只能用 yfinance)
MARKET_SERIES = {
    "^GSPC": ("标普 500 指数", True), "SPY": ("SPY", False), "RSP": ("标普 500 等权 ETF", False),
    "IWM": ("罗素 2000 ETF", False), "SMH": ("半导体 ETF", False), "QQQ": ("纳指 100 ETF", False),
    "HYG": ("高收益债 ETF", False), "LQD": ("投资级债 ETF", False),
    "^VIX": ("VIX", True), "^VIX3M": ("VIX3M", True), "^TNX": ("美国 10 年期国债收益率", True),
    "DX-Y.NYB": ("美元指数", True),
}
SECTOR_ETFS = ["XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLU", "XLRE", "XLC"]


def load_env():
    """读 .env 里的 ALPACA_KEY / ALPACA_SECRET（没有就算了）。"""
    path = os.path.join(BASE, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))
    return os.environ.get("ALPACA_KEY"), os.environ.get("ALPACA_SECRET")


def constituents():
    """返回 [(代码, 名称, 行业), ...] 和来源说明。"""
    try:
        req = urllib.request.Request(SP500_URL, headers={"User-Agent": "Mozilla/5.0"})
        text = urllib.request.urlopen(req, timeout=20).read().decode("utf-8")
        rows = list(csv.DictReader(io.StringIO(text)))
        if len(rows) > 450:
            with open(SNAPSHOT, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            return [(r["Symbol"], r["Security"], r["GICS Sector"]) for r in rows], "GitHub 最新名单"
    except Exception:
        pass
    rows = list(csv.DictReader(open(SNAPSHOT, encoding="utf-8")))
    return [(r["Symbol"], r["Security"], r["GICS Sector"]) for r in rows], "本地快照名单"


# ---------------------------------------------------------------- yfinance

def yf_symbol(s):
    return s.replace(".", "-") if not s.startswith("^") and s != "DX-Y.NYB" else s


def fetch_yf(symbols, start, chunk=80, log=print):
    import yfinance as yf
    frames = []
    for i in range(0, len(symbols), chunk):
        part = symbols[i:i + chunk]
        mp = {yf_symbol(s): s for s in part}
        for attempt in range(3):
            try:
                df = yf.download(list(mp), start=start, auto_adjust=True, group_by="ticker", threads=True,
                                 progress=False)
                break
            except Exception as e:
                log(f"yfinance 第 {attempt + 1} 次失败：{e}")
                time.sleep(5 * (attempt + 1))
        else:
            continue
        for ys, s in mp.items():
            try:
                d = df[ys] if isinstance(df.columns, pd.MultiIndex) else df
            except KeyError:
                continue
            d = d.dropna(subset=["Close"])
            if d.empty:
                continue
            frames.append(pd.DataFrame({"symbol": s, "date": d.index.strftime("%Y-%m-%d"), "open": d["Open"].values,
                                        "high": d["High"].values, "low": d["Low"].values, "close": d["Close"].values,
                                        "volume": d["Volume"].fillna(0).values}))
        log(f"yfinance：已下载 {min(i + chunk, len(symbols))}/{len(symbols)}")
        time.sleep(1)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


# ---------------------------------------------------------------- Alpaca（免费版）

def fetch_alpaca(symbols, start, key, secret, chunk=100, log=print):
    """Alpaca 免费版：全市场 SIP 历史日线（不能查最近 15 分钟，日线收盘后读没有影响）。复权：all。"""
    end = (datetime.utcnow() - timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    frames = []
    for i in range(0, len(symbols), chunk):
        part = symbols[i:i + chunk]
        token, rows = None, []
        while True:
            q = {"symbols": ",".join(part), "timeframe": "1Day", "start": start, "end": end, "limit": 10000,
                 "adjustment": "all", "feed": "sip"}
            if token:
                q["page_token"] = token
            req = urllib.request.Request("https://data.alpaca.markets/v2/stocks/bars?" + urllib.parse.urlencode(q),
                                         headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})
            d = json.loads(urllib.request.urlopen(req, timeout=60).read())
            for s, bars in (d.get("bars") or {}).items():
                rows += [(s, b["t"][:10], b["o"], b["h"], b["l"], b["c"], b["v"]) for b in bars]
            token = d.get("next_page_token")
            if not token:
                break
            time.sleep(0.35)            # 免费版每分钟 200 次请求
        frames.append(pd.DataFrame(rows, columns=["symbol", "date", "open", "high", "low", "close", "volume"]))
        log(f"Alpaca：已下载 {min(i + chunk, len(symbols))}/{len(symbols)}")
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def fetch_daily(symbols, start, log=print):
    """按规则选来源下载日线。返回 (DataFrame, 用到的来源列表)。"""
    key, secret = load_env()
    yf_only = [s for s in symbols if s in MARKET_SERIES and MARKET_SERIES[s][1]]
    rest = [s for s in symbols if s not in yf_only]
    frames, used = [], []
    if rest and key and secret and start >= "2016-01-01":
        try:
            frames.append(fetch_alpaca(rest, start, key, secret, log=log))
            used.append("Alpaca")
            rest = []
        except Exception as e:
            log(f"Alpaca 失败，改用 yfinance：{e}")
    todo = yf_only + rest
    if todo:
        frames.append(fetch_yf(todo, start, log=log))
        used.append("yfinance")
    df = pd.concat([f for f in frames if f is not None and not f.empty], ignore_index=True) if frames else pd.DataFrame()
    return df, used
