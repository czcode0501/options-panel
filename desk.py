# -*- coding: utf-8 -*-
"""
交易台的计算部分：把看板读到的数据（IB）或者雅虎的数据，整理成一张"现在该看哪里"的面板。

  1. 位置：筹码峰（成交量分布）、前一天/前一周/前一个月的高低点、VWAP、斐波那契、期权 Gamma 墙
  2. 合流打分：离得很近的价位合并成一个区域，来源越多、越重要，分数越高；只显示最强的几个
  3. 方向：15 分钟、1 小时、日线、周线的趋势状态
  4. 风险：日线 ATR、期权推算的预期波动，给出止损和目标的参考

这里只做计算，不连接 IBKR，也不画图。所有价位都只用"现在之前"的数据算出来。
"""
import math
from datetime import date, datetime, timedelta

# ---------------------------------------------------------------- 可以调的参数

VP_DAYS = 20          # 筹码峰用最近多少个交易日的 15 分钟 K 线
VP_BINS = 60          # 筹码峰分多少格
VALUE_AREA = 0.70     # 价值区包含的成交量比例
FIB_BARS = 120        # 斐波那契在最近多少根日 K 线里找最高点和最低点
GEX_DAYS = 45         # Gamma 只统计多少天内到期的期权
RATE = 0.04           # 无风险利率，算 Gamma 用
MAX_DIST_ATR = 4.0    # 离现价超过多少倍日线 ATR 的价位不显示（太远的价位没有参考意义）
TOP_N = 3             # 上下各显示几个最强的价位

# 每种价位的分量。数字越大，代表这种价位越常被市场尊重；合流时把分量加起来
WEIGHTS = {
    "POC": 3, "VAH": 2, "VAL": 2, "HVN": 2,
    "PDH": 2, "PDL": 2, "PDC": 1, "PWH": 2, "PWL": 2, "PMH": 2, "PML": 2,
    "VWAP": 2, "VWAP+2σ": 1, "VWAP-2σ": 1,
    "Fib 38.2%": 2, "Fib 50%": 2, "Fib 61.8%": 2, "Fib 23.6%": 1, "Fib 78.6%": 1,
    "Call 墙": 3, "Put 墙": 3, "Gamma 翻转": 2, "Gamma 大": 1,
    "预期上沿": 1, "预期下沿": 1,
}
GROUP = {   # 价位属于哪一类，用来在页面上配颜色
    "POC": "筹码", "VAH": "筹码", "VAL": "筹码", "HVN": "筹码",
    "PDH": "前高低", "PDL": "前高低", "PDC": "前高低", "PWH": "前高低", "PWL": "前高低", "PMH": "前高低", "PML": "前高低",
    "VWAP": "VWAP", "VWAP+2σ": "VWAP", "VWAP-2σ": "VWAP",
    "Call 墙": "期权", "Put 墙": "期权", "Gamma 翻转": "期权", "Gamma 大": "期权", "预期上沿": "期权", "预期下沿": "期权",
}


# ---------------------------------------------------------------- 小工具

def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def npdf(x):
    return math.exp(-x * x / 2) / math.sqrt(2 * math.pi)


def ema(vals, n):
    out, k, e = [], 2 / (n + 1), None
    for v in vals:
        e = v if e is None else e + k * (v - e)
        out.append(e)
    return out


def day_of(t):
    return t[:10]


