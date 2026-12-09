# -*- coding: utf-8 -*-
"""
IBKR 历史数据：按需读取、只补缺口、排队限速。

以前每查一个代码都要重新读 6 组 K 线（最长 5 年日线）和 5 年隐含波动率，请求又多又大，
很容易碰到 IBKR 的频率限制，Gateway 一抖就整页失败。现在改成：

  1. 每个“代码 + 周期”的 K 线存在本地（options_data/bars/QQQ_1h.json），记着已经读到的起始日期
  2. 你选了起始日期才去读；本地已经有的部分不再读
     - 起始日期比本地更早：只读更早的那一段
     - 本地最后一根 K 线不是最新的：只读最后一根之后的那一段
  3. 所有历史数据请求都经过 Pacer 排队：同一个请求 15 秒内不重复发，10 分钟内最多 50 个，
     两个请求之间至少隔 0.5 秒（IBKR 的上限是 10 分钟 60 个，这里留了余量）

这个文件不依赖看板的其他部分，可以单独测试（见 test_ib_history.py）。
"""
import os, json, math, time, threading
from collections import deque
from datetime import date, datetime, timedelta

# 周期 -> (IBKR 的 K 线大小, 读取的数据种类, 最多往前读多少天, 最新数据多久算过期（秒）)
SPECS = {
    "5m":  ("5 mins",  "TRADES", 60,   120),
    "15m": ("15 mins", "TRADES", 365,  300),
    "30m": ("30 mins", "TRADES", 365,  300),
    "1h":  ("1 hour",  "TRADES", 730,  600),
    "2h":  ("2 hours", "TRADES", 1095, 600),
    "1d":  ("1 day",   "TRADES", 7300, 1800),
    "iv":  ("1 day",   "OPTION_IMPLIED_VOLATILITY", 1825, 3600),
}
# 打开一个代码时默认读的范围（天）。交易台需要 5m、15m、1h、1d；隐含波动率默认一年
DEFAULT_DAYS = {"5m": 5, "15m": 30, "1h": 30, "1d": 400, "iv": 364}


REQ_TIMEOUT = 60      # 单个历史数据请求最多等多少秒
CHUNK_DAYS = 180      # 长请求超时后，每段最多读多少天


def _tz(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return None


# ---------------------------------------------------------------- 限速

class Pacer:
    """所有历史数据请求排队。wait() 返回前保证不超过频率限制。"""

    def __init__(self, per_window=50, window=600, min_gap=0.5, same_gap=15, clock=time.time, sleeper=time.sleep):
        self.per_window, self.window, self.min_gap, self.same_gap = per_window, window, min_gap, same_gap
        self.clock, self.sleeper = clock, sleeper
        self.sent = deque()          # 最近 window 秒内发出的请求时间
        self.last_same = {}          # 请求内容 -> 上次发出的时间
        self.lock = threading.Lock()

    def delay(self, key):
        """现在发这个请求还要等多少秒。"""
        now = self.clock()
        while self.sent and now - self.sent[0] >= self.window:
            self.sent.popleft()
        d = 0.0
        if self.sent:
            d = max(d, self.min_gap - (now - self.sent[-1]))
        if len(self.sent) >= self.per_window:
            d = max(d, self.window - (now - self.sent[0]))
        if key in self.last_same:
            d = max(d, self.same_gap - (now - self.last_same[key]))
        return max(d, 0.0)

    def wait(self, key, on_wait=None):
        with self.lock:
            while True:
                d = self.delay(key)
                if d <= 0:
                    break
                if on_wait:
                    on_wait(d)
                self.sleeper(min(d, 1.0))
            now = self.clock()
            self.sent.append(now)
            self.last_same[key] = now


# ---------------------------------------------------------------- 本地存储

def _today():
    return date.today()


def duration_str(days):
    """IBKR 的 durationStr：一年以内用天；超过一年用月（比直接取整到年少读很多），超过 10 年用年。"""
    days = max(int(math.ceil(days)), 1)
    if days <= 365:
        return f"{days} D"
    if days <= 3650:
        return f"{int(math.ceil(days / 30))} M"
    return f"{int(math.ceil(days / 365))} Y"


class BarStore:
    """一个“代码 + 周期”的本地 K 线。rows: [[时间, 开, 高, 低, 收, 量], ...]，按时间排序。"""

    def __init__(self, folder, symbol, key):
        self.path = os.path.join(folder, f"{symbol.replace(' ', '_')}_{key}.json")
        self.key = key
        self.rows, self.start, self.fetched = [], None, 0.0
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            self.rows, self.start, self.fetched = d.get("rows", []), d.get("start"), d.get("fetched", 0.0)
        except (OSError, ValueError):
            pass

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"key": self.key, "start": self.start, "fetched": self.fetched, "rows": self.rows}, f)
        os.replace(tmp, self.path)

    def merge(self, new_rows):
        m = {r[0]: r for r in self.rows}
        for r in new_rows:
            m[r[0]] = r            # 同一时间的 K 线以新读到的为准（最后一根常常是还没走完的）
        self.rows = [m[k] for k in sorted(m)]

    def since(self, start):
        return [r for r in self.rows if r[0][:10] >= start] if start else list(self.rows)


