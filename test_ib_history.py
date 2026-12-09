# -*- coding: utf-8 -*-
"""不连 IBKR，用假数据检查 ib_history 的“只补缺口”和限速。运行：python test_ib_history.py"""
import os, tempfile, shutil
from datetime import date, datetime, timedelta
from types import SimpleNamespace
import ib_history as H

TODAY = date(2026, 12, 8)


class FakeIB:
    """按请求的结束时间和天数，返回这段时间里的工作日日线；记下每次请求。"""
    def __init__(self):
        self.calls = []

    def reqHistoricalData(self, c, endDateTime, durationStr, barSizeSetting="", whatToShow="", useRTH=True, timeout=0):
        self.calls.append((str(endDateTime)[:10], durationStr))
        n, unit = durationStr.split()
        days = int(n) * (365 if unit == "Y" else 1)
        end = endDateTime.date() if endDateTime else TODAY + timedelta(days=1)
        end = min(end, TODAY + timedelta(days=1))
        out, d = [], end - timedelta(days=days)
        while d < end:
            if d.weekday() < 5:
                out.append(SimpleNamespace(date=d, open=1, high=2, low=0.5, close=1.5, volume=100))
            d += timedelta(days=1)
        return out


def to_row(b):
    return [str(b.date)[:16], b.open, b.high, b.low, b.close, b.volume]


def main():
    folder = tempfile.mkdtemp()
    try:
        ib = FakeIB()
        pacer = H.Pacer(sleeper=lambda s: None)
        t0 = 1_000_000.0

        # 1. 第一次：只读选的 30 天
        rows, _ = H.ensure(ib, None, folder, "QQQ", "1d", (TODAY - timedelta(days=30)).isoformat(), pacer, to_row,
                           now_ts=t0, today=TODAY)
        assert len(ib.calls) == 1 and ib.calls[0] == ("", "31 D"), ib.calls
        assert rows[0][0] >= (TODAY - timedelta(days=30)).isoformat()

        # 2. 马上再查同样范围：本地都有，也没过期，一个请求都不发
        H.ensure(ib, None, folder, "QQQ", "1d", (TODAY - timedelta(days=30)).isoformat(), pacer, to_row,
                 now_ts=t0 + 60, today=TODAY)
        assert len(ib.calls) == 1, ib.calls

        # 3. 范围从 30 天扩到 60 天：只读更早的那一段，不读已有的
        rows, _ = H.ensure(ib, None, folder, "QQQ", "1d", (TODAY - timedelta(days=60)).isoformat(), pacer, to_row,
                           now_ts=t0 + 120, today=TODAY)
        assert len(ib.calls) == 2, ib.calls
        end, dur = ib.calls[1]
        assert end != "" and int(dur.split()[0]) <= 32, ib.calls[1]
        dates = [r[0] for r in rows]
        assert dates == sorted(set(dates)), "合并后不能有重复或乱序"
        assert dates[0] <= (TODAY - timedelta(days=58)).isoformat()

        # 4. 范围缩小：不发请求
        H.ensure(ib, None, folder, "QQQ", "1d", (TODAY - timedelta(days=10)).isoformat(), pacer, to_row,
                 now_ts=t0 + 180, today=TODAY)
        assert len(ib.calls) == 2

        # 5. 过了过期时间：只读最后一天到现在的尾巴
        H.ensure(ib, None, folder, "QQQ", "1d", (TODAY - timedelta(days=10)).isoformat(), pacer, to_row,
                 now_ts=t0 + 4000, today=TODAY)
        assert len(ib.calls) == 3 and ib.calls[2][0] == "" and int(ib.calls[2][1].split()[0]) <= 3, ib.calls

        # 6. 5 分钟 K 线超过 60 天上限：截短并提示
        rows, note = H.ensure(ib, None, folder, "QQQ", "5m", "2020-01-01", pacer, to_row, now_ts=t0, today=TODAY)
        assert note and ib.calls[-1][1] == "61 D", (note, ib.calls[-1])

        # 7. 一年以上按月，十年以上按年
        assert H.duration_str(400) == "14 M" and H.duration_str(365) == "365 D" and H.duration_str(7300) == "20 Y"

        # 8. 限速：10 分钟内最多 50 个，同一请求 15 秒内不重复
        clock = [0.0]
        p = H.Pacer(clock=lambda: clock[0], sleeper=lambda s: clock.__setitem__(0, clock[0] + s))
        for i in range(50):
            p.wait(("A", i))
        assert clock[0] < 30
        p.wait(("A", 99))
        assert clock[0] >= 600, clock[0]
        t = clock[0]
        p.wait(("same",))
        p.wait(("same",))
        assert clock[0] - t >= 15

        # 9. 长请求超时：自动拆成每段不超过 180 天，从近往远补齐
        class SlowIB(FakeIB):
            def reqHistoricalData(self, c, endDateTime, durationStr, **kw):
                n, unit = durationStr.split()
                if unit != "D" or int(n) > 180:
                    self.calls.append(("timeout", durationStr))
                    raise TimeoutError()
                return FakeIB.reqHistoricalData(self, c, endDateTime, durationStr, **kw)
        slow = SlowIB()
        rows, _ = H.ensure(slow, None, folder, "SNDK", "1d", (TODAY - timedelta(days=400)).isoformat(), pacer, to_row,
                           now_ts=t0, today=TODAY)
        assert slow.calls[0][0] == "timeout" and len(slow.calls) >= 4, slow.calls
        dates = [r[0] for r in rows]
        assert dates == sorted(set(dates)) and dates[0] <= (TODAY - timedelta(days=395)).isoformat(), dates[:3]
        print("   长请求超时后分段读取：", slow.calls)

        print("全部通过：首次只读所选范围；扩大范围只补更早一段；缩小不请求；过期只补尾部；超限截短；限速生效")
    finally:
        shutil.rmtree(folder)


if __name__ == "__main__":
    main()