def atr(daily, n=14):
    if len(daily) < 2:
        return None
    trs = []
    for i in range(1, len(daily)):
        h, l, pc = daily[i][2], daily[i][3], daily[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    trs = trs[-n:]
    return sum(trs) / len(trs) if trs else None


def rnd(x, p=2):
    return None if x is None else round(x, p)


# ---------------------------------------------------------------- 方向：多周期趋势

def trend_state(bars, name):
    closes = [b[4] for b in bars]
    if len(closes) < 55:
        return {"tf": name, "state": "数据不足", "score": 0}
    e20, e50 = ema(closes, 20), ema(closes, 50)
    c, a, b = closes[-1], e20[-1], e50[-1]
    slope = (e20[-1] - e20[-6]) / e20[-6] if e20[-6] else 0
    if c > a > b and slope > 0:
        st, sc = "多头", 1
    elif c < a < b and slope < 0:
        st, sc = "空头", -1
    elif c > b:
        st, sc = "偏多震荡", 0.5
    elif c < b:
        st, sc = "偏空震荡", -0.5
    else:
        st, sc = "震荡", 0
    return {"tf": name, "state": st, "score": sc, "close": rnd(c), "ema20": rnd(a), "ema50": rnd(b),
            "slope": round(slope * 100, 2)}


def weekly(daily):
    out = []
    for b in daily:
        d = date.fromisoformat(b[0][:10])
        k = d.isocalendar()[:2]
        if out and out[-1][0] == k:
            w = out[-1][1]
            w[2], w[3], w[4], w[5] = max(w[2], b[2]), min(w[3], b[3]), b[4], w[5] + (b[5] or 0)
        else:
            out.append((k, [b[0], b[1], b[2], b[3], b[4], b[5] or 0]))
    return [w for _, w in out]


def monthly(daily):
    out = []
    for b in daily:
        k = b[0][:7]
        if out and out[-1][0] == k:
            w = out[-1][1]
            w[2], w[3], w[4] = max(w[2], b[2]), min(w[3], b[3]), b[4]
        else:
            out.append((k, [b[0], b[1], b[2], b[3], b[4], 0]))
    return [w for _, w in out]


# ---------------------------------------------------------------- 位置：各种价位

def volume_profile(m15, days=VP_DAYS, bins=VP_BINS):
    """用 15 分钟 K 线近似成交量分布：每根 K 线的量平均摊到它的高低点之间，阳线算"上涨量"，阴线算"下跌量"。"""
    dates = sorted({day_of(b[0]) for b in m15})[-days:]
    keep = set(dates)
    bs = [b for b in m15 if day_of(b[0]) in keep and b[5]]
    if not bs:
        return None
    lo, hi = min(b[3] for b in bs), max(b[2] for b in bs)
    if hi <= lo:
        return None
    step = (hi - lo) / bins
    up, dn = [0.0] * bins, [0.0] * bins
    for b in bs:
        i0 = min(int((b[3] - lo) / step), bins - 1)
        i1 = min(int((b[2] - lo) / step), bins - 1)
        share = b[5] / (i1 - i0 + 1)
        tgt = up if b[4] >= b[1] else dn
        for i in range(i0, i1 + 1):
            tgt[i] += share
    tot = [u + d for u, d in zip(up, dn)]
    poc = max(range(bins), key=lambda i: tot[i])
    # 价值区：从 POC 往两边扩，直到包含 70% 的量
    lo_i = hi_i = poc
    acc, need = tot[poc], sum(tot) * VALUE_AREA
    while acc < need and (lo_i > 0 or hi_i < bins - 1):
        a = tot[lo_i - 1] if lo_i > 0 else -1
        b = tot[hi_i + 1] if hi_i < bins - 1 else -1
        if b >= a:
            hi_i += 1
            acc += b
        else:
            lo_i -= 1
            acc += a
    mid = lambda i: lo + (i + 0.5) * step
    # 次要筹码峰：比左右两边都高、而且明显高于平均的格子
    avg = sum(tot) / bins
    hvn = [i for i in range(2, bins - 2)
           if i != poc and tot[i] >= max(tot[i - 2:i + 3]) and tot[i] > 1.3 * avg and abs(i - poc) > 2]
    hvn = sorted(hvn, key=lambda i: -tot[i])[:4]
    return {"days": len(dates), "from": dates[0], "lo": lo, "step": step,
            "bins": [{"p": rnd(mid(i), 4), "up": round(up[i]), "dn": round(dn[i])} for i in range(bins)],
            "poc": mid(poc), "vah": lo + (hi_i + 1) * step, "val": lo + lo_i * step,
            "hvn": [mid(i) for i in hvn]}


def profile_side(prof, lo, hi):
    """某个价格区间里，上涨量和下跌量谁多：粗略看这里是买方主导还是卖方主导。"""
    if not prof:
        return None
    u = d = 0
    for b in prof["bins"]:
        if lo - prof["step"] / 2 <= b["p"] <= hi + prof["step"] / 2:
            u += b["up"]
            d += b["dn"]
    if u + d == 0:
        return None
    return round((u - d) / (u + d), 3)


def prior_levels(daily, last_day):
    """前一天、前一周、前一个月的高低点。如果日 K 线里已经有今天这根（盘中），就往前退一根。"""
    out = []
    hist = [b for b in daily if b[0][:10] < last_day] if last_day else daily[:-1]
    if hist:
        p = hist[-1]
        out += [("PDH", p[2]), ("PDL", p[3]), ("PDC", p[4])]
    cur_week = date.fromisoformat(last_day).isocalendar()[:2] if last_day else None
    wk = [w for w in weekly(daily) if date.fromisoformat(w[0][:10]).isocalendar()[:2] != cur_week]
    if wk:
        out += [("PWH", wk[-1][2]), ("PWL", wk[-1][3])]
    mo = [m for m in monthly(daily) if m[0][:7] != (last_day or "")[:7]]
    if mo:
        out += [("PMH", mo[-1][2]), ("PML", mo[-1][3])]
    return out


def session_vwap(m15):
    """最近一个交易日的 VWAP 和标准差轨道（用 15 分钟 K 线的典型价近似）。"""
    if not m15:
        return None
    d = day_of(m15[-1][0])
    bs = [b for b in m15 if day_of(b[0]) == d]
    pv = v = pv2 = 0.0
    series = []
    for b in bs:
        tp = (b[2] + b[3] + b[4]) / 3
        vol = b[5] or 0
        pv += tp * vol
        pv2 += tp * tp * vol
        v += vol
        if v:
            series.append([b[0], round(pv / v, 4)])
    if not v:
        return None
    vw = pv / v
    sd = math.sqrt(max(pv2 / v - vw * vw, 0))
    return {"date": d, "v": vw, "sd": sd, "series": series}


def fib_levels(daily, n=FIB_BARS):
    seg = daily[-n:]
    if len(seg) < 20:
        return None
    hi_i = max(range(len(seg)), key=lambda i: seg[i][2])
    lo_i = min(range(len(seg)), key=lambda i: seg[i][3])
    H, L = seg[hi_i][2], seg[lo_i][3]
    up = lo_i < hi_i          # 先低后高：上涨后的回撤，从高点往下量
    levels = []
    for r, name in ((0.236, "Fib 23.6%"), (0.382, "Fib 38.2%"), (0.5, "Fib 50%"), (0.618, "Fib 61.8%"), (0.786, "Fib 78.6%")):
        levels.append((name, H - r * (H - L) if up else L + r * (H - L)))
    return {"high": H, "low": L, "high_date": seg[hi_i][0][:10], "low_date": seg[lo_i][0][:10],
            "dir": "上涨后回撤" if up else "下跌后反弹", "levels": levels}


# ---------------------------------------------------------------- 期权：Gamma 墙

def bs_gamma(S, K, T, iv):
    if not (S > 0 and K > 0 and T > 0 and iv and iv > 0):
        return 0.0
    sq = iv * math.sqrt(T)
    d1 = (math.log(S / K) + (RATE + iv * iv / 2) * T) / sq
    return npdf(d1) / (S * sq)


def gamma_exposure(rows, S, today=None, days=GEX_DAYS):
    """
    按行权价算 Gamma 敞口（每涨跌 1%，做市商需要对冲的金额，单位美元）。
    常用的简化假设：做市商卖出 Call、买入 Put，所以 Call 记正、Put 记负。
    这个假设不一定成立，结果只是参考。
    """
    today = today or date.today()
    # 少数合约读不到隐含波动率：用同一到期日其他合约的中位数代替，不然这些持仓会被漏算
    by_exp = {}
    for r in rows:
        if r[7] and 0.01 < r[7] <= 5:
            by_exp.setdefault(r[0], []).append(r[7])
    med = {e: sorted(v)[len(v) // 2] for e, v in by_exp.items()}
    use, ivs = [], []
    for r in rows:
        e, K, right, oi, bid, ask, last, iv = r[:8]
        if not iv or iv <= 0.01 or iv > 5:
            iv = med.get(e)
        if not oi or not iv:
            continue
        d = (date(int(e[:4]), int(e[4:6]), int(e[6:8])) - today).days
        if d < 0 or d > days:
            continue
        T = max(d, 0.3) / 365
        use.append((K, right, oi, iv, T, e, d))
    if not use:
        return None
    vol_by, exp_by, oi_by = {}, {}, {}   # 每个行权价今天的成交张数、按到期日分的持仓、全部持仓
    for r in rows:
        e, K, right = r[0], r[1], r[2]
        d = (date(int(e[:4]), int(e[4:6]), int(e[6:8])) - today).days
        if d < 0 or d > days:
            continue
        v = r[8] if len(r) > 8 else None
        if v:
            vol_by.setdefault(K, [0, 0])[0 if right == "C" else 1] += v
        if r[3]:
            exp_by.setdefault((K, right), {}).setdefault(e, 0)
            exp_by[(K, right)][e] += r[3]
            oi_by.setdefault(K, [0, 0])[0 if right == "C" else 1] += r[3]
    by = {}
    for K, right, oi, iv, T, e, d in use:
        g = bs_gamma(S, K, T, iv) * oi * 100 * S * S * 0.01
        c = by.setdefault(K, [0.0, 0.0, 0, 0])
        if right == "C":
            c[0] += g
            c[2] += oi
        else:
            c[1] -= g
            c[3] += oi
    strikes = sorted(by)
    total = sum(v[0] + v[1] for v in by.values())

    def total_at(x):
        s = 0.0
        for K, right, oi, iv, T, e, d in use:
            g = bs_gamma(x, K, T, iv) * oi * 100 * x * x * 0.01
            s += g if right == "C" else -g
        return s

    # Gamma 翻转点：假设股价变到不同位置，总 Gamma 由正变负的那个价格（离现价最近的一个）
    span = 0.15
    ivs = sorted(u[3] for u in use)
    if ivs:
        span = min(max(0.15, 3 * ivs[len(ivs) // 2] / math.sqrt(252) * 3), 0.4)   # 高波动的股票看得更宽
    flip, grid = None, [S * (1 - span + span / 30 * i) for i in range(61)]
    vals = [total_at(x) for x in grid]
    best = None
    for i in range(1, len(grid)):
        if vals[i - 1] == 0 or (vals[i - 1] > 0) != (vals[i] > 0):
            x = grid[i - 1] + (grid[i] - grid[i - 1]) * (vals[i - 1] / (vals[i - 1] - vals[i]) if vals[i - 1] != vals[i] else 0)
            if best is None or abs(x - S) < abs(best - S):
                best = x
    flip = best
    # Call 墙看现价上方 Call 的 Gamma 最大的行权价，Put 墙看现价下方 Put 的 Gamma 最大的行权价
    above = [k for k in strikes if k >= S] or strikes
    below = [k for k in strikes if k <= S] or strikes
    call_wall = max(above, key=lambda k: by[k][0])
    put_wall = min(below, key=lambda k: by[k][1])
    net = sorted(strikes, key=lambda k: -abs(by[k][0] + by[k][1]))
    big = [k for k in net if k not in (call_wall, put_wall)][:4]

    # 预期波动：最近一个到期日（今天收盘前算今天）平值的隐含波动率
    em = None
    exps = sorted({(u[5], u[6]) for u in use}, key=lambda x: x[1])
    for e, d in exps:
        atm = [u for u in use if u[5] == e]
        if not atm:
            continue
        k0 = min({u[0] for u in atm}, key=lambda k: abs(k - S))
        iv0 = [u[3] for u in atm if u[0] == k0]
        iv0 = sum(iv0) / len(iv0)
        em = {"expiry": e, "dte": d, "iv": iv0, "day": S * iv0 / math.sqrt(252),
              "to_exp": S * iv0 * math.sqrt(max(d, 1) / 365), "straddle": None}
        # 有买卖价时，用平值跨式的中间价核对一下（跨式价格约等于到期前的预期波动）
        mids = []
        for r in rows:
            if r[0] == e and r[1] == k0 and r[4] is not None and r[5] is not None and r[5] >= r[4] > 0:
                mids.append((r[4] + r[5]) / 2)
        if len(mids) == 2:
            em["straddle"] = sum(mids)
        break
    if flip is not None:
        regime = "正 Gamma" if S > flip else "负 Gamma"
    else:
        regime = "正 Gamma" if total > 0 else "负 Gamma"
    return {"total": total, "flip": flip, "call_wall": call_wall, "put_wall": put_wall, "big": big,
            "regime": regime, "span": span,
            "strikes": [{"k": k, "call": round(by[k][0]), "put": round(by[k][1]),
                         "coi": oi_by.get(k, [0, 0])[0], "poi": oi_by.get(k, [0, 0])[1],
                         "cvol": vol_by.get(k, [0, 0])[0], "pvol": vol_by.get(k, [0, 0])[1]}
                        for k in strikes],
            "exp_by": {f"{k}|{r}": dict(sorted(v.items(), key=lambda x: -x[1])[:3]) for (k, r), v in exp_by.items()},
            "tot_coi": sum(v[0] for v in oi_by.values()), "tot_poi": sum(v[1] for v in oi_by.values()),
            "em": em, "n": len(use), "max_dte": max(u[6] for u in use)}


def premium_today(rows):
    """今天成交的期权金额，Call 和 Put 分开（不区分主动买还是主动卖）。"""
    c = p = 0.0
    for r in rows:
        vol, bid, ask, last = r[8] if len(r) > 8 else None, r[4], r[5], r[6]
        if not vol:
            continue
        px = (bid + ask) / 2 if bid is not None and ask is not None and ask >= bid else last
        if not px:
            continue
        if r[2] == "C":
            c += vol * px * 100
        else:
            p += vol * px * 100
    return {"call": round(c), "put": round(p)}


# ---------------------------------------------------------------- 合流打分

def confluence(cands, S, a):
    """离得很近的价位合并成一个区域，分量相加；然后上下各取最强的几个。"""
    tol = max(0.15 * a, S * 0.002) if a else S * 0.004
    cands = sorted([c for c in cands if c["p"] and c["p"] > 0], key=lambda c: c["p"])
    zones, cur = [], []
    for c in cands:
        if cur and c["p"] - cur[0]["p"] > tol:
            zones.append(cur)
            cur = []
        cur.append(c)
    if cur:
        zones.append(cur)
    out = []
    for z in zones:
        w = sum(c["w"] for c in z)
        p = sum(c["p"] * c["w"] for c in z) / w
        groups = {GROUP.get(c["name"], "斐波那契") for c in z}
        score = w + (len(groups) - 1) * 1.5          # 不同种类的方法指向同一个地方，额外加分
        out.append({"p": round(p, 2), "lo": round(z[0]["p"], 2), "hi": round(z[-1]["p"], 2), "score": round(score, 1),
                    "tags": [c["name"] for c in z], "groups": sorted(groups),
                    "dist": round((p - S) / S * 100, 2), "atr": round((p - S) / a, 2) if a else None})
    near = [z for z in out if not a or abs(z["p"] - S) <= MAX_DIST_ATR * a]
    sup = sorted([z for z in near if z["p"] < S], key=lambda z: -z["score"])[:TOP_N]
    res = sorted([z for z in near if z["p"] > S], key=lambda z: -z["score"])[:TOP_N]
    return sorted(sup, key=lambda z: -z["p"]), sorted(res, key=lambda z: z["p"]), out



# ---------------------------------------------------------------- 价位说明：为什么这里重要、量有多少

def fmt_n(x):
    x = float(x or 0)
    a = abs(x)
    if a >= 1e9:
        return f"{x / 1e9:.2f}B"
    if a >= 1e6:
        return f"{x / 1e6:.1f}M"
    if a >= 1e4:
        return f"{x / 1e3:.0f}K"
    return f"{x:,.0f}"


def band_volume(prof, lo, hi):
    if not prof:
        return 0, 0
    u = d = 0
    for b in prof["bins"]:
        if lo - prof["step"] / 2 <= b["p"] <= hi + prof["step"] / 2:
            u += b["up"]
            d += b["dn"]
    return u, d


def strike_info(gex, K, S, kind):
    """期权价位的详细说明：持仓、成交、Gamma、做市商对冲量。"""
    st = next((x for x in gex["strikes"] if x["k"] == K), None)
    if not st:
        return None
    exp = lambda right: "、".join(f"{e[4:6]}/{e[6:8]} 到期 {fmt_n(n)} 张"
                                  for e, n in (gex["exp_by"].get(f"{K}|{right}") or {}).items())
    put_share = st["poi"] / gex["tot_poi"] * 100 if gex["tot_poi"] else 0
    call_share = st["coi"] / gex["tot_coi"] * 100 if gex["tot_coi"] else 0
    sh_put, sh_call = -st["put"] / S, st["call"] / S
    lines = [
        f"Put 持仓 {fmt_n(st['poi'])} 张（相当于 {fmt_n(st['poi'] * 100)} 股，占 {GEX_DAYS} 天内全部 Put 持仓的 {put_share:.1f}%）"
        + (f"：{exp('P')}" if exp("P") else ""),
        f"Call 持仓 {fmt_n(st['coi'])} 张（占全部 Call 持仓的 {call_share:.1f}%）" + (f"：{exp('C')}" if exp("C") else ""),
        f"今天成交：Put {fmt_n(st['pvol'])} 张，Call {fmt_n(st['cvol'])} 张",
        f"Gamma 敞口：Put 每 1% 约 ${fmt_n(-st['put'])}（约 {fmt_n(sh_put)} 股），Call 每 1% 约 ${fmt_n(st['call'])}（约 {fmt_n(sh_call)} 股）",
    ]
    if kind == "Put 墙":
        why = (f"为什么是 Put 墙：现价下方，{K:g} 这个行权价的 Put Gamma 最大。"
               f"很多人在这里买了下跌保护，卖 Put 的人在这里愿意接股票，所以价格跌到附近时常常先出现承接。"
               f"但按常用假设（客户买 Put、做市商是卖方），跌破以后做市商每再跌 1% 要卖出约 {fmt_n(sh_put)} 股来对冲，"
               f"下跌会加快。先看承接，破了就快。")
    elif kind == "Call 墙":
        why = (f"为什么是 Call 墙：现价上方，{K:g} 这个行权价的 Call Gamma 最大。"
               f"卖 Call 的人（比如持股备兑）会在这里压价，价格到了附近常常被挡住。"
               f"如果放量突破，做市商每再涨 1% 要买入约 {fmt_n(sh_call)} 股来对冲，上涨会加快。")
    else:
        net = st["call"] + st["put"]
        why = (f"为什么重要：{K:g} 是附近 Gamma 最集中的行权价之一（净 {'+' if net > 0 else '-'}${fmt_n(abs(net))} 每 1%）。"
               + ("净值为正：价格靠近时，对冲会让价格被'吸住'、波动变小。" if net > 0 else
                  "净值为负：价格靠近时，对冲会放大波动。"))
    return [why] + lines


def level_info(name, p, ctx):
    """每种价位的来源说明。ctx 里放着计算这些价位用到的数据。"""
    prof, gex, S = ctx.get("prof"), ctx.get("gex"), ctx["S"]
    if name in ("POC", "VAH", "VAL", "HVN") and prof:
        u, d = band_volume(prof, p - prof["step"] / 2, p + prof["step"] / 2)
        tot = u + d
        head = {"POC": "最大筹码峰：这段时间成交最多的价位",
                "VAH": "价值区上沿：70% 的成交在 VAL 和 VAH 之间，这是上沿",
                "VAL": "价值区下沿：70% 的成交在 VAL 和 VAH 之间，这是下沿",
                "HVN": "次要筹码峰：成交明显比两边多的价位"}[name]
        return [head + f"（最近 {prof['days']} 个交易日）",
                f"在 {p - prof['step'] / 2:.2f}–{p + prof['step'] / 2:.2f} 成交约 {fmt_n(tot)} 股："
                f"上涨K线 {u / tot * 100 if tot else 0:.0f}%，下跌K线 {d / tot * 100 if tot else 0:.0f}%"]
    if name in ("Call 墙", "Put 墙", "Gamma 大") and gex:
        return strike_info(gex, p, S, name)
    if name == "Gamma 翻转":
        return ["Gamma 翻转：假设股价移动到这里，做市商的总 Gamma 由正变负。",
                "价格在它上方（正 Gamma）时，对冲是'涨了卖、跌了买'，波动被压缩；跌到它下方（负 Gamma）时，对冲变成'跌了卖、涨了买'，波动放大，容易出现急跌急涨。"]
    texts = {
        "PDH": "前一个交易日的最高价", "PDL": "前一个交易日的最低价", "PDC": "前一个交易日的收盘价",
        "PWH": "上一周的最高价", "PWL": "上一周的最低价", "PMH": "上个月的最高价", "PML": "上个月的最低价",
        "VWAP": "今天的成交量加权平均价：今天所有成交的平均成本，日内多空的分界线",
        "VWAP+2σ": "VWAP 上方 2 倍标准差：日内涨得比较多的位置，容易回落",
        "VWAP-2σ": "VWAP 下方 2 倍标准差：日内跌得比较多的位置，容易反弹",
    }
    if name in texts:
        return [texts[name]]
    if name.startswith("Fib") and ctx.get("fib"):
        f = ctx["fib"]
        return [f"斐波那契 {name[4:]}：{f['low_date']} 的低点 {f['low']:.2f} 到 {f['high_date']} 的高点 {f['high']:.2f}（{f['dir']}）"]
    if name in ("预期上沿", "预期下沿") and ctx.get("session"):
        se = ctx["session"]
        return [f"期权推算的今天波动范围（约 68% 的概率不超出）：从今天开盘价 {se['open']:.2f} 起 ±{se['em']:.2f}，"
                f"隐含波动率 {se['iv'] * 100:.0f}%（{se['expiry'][4:6]}/{se['expiry'][6:8]} 到期的平值期权）"]
    return None


# ---------------------------------------------------------------- 拐点：价格到了关键区以后的反应

def rsi(closes, n=14):
    out, g, l = [None] * len(closes), 0.0, 0.0
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        up, dn = max(ch, 0), max(-ch, 0)
        if i <= n:
            g += up / n
            l += dn / n
            if i == n:
                out[i] = 100 - 100 / (1 + g / l) if l else 100
        else:
            g = (g * (n - 1) + up) / n
            l = (l * (n - 1) + dn) / n
            out[i] = 100 - 100 / (1 + g / l) if l else 100
    return out


def turning_points(bars, zones, a, sessions=2):
    """
    在最近两个交易日的 K 线上找拐点信号：
      拒绝：碰到支撑区留下长下影线、收回区域上方（看涨）；碰到阻力区留下长上影线（看跌）
      收回：跌破支撑区后一到三根 K 线内重新站回（看涨）；突破阻力区后又跌回（看跌）
    再看有没有放量、有没有 RSI 背离，每多一项加一分。
    """
    if not bars or not zones or not a:
        return []
    days = sorted({day_of(b[0]) for b in bars})[-sessions:]
    start = next(i for i, b in enumerate(bars) if day_of(b[0]) >= days[0])
    closes = [b[4] for b in bars]
    rs = rsi(closes)
    # 同时段量比：和过去 10 天同一时刻的平均成交量比（开盘第一根本来就大，不能和前面的 K 线比）
    slot = {}
    for b in bars:
        slot.setdefault(b[0][11:16], []).append((day_of(b[0]), b[5] or 0))
    out = []
    for i in range(max(start, 20), len(bars)):
        t, o, h, l, c, v = bars[i][:6]
        rng = h - l
        if rng <= 0:
            continue
        hist = [x for d_, x in slot.get(t[11:16], []) if d_ < day_of(t)][-10:]
        avgv = sum(hist) / len(hist) if len(hist) >= 3 else 0
        loud = avgv > 0 and (v or 0) >= 1.8 * avgv
        for z in zones:
            tol = max(0.05 * a, z["p"] * 0.001)
            kind = None
            prev6 = bars[max(0, i - 6):i]
            # 只看"从外面来到区域"的那一次：前 6 根 K 线都还在区域外面
            fresh_sup = prev6 and min(b[3] for b in prev6) > z["hi"] + tol
            fresh_res = prev6 and max(b[2] for b in prev6) < z["lo"] - tol
            if z["kind"] == "sup" and not fresh_sup and not any(bars[j][4] < z["lo"] for j in range(max(start, i - 3), i)):
                continue
            if z["kind"] == "res" and not fresh_res and not any(bars[j][4] > z["hi"] for j in range(max(start, i - 3), i)):
                continue
            if z["kind"] == "sup":
                wick = min(o, c) - l
                if l <= z["hi"] + tol and c > z["p"] and wick >= 0.5 * rng and c >= l + 0.6 * rng:
                    kind = ("bull", "支撑拒绝", "碰到支撑区留下长下影线，收在区域上方")
                elif c > z["hi"] and any(bars[j][4] < z["lo"] for j in range(max(start, i - 3), i)):
                    kind = ("bull", "跌破收回", "跌破支撑区后又重新站回")
            else:
                wick = h - max(o, c)
                if h >= z["lo"] - tol and c < z["p"] and wick >= 0.5 * rng and c <= h - 0.6 * rng:
                    kind = ("bear", "阻力拒绝", "碰到阻力区留下长上影线，收在区域下方")
                elif c < z["lo"] and any(bars[j][4] > z["hi"] for j in range(max(start, i - 3), i)):
                    kind = ("bear", "突破跌回", "突破阻力区后又跌回")
            if not kind:
                continue
            side, name, desc = kind
            why = [desc]
            score = 1
            if loud:
                score += 1
                why.append(f"放量：成交量是过去 10 天同一时刻平均的 {v / avgv:.1f} 倍")
            # RSI 背离：和前面 30 根里最近一次同方向的极值比较
            if rs[i] is not None:
                seg = range(max(start - 30, i - 30), i - 3)
                if side == "bull":
                    prev = min(seg, key=lambda j: bars[j][3], default=None)
                    if prev is not None and rs[prev] is not None and l < bars[prev][3] and rs[i] > rs[prev] + 2:
                        score += 1
                        why.append(f"RSI 底背离：价格创新低，RSI 没有（{rs[prev]:.0f} → {rs[i]:.0f}）")
                else:
                    prev = max(seg, key=lambda j: bars[j][2], default=None)
                    if prev is not None and rs[prev] is not None and h > bars[prev][2] and rs[i] < rs[prev] - 2:
                        score += 1
                        why.append(f"RSI 顶背离：价格创新高，RSI 没有（{rs[prev]:.0f} → {rs[i]:.0f}）")
            out.append({"t": t, "i": i, "side": side, "name": name, "zone": z["p"], "zone_tags": z["tags"],
                        "price": round(c, 2), "score": score, "why": why})
            break
    # 同一个区域、同一个方向，相邻几根 K 线只保留第一个
    res, last = [], {}
    for sgl in out:
        key = (sgl["zone"], sgl["side"])
        if key in last and sgl["i"] - last[key] <= 3:
            continue
        last[key] = sgl["i"]
        res.append(sgl)
    return res


# ---------------------------------------------------------------- 汇总

def analyze(data):
    bars = data.get("bars", {})
    m5, m15, h1, d1 = bars.get("5m") or [], bars.get("15m") or [], bars.get("1h") or [], bars.get("1d") or []
    S = data.get("price") or (m5[-1][4] if m5 else m15[-1][4] if m15 else d1[-1][4])
    intra = m5 or m15
    last_day = day_of(intra[-1][0]) if intra else (d1[-1][0][:10] if d1 else None)
    a = atr([b for b in d1 if b[0][:10] < (last_day or "9")] or d1)

    trend = [trend_state(m15, "15 分钟"), trend_state(h1, "1 小时"), trend_state(d1, "日线"),
             trend_state(weekly(d1), "周线")]
    score = sum(t["score"] * w for t, w in zip(trend, (0.5, 1, 1.5, 1.5)))
    if m5:     # 5 分钟只显示，不计入总分（太短，噪音大）
        t5 = trend_state(m5, "5 分钟")
        t5["note"] = "不计分"
        trend = [t5] + trend
    if score >= 2:
        bias = "偏多：只做回踩支撑的多单"
    elif score <= -2:
        bias = "偏空：只做反弹到阻力的空单"
    else:
        bias = "方向不明：等突破或在区间两端做"

    cands = []
    add = lambda name, p: cands.append({"name": name, "p": p, "w": WEIGHTS.get(name, 1)})
    prof = volume_profile(m15)
    if prof:
        add("POC", prof["poc"])
        add("VAH", prof["vah"])
        add("VAL", prof["val"])
        for p in prof["hvn"]:
            add("HVN", p)
    for name, p in prior_levels(d1, last_day):
        add(name, p)
    vw = session_vwap(m5 or m15)      # 有 5 分钟 K 线时用它算 VWAP，更准
    if vw:
        add("VWAP", vw["v"])
        if vw["sd"]:
            add("VWAP+2σ", vw["v"] + 2 * vw["sd"])
            add("VWAP-2σ", vw["v"] - 2 * vw["sd"])
    fib = fib_levels(d1)
    if fib:
        for name, p in fib["levels"]:
            add(name, p)
    gex = gamma_exposure(data.get("rows") or [], S)
    if gex:
        add("Call 墙", gex["call_wall"])
        add("Put 墙", gex["put_wall"])
        if gex["flip"]:
            add("Gamma 翻转", gex["flip"])
        for k in gex["big"]:
            add("Gamma 大", k)
    # 今天的预期波动：从今天开盘价起 ± 一天的一倍标准差（画成椭圆）
    session = None
    if gex and gex["em"] and intra:
        today_bars = [b for b in intra if day_of(b[0]) == last_day]
        op = today_bars[0][1] if today_bars else S
        em = gex["em"]["day"]
        session = {"date": last_day, "open": op, "em": em, "hi": op + em, "lo": op - em,
                   "hi2": op + 2 * em, "lo2": op - 2 * em, "iv": gex["em"]["iv"], "expiry": gex["em"]["expiry"],
                   "start": today_bars[0][0] if today_bars else None}
        add("预期上沿", session["hi"])
        add("预期下沿", session["lo"])
    sup, res, zones = confluence(cands, S, a)
    ctx = {"prof": prof, "gex": gex, "S": S, "fib": fib, "session": session}
    for z in sup + res:
        z["side"] = profile_side(prof, z["lo"], z["hi"])
        u, d = band_volume(prof, z["lo"], z["hi"])
        z["vol_up"], z["vol_dn"] = round(u), round(d)
        det, seen = [], set()
        for c in cands:
            if c["name"] in z["tags"] and z["lo"] - 1e-9 <= c["p"] <= z["hi"] + 1e-9 and (c["name"], round(c["p"], 2)) not in seen:
                seen.add((c["name"], round(c["p"], 2)))
                info = level_info(c["name"], c["p"], ctx)
                if info:
                    det.append({"name": c["name"], "p": round(c["p"], 2), "lines": info})
        z["details"] = det
    # 拐点：在 5 分钟和 15 分钟 K 线上，看价格碰到这些区域以后的反应
    zl = [dict(z, kind="sup") for z in sup] + [dict(z, kind="res") for z in res]
    for z in zl:
        z.pop("details", None)
    signals = {"5m": turning_points(m5, zl, a), "15m": turning_points(m15, zl, a)}

    plan = None
    if a:
        s1 = sup[0] if sup else None
        r1 = res[0] if res else None
        # 目标：进场后反方向第一个离得够远（至少半个 ATR）的强价位；没有就用 1 倍 ATR
        if score >= 2 and s1:
            stop = s1["lo"] - 0.3 * a
            far = [z for z in res if z["p"] - s1["p"] >= 0.5 * a]
            tgt = far[0]["p"] if far else s1["p"] + a
            plan = {"side": "多", "entry": s1["p"], "stop": stop, "target": tgt,
                    "rr": (tgt - s1["p"]) / (s1["p"] - stop) if s1["p"] > stop else None,
                    "text": "等价格回到支撑区，出现承接（下影线、放量收回）再做多"}
        elif score <= -2 and r1:
            stop = r1["hi"] + 0.3 * a
            far = [z for z in sup if r1["p"] - z["p"] >= 0.5 * a]
            tgt = far[0]["p"] if far else r1["p"] - a
            plan = {"side": "空", "entry": r1["p"], "stop": stop, "target": tgt,
                    "rr": (r1["p"] - tgt) / (stop - r1["p"]) if stop > r1["p"] else None,
                    "text": "等价格反弹到阻力区，出现抛压（上影线、放量回落）再做空"}
        elif s1 and r1:
            plan = {"side": "区间", "entry": None, "stop": None, "target": None, "rr": None,
                    "lo": s1["p"], "hi": r1["p"],
                    "text": "方向不明，价格在支撑和阻力之间。等一边放量突破再跟，或者只在两端做反向"}
        for k in ("entry", "stop", "target", "rr", "lo", "hi"):
            if plan and plan.get(k) is not None:
                plan[k] = round(plan[k], 2)

    gex_out = None
    if gex:
        lo_k, hi_k = S * 0.8, S * 1.2
        gex_out = dict(gex, strikes=[s for s in gex["strikes"] if lo_k <= s["k"] <= hi_k],
                       flip=rnd(gex["flip"]), total=round(gex["total"]),
                       em=None if not gex["em"] else {k: (rnd(v, 4) if isinstance(v, float) else v)
                                                       for k, v in gex["em"].items()})

    return {
        "symbol": data.get("symbol"), "price": rnd(S), "generated": data.get("generated"),
        "source": data.get("source", "ib"), "atr": rnd(a), "last_day": last_day,
        "trend": trend, "trend_score": round(score, 2), "bias": bias,
        "gex": gex_out, "premium": premium_today(data.get("rows") or []),
        "profile": None if not prof else {k: prof[k] for k in ("days", "from", "bins", "step")} | {
            "poc": rnd(prof["poc"]), "vah": rnd(prof["vah"]), "val": rnd(prof["val"]),
            "hvn": [rnd(p) for p in prof["hvn"]]},
        "vwap": None if not vw else {"v": rnd(vw["v"]), "sd": rnd(vw["sd"]), "date": vw["date"], "series": vw["series"]},
        "fib": None if not fib else dict(fib, levels=[[n, rnd(p)] for n, p in fib["levels"]]),
        "support": sup, "resistance": res, "candidates": [dict(c, p=rnd(c["p"])) for c in cands],
        "session": None if not session else {k: (rnd(v, 4) if isinstance(v, float) else v) for k, v in session.items()},
        "signals": signals,
        "plan": plan,
        "bars": {k: bars.get(k) or [] for k in ("5m", "15m", "1h", "1d")},
        "notice": data.get("notice", ""),
    }


# ---------------------------------------------------------------- 雅虎数据（不连接 IBKR 时用）

def yahoo_fetch(symbol, days=45, max_expiries=10):
    """从雅虎读取 K 线和期权链，整理成和看板一样的格式。雅虎的数据有延迟，持仓量每天更新一次。"""
    import yfinance as yf
    tk = yf.Ticker(symbol)

    def conv(df, fmt):
        out = []
        if df is None or df.empty:
            return out
        try:
            df = df.tz_convert("America/New_York")
        except Exception:
            pass
        for t, r in df.iterrows():
            if any(math.isnan(r[c]) for c in ("Open", "High", "Low", "Close")):
                continue
            out.append([t.strftime(fmt), float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"]),
                        float(r["Volume"] or 0)])
        return out

    m5 = conv(tk.history(period="60d", interval="5m"), "%Y-%m-%d %H:%M")
    m15 = conv(tk.history(period="60d", interval="15m"), "%Y-%m-%d %H:%M")
    h1 = conv(tk.history(period="1y", interval="1h"), "%Y-%m-%d %H:%M")
    d1 = conv(tk.history(period="5y", interval="1d"), "%Y-%m-%d")
    if not d1:
        raise RuntimeError("雅虎没有 " + symbol + " 的数据，请检查代码")
    price = m5[-1][4] if m5 else m15[-1][4] if m15 else d1[-1][4]
    rows = []
    today = date.today()
    for e in (tk.options or [])[:max_expiries]:
        d = (date.fromisoformat(e) - today).days
        if d < 0 or d > days:
            continue
        ch = tk.option_chain(e)
        for right, df in (("C", ch.calls), ("P", ch.puts)):
            for _, r in df.iterrows():
                f = lambda x: None if x is None or (isinstance(x, float) and math.isnan(x)) or x < 0 else float(x)
                rows.append([e.replace("-", ""), float(r["strike"]), right, f(r.get("openInterest")),
                             f(r.get("bid")), f(r.get("ask")), f(r.get("lastPrice")),
                             f(r.get("impliedVolatility")), f(r.get("volume"))])
    return {"v": 4, "symbol": symbol, "price": price, "source": "yahoo",
            "generated": datetime.now().isoformat(timespec="minutes"), "max_days": days,
            "bars": {"5m": m5, "15m": m15, "1h": h1, "1d": d1}, "vol": [], "rows": rows}