def plan(store, want_start, now_ts, today=None):
    """算出要补读哪几段。返回 [(结束时间或 ""(=现在), 天数), ...] 和实际起始日期（超过上限时会被截短）。"""
    today = today or _today()
    size, what, max_days, fresh = SPECS[store.key]
    earliest = (today - timedelta(days=max_days)).isoformat()
    clamped = want_start < earliest
    want_start = max(want_start, earliest)
    reqs = []
    if not store.rows:
        reqs.append(("", (today - date.fromisoformat(want_start)).days + 1))
        return reqs, want_start, clamped
    first_day, last_day = store.rows[0][0][:10], store.rows[-1][0][:10]
    have_start = store.start or first_day
    if want_start < have_start:
        # 更早的一段：从想要的起始日读到本地第一根 K 线那天
        reqs.append((first_day, (date.fromisoformat(first_day) - date.fromisoformat(want_start)).days + 1))
    if now_ts - store.fetched > fresh:
        # 最新的一段：从本地最后一根 K 线那天读到现在（含最后一天，重读那根可能没走完的 K 线）
        reqs.append(("", (today - date.fromisoformat(last_day)).days + 1))
    return reqs, want_start, clamped


def ensure(ib, contract, folder, symbol, key, want_start, pacer, to_row, on_msg=None,
           now_ts=None, today=None, tz="America/New_York"):
    """保证本地有 key 周期从 want_start 到现在的 K 线，只读缺的部分。返回 (rows, 说明)。"""
    store = BarStore(folder, symbol, key)
    now_ts = now_ts if now_ts is not None else time.time()
    reqs, want_start, clamped = plan(store, want_start, now_ts, today)
    size, what = SPECS[key][0], SPECS[key][1]
    got_any = False
    def one(end_dt, days):
        dur = duration_str(days)
        if on_msg:
            on_msg(f"读取 {symbol} {key} K 线：{('到 ' + str(end_dt)[:10]) if end_dt else '最新'}，{dur}")
        pacer.wait((symbol, key, str(end_dt), dur),
                   on_wait=(lambda d: on_msg(f"排队中，避免超过 IBKR 的请求频率（约 {int(d) + 1} 秒）")) if on_msg else None)
        return ib.reqHistoricalData(contract, endDateTime=end_dt, durationStr=dur, barSizeSetting=size,
                                    whatToShow=what, useRTH=True, timeout=REQ_TIMEOUT) or []

    def chunked(end_dt, days):
        """一次读太长会超时（IBKR 晚上或刚登录时尤其慢）：拆成每段不超过 CHUNK_DAYS 天，从近往远读。"""
        out, cur, left = [], end_dt, days
        while left > 0:
            n = min(CHUNK_DAYS, left)
            bars = one(cur, n)
            if not bars:
                break
            out = list(bars) + out
            first = bars[0].date
            cur = first if isinstance(first, datetime) else datetime(first.year, first.month, first.day, tzinfo=_tz(tz))
            left -= n
        return out

    got_any = False
    for end, days in reqs:
        end_dt = ""
        if end:
            end_dt = datetime.fromisoformat(end).replace(tzinfo=_tz(tz))
        try:
            bars = one(end_dt, days)
        except ConnectionError:
            raise
        except Exception:
            if days <= CHUNK_DAYS:
                raise
            if on_msg:
                on_msg(f"{symbol} {key} 一次读不完，改为分段读取")
            bars = chunked(end_dt or datetime.now(_tz(tz)), days)
        rows = [to_row(b) for b in bars]
        if rows:
            got_any = True
        store.merge(rows)
        if not end:
            store.fetched = now_ts
    if reqs:
        # 起始日期记成“已经请求过的最早日期”，这样上市不久的代码不会每次都去读不存在的更早数据
        if store.start is None or want_start < store.start:
            store.start = want_start if (got_any or store.rows) else store.start
        store.save()
    note = "超过这个周期能读的最长历史，已从 " + want_start + " 开始" if clamped else ""
    return store.since(want_start), note


def stored(folder, symbol, key, start=None):
    """不连 IBKR，只读本地已有的 K 线。"""
    s = BarStore(folder, symbol, key)
    return s.since(start) if start else s.rows
