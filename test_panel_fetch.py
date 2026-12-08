# -*- coding: utf-8 -*-
"""
不连 IBKR，用一个假的 IB 对象跑一遍看板的读取流程，检查：
  1. 第一次查询只读默认的短范围 K 线，不再读 5 年
  2. 读取范围从 30 天改到 60 天，只读新增的到期日，旧的到期日不重读
  3. 再次查询同一个代码，K 线只补最新一段
运行：python test_panel_fetch.py
"""
import sys, types, asyncio, tempfile, shutil, os, math
from datetime import date, datetime, timedelta
from types import SimpleNamespace

# ---- 假的 ib_async 模块（只实现看板用到的部分）
fake = types.ModuleType("ib_async")


class Contract(SimpleNamespace):
    pass


def Stock(symbol, exchange, currency):
    return Contract(symbol=symbol, conId=0, secType="STK")


def Option(symbol, exp, strike=0.0, right="", exchange="SMART", currency="USD", tradingClass=""):
    return Contract(symbol=symbol, lastTradeDateOrContractMonth=exp, strike=strike, right=right, conId=0)


fake.Stock, fake.Option, fake.Index, fake.IB = Stock, Option, Stock, object
sys.modules["ib_async"] = fake

TODAY = date.today()
EXPS = [(TODAY + timedelta(days=d)).strftime("%Y%m%d") for d in (3, 10, 17, 24, 45, 52)]


class FakeIB:
    def __init__(self):
        self.hist, self.details, self.quotes = [], [], 0

    def isConnected(self):
        return True

    def sleep(self, s):
        pass

    def run(self, coro):
        return asyncio.new_event_loop().run_until_complete(coro)

    def qualifyContracts(self, c):
        c.conId = 1

    def reqTickers(self, c):
        return [SimpleNamespace(marketPrice=lambda: 500.0, last=500.0, close=499.0)]

    def reqHistoricalData(self, c, endDateTime, durationStr, barSizeSetting, whatToShow, useRTH, timeout):
        self.hist.append((barSizeSetting, whatToShow, str(endDateTime)[:10], durationStr))
        n, unit = durationStr.split()
        days = int(n) * (365 if unit == "Y" else 1)
        end = endDateTime.date() if endDateTime else TODAY + timedelta(days=1)
        out, d = [], end - timedelta(days=days)
        while d < end:
            if d.weekday() < 5:
                out.append(SimpleNamespace(date=d, open=500, high=505, low=495, close=500 + math.sin(d.toordinal()),
                                           volume=1e6))
            d += timedelta(days=1)
        return out

    def reqSecDefOptParams(self, *a):
        return [SimpleNamespace(exchange="SMART", expirations=EXPS, tradingClass="QQQ")]

    async def reqContractDetailsAsync(self, c):
        self.details.append(c.lastTradeDateOrContractMonth)
        return [SimpleNamespace(contract=Option("QQQ", c.lastTradeDateOrContractMonth, k, c.right))
                for k in range(460, 541, 5)]

    def reqMktData(self, c, ticks):
        self.quotes += 1
        return SimpleNamespace(contract=c, bid=1.0, ask=1.2, last=1.1, volume=10, modelGreeks=None,
                               callOpenInterest=100, putOpenInterest=100)

    def cancelMktData(self, c):
        pass


def main():
    tmp = tempfile.mkdtemp()
    try:
        sys.argv = ["options_panel.py"]
        import options_panel as P
        P.DATA_DIR, P.BARS_DIR = tmp, os.path.join(tmp, "bars")
        ib = FakeIB()
        P.IBREF["ib"] = ib
        P.PACER.sleeper = lambda s: None

        def run(days, force=False):
            data = P.load_symbol(ib, "QQQ", days, force)
            P.cache["QQQ"] = data
            import json
            with open(P.cache_path("QQQ"), "w", encoding="utf-8") as f:
                json.dump(data, f)
            return data

        # 1. 第一次查询，到期范围 30 天
        d1 = run(30)
        durs = {(h[0], h[1]): h[3] for h in ib.hist}
        assert len(ib.hist) == 5, ib.hist                      # 5m、15m、1h、1d、隐含波动率各一次
        assert durs[("1 day", "TRADES")] == "14 M" and durs[("1 day", "OPTION_IMPLIED_VOLATILITY")] == "365 D", durs
        assert all("5 Y" not in h[3] for h in ib.hist)
        first_details = list(ib.details)
        assert set(first_details) == set(EXPS[:4]), first_details   # 只查 30 天内的 4 个到期日
        assert {r[0] for r in d1["rows"]} == set(EXPS[:4])
        print("1. 首次查询：K 线请求", len(ib.hist), "个（", ", ".join(h[0] + " " + h[3] for h in ib.hist), "），到期日 4 个")

        # 2. 范围改成 60 天：只查新增的 2 个到期日；K 线已是最新，不再请求
        ib.hist.clear(); ib.details.clear(); ib.quotes = 0
        d2 = run(60)
        assert set(ib.details) == set(EXPS[4:]), ib.details
        assert ib.hist == [], ib.hist
        assert {r[0] for r in d2["rows"]} == set(EXPS), "合并后应包含全部 6 个到期日"
        print("2. 范围扩到 60 天：只读新增到期日", sorted(set(ib.details)), "，K 线请求 0 个")

        # 3. 页面上把 1 小时 K 线起始日期选到 200 天前：只补更早的那一段
        ib.hist.clear()
        P.load_bars(ib, "QQQ", "1h", (TODAY - timedelta(days=200)).isoformat())
        assert len(ib.hist) == 1 and ib.hist[0][2] != "" and ib.hist[0][0] == "1 hour", ib.hist
        print("3. 1 小时 K 线起始日期改到 200 天前：补读 1 段", ib.hist[0])

        # 4. 选 30 分钟（之前没读过）：只读这一个周期
        ib.hist.clear()
        P.load_bars(ib, "QQQ", "30m", (TODAY - timedelta(days=20)).isoformat())
        assert len(ib.hist) == 1 and ib.hist[0][0] == "30 mins" and ib.hist[0][3] == "21 D", ib.hist
        print("4. 新选 30 分钟周期：只读 1 段", ib.hist[0])

        # 5. 强制重新读取：期权全部重读，K 线只补尾部（过期的周期）
        ib.hist.clear(); ib.details.clear()
        run(60, force=True)
        assert set(ib.details) == set(EXPS)
        print("5. 点“重新读取”：期权全部重读；K 线请求", len(ib.hist), "个（只补过期周期的最新一段）")
        print("全部通过")
    finally:
        shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
