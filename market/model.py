# -*- coding: utf-8 -*-
"""
量化风险模型。

输入：成分股日线（收盘价、成交量）和若干指数 / ETF 的日线。
输出：
  - 未来 20 个交易日标普 500 回撤 ≥ 5% 的概率（条件概率，不是对明天涨跌的预测）
  - 同样状态下历史 20 日收益的 10% / 50% / 90% 分位
  - 风险分（0–100）和 6 组因子各自的风险分
  - 模型可信度：滚动（walk-forward）预测的校准表和 Brier 分数，和“永远猜历史平均”比较
  - 四个问题（下跌该不该怕 / 是不是拉高出货 / 离底部多远 / 风险分）的结论和依据

所有计算只用“当天及以前”的数据：分位用过去 5 年滚动窗口，概率只用标签已经确定的历史。
"""
import math
import numpy as np
import pandas as pd

HORIZON = 20          # 看未来多少个交易日
DD_EVENT = -0.05      # 回撤多少算“出事”
PCT_WINDOW = 1260     # 因子分位用过去多少个交易日（约 5 年）
MIN_PCT = 250         # 至少有多少天历史才算分位
BINS = 10             # 综合分分成几档
PRIOR_K = 20          # 每档样本少时向历史平均收缩的强度
WARMUP = 500          # 至少积累多少个有标签的日子才开始给概率

# 因子：名字 -> (组, 中文名, 数值越高越危险吗)
FACTORS = {
    "trend_dist":   ("趋势", "标普 500 距 200 日线", False),
    "trend_slope":  ("趋势", "50 日线 20 日斜率", False),
    "above50":      ("宽度", "成分股站上 50 日线的比例", False),
    "above200":     ("宽度", "成分股站上 200 日线的比例", False),
    "nhnl":         ("宽度", "52 周新高减新低（占成分股）", False),
    "rsp_spy":      ("宽度", "等权 RSP 相对 SPY（20 日）", False),
    "hyg_lqd":      ("信用与流动性", "高收益债相对投资级债（20 日）", False),
    "tnx_chg":      ("信用与流动性", "10 年期国债收益率 20 日变化", True),
    "dxy_chg":      ("信用与流动性", "美元指数 20 日变化", True),
    "vix":          ("波动", "VIX", True),
    "vix_ratio":    ("波动", "VIX ÷ VIX3M", True),
    "rv20":         ("波动", "标普 500 20 日实际波动率", True),
    "dist_days":    ("量能", "近 25 日派发日天数", True),
    "upvol":        ("量能", "上涨日的上涨量占比（近 30 日）", False),
    "iwm_spy":      ("风险偏好", "小盘 IWM 相对 SPY（20 日）", False),
    "smh_spy":      ("风险偏好", "半导体 SMH 相对 SPY（20 日）", False),
}
GROUPS = ["趋势", "宽度", "信用与流动性", "波动", "量能", "风险偏好"]


def _rel(a, b, n=20):
    return (a / a.shift(n)) - (b / b.shift(n))


def compute_factors(close, volume, mk):
    """close / volume：日期 × 成分股；mk：{代码: 收盘价序列}（指数和 ETF，SPY 还要成交量 mk['SPY_vol']）。
    返回 (因子表, 辅助序列表)。"""
    idx = close.index
    spx = mk["^GSPC"].reindex(idx).ffill()
    f, aux = pd.DataFrame(index=idx), pd.DataFrame(index=idx)

    ma50, ma200 = spx.rolling(50).mean(), spx.rolling(200).mean()
    f["trend_dist"] = spx / ma200 - 1
    f["trend_slope"] = ma50 / ma50.shift(20) - 1

    valid = close.notna()
    n = valid.sum(axis=1).replace(0, np.nan)
    m20, m50, m200 = close.rolling(20, min_periods=20).mean(), close.rolling(50, min_periods=50).mean(), close.rolling(200, min_periods=200).mean()
    f["above50"] = (close > m50).sum(axis=1) / m50.notna().sum(axis=1).replace(0, np.nan)
    f["above200"] = (close > m200).sum(axis=1) / m200.notna().sum(axis=1).replace(0, np.nan)
    aux["above20"] = (close > m20).sum(axis=1) / m20.notna().sum(axis=1).replace(0, np.nan)
    hi252, lo252 = close.rolling(252, min_periods=200).max(), close.rolling(252, min_periods=200).min()
    nh, nl = (close >= hi252).sum(axis=1), (close <= lo252).sum(axis=1)
    cnt252 = hi252.notna().sum(axis=1).replace(0, np.nan)
    f["nhnl"] = (nh - nl) / cnt252
    aux["new_highs"], aux["new_lows"] = nh / cnt252, nl / cnt252
    f["rsp_spy"] = _rel(mk["RSP"].reindex(idx).ffill(), mk["SPY"].reindex(idx).ffill())

    f["hyg_lqd"] = _rel(mk["HYG"].reindex(idx).ffill(), mk["LQD"].reindex(idx).ffill())
    tnx = mk["^TNX"].reindex(idx).ffill()
    f["tnx_chg"] = tnx - tnx.shift(20)
    dxy = mk["DX-Y.NYB"].reindex(idx).ffill()
    f["dxy_chg"] = dxy / dxy.shift(20) - 1

    vix, vix3m = mk["^VIX"].reindex(idx).ffill(), mk["^VIX3M"].reindex(idx).ffill()
    f["vix"] = vix
    f["vix_ratio"] = vix / vix3m
    r = np.log(spx).diff()
    f["rv20"] = r.rolling(20).std() * math.sqrt(252)

    spy, spy_v = mk["SPY"].reindex(idx).ffill(), mk["SPY_vol"].reindex(idx)
    dist = ((spy.pct_change() <= -0.002) & (spy_v > spy_v.shift(1))).astype(float)
    f["dist_days"] = dist.rolling(25).sum()
    ret = close.pct_change()
    upv = volume.where(ret > 0).sum(axis=1)
    dnv = volume.where(ret < 0).sum(axis=1)
    share = upv / (upv + dnv).replace(0, np.nan)
    aux["upvol_share"] = share
    f["upvol"] = share.where(spx.pct_change() > 0).rolling(30, min_periods=5).mean()
    adv, dec = (ret > 0).sum(axis=1), (ret < 0).sum(axis=1)
    aux["adv_ratio"] = adv / (adv + dec).replace(0, np.nan)

    f["iwm_spy"] = _rel(mk["IWM"].reindex(idx).ffill(), spy)
    f["smh_spy"] = _rel(mk["SMH"].reindex(idx).ffill(), spy)

    aux["spx"], aux["ma50"], aux["ma200"] = spx, ma50, ma200
    aux["spy"], aux["vix"], aux["vix_ratio"] = spy, vix, f["vix_ratio"]
    aux["dist_flag"] = dist
    aux["n"] = n
    return f, aux


def risk_scores(f):
    """每个因子换成过去 5 年滚动分位，再统一成“越高越危险”的 0–100 分；返回 (因子分, 组分, 综合分)。"""
    s = pd.DataFrame(index=f.index)
    for k, (_, _, high_bad) in FACTORS.items():
        if k not in f:
            continue
        pct = f[k].rolling(PCT_WINDOW, min_periods=MIN_PCT).rank(pct=True)
        s[k] = (pct if high_bad else 1 - pct) * 100
    g = pd.DataFrame({grp: s[[k for k, v in FACTORS.items() if v[0] == grp and k in s]].mean(axis=1)
                      for grp in GROUPS}, index=f.index)
    comp = g.mean(axis=1, skipna=True)
    comp[g.notna().sum(axis=1) < 4] = np.nan       # 少于 4 组有数据时不出综合分
    return s, g, comp


def labels(spx):
    """未来 20 日最大回撤是否 ≥ 5%（按收盘价），和未来 20 日收益。最后 20 天没有标签。"""
    v = spx.values
    n = len(v)
    dd, fwd = np.full(n, np.nan), np.full(n, np.nan)
    for i in range(n - HORIZON):
        w = v[i + 1:i + 1 + HORIZON]
        if np.isnan(v[i]) or np.isnan(w).any():
            continue
        dd[i] = w.min() / v[i] - 1
        fwd[i] = w[-1] / v[i] - 1
    return pd.Series(dd, index=spx.index), pd.Series(fwd, index=spx.index)


def walk_forward(comp, dd, fwd):
    """逐日滚动：第 t 天只用 t-20 天以前（标签已确定）的历史，按综合分所在档位估计回撤概率。
    返回每天的预测概率、档位、样本数，以及最新一天该档位的收益分位。"""
    dates = comp.index
    c, d, r = comp.values, dd.values, fwd.values
    bins = np.where(np.isnan(c), -1, np.minimum(np.floor(np.nan_to_num(c) / 100 * BINS), BINS - 1)).astype(int)
    cnt, ev = np.zeros(BINS), np.zeros(BINS)
    tot_n = tot_e = 0
    prob, base, nsamp = np.full(len(c), np.nan), np.full(len(c), np.nan), np.zeros(len(c), int)
    for t in range(len(c)):
        j = t - HORIZON          # 这一天的标签在第 t 天刚好确定
        if j >= 0 and bins[j] >= 0 and not np.isnan(d[j]):
            e = 1.0 if d[j] <= DD_EVENT else 0.0
            cnt[bins[j]] += 1
            ev[bins[j]] += e
            tot_n += 1
            tot_e += e
        if bins[t] < 0 or tot_n < WARMUP:
            continue
        b = tot_e / tot_n
        k = bins[t]
        prob[t] = (ev[k] + PRIOR_K * b) / (cnt[k] + PRIOR_K)
        base[t], nsamp[t] = b, int(cnt[k])
    # 最新一天：同档位历史的 20 日收益分位（只用标签已确定的日子）
    last = len(c) - 1
    q = None
    if bins[last] >= 0:
        known = np.arange(len(c)) <= last - HORIZON
        same = known & (bins == bins[last]) & ~np.isnan(r)
        if same.sum() >= 30:
            q = [float(np.percentile(r[same], p)) for p in (10, 50, 90)]
    return (pd.Series(prob, index=dates), pd.Series(base, index=dates), pd.Series(nsamp, index=dates),
            pd.Series(bins, index=dates), q)


def calibration(prob, base, dd):
    """滚动预测的校准表和 Brier 分数。重叠的 20 日窗口让有效样本远少于天数，表里给出天数供参考。"""
    ok = prob.notna() & dd.notna()
    p, b, y = prob[ok].values, base[ok].values, (dd[ok].values <= DD_EVENT).astype(float)
    if len(p) < 250:
        return None
    brier, brier_base = float(np.mean((p - y) ** 2)), float(np.mean((b - y) ** 2))
    table = []
    edges = [0, .1, .2, .3, .4, .5, 1.01]
    for lo, hi in zip(edges[:-1], edges[1:]):
        m = (p >= lo) & (p < hi)
        if m.sum() >= 20:
            table.append({"range": f"{int(lo * 100)}–{int(min(hi, 1) * 100)}%", "days": int(m.sum()),
                          "predicted": round(float(p[m].mean()) * 100, 1), "actual": round(float(y[m].mean()) * 100, 1)})
    skill = 1 - brier / brier_base if brier_base > 0 else 0.0
    return {"brier": round(brier, 4), "brier_base": round(brier_base, 4), "skill": round(skill, 3),
            "days": int(len(p)), "from": str(prob[ok].index[0].date()), "table": table,
            "trusted": skill > 0.02}


# ---------------------------------------------------------------- 四个问题

def _lvl(x, good, bad, higher_good=True):
    """把一个数值分到 不用怕 / 要警惕 / 要怕。"""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "无数据"
    if higher_good:
        return "安全" if x >= good else ("危险" if x < bad else "警惕")
    return "安全" if x <= good else ("危险" if x > bad else "警惕")


def _v(s, i=-1):
    try:
        x = float(s.iloc[i])
        return None if math.isnan(x) else x
    except Exception:
        return None


def q_fear(f, aux):
    ma200 = aux["ma200"]
    slope200 = _v(ma200 / ma200.shift(20) - 1)
    dist = _v(f["trend_dist"])
    if dist is None:
        trend = "无数据"
    elif dist >= 0:
        trend = "安全"
    elif dist > -0.03 or (slope200 or 0) >= 0:
        trend = "警惕"
    else:
        trend = "危险"
    items = [
        {"name": "成分股站上 200 日线的比例", "value": _pct(_v(f["above200"])), "level": _lvl(_v(f["above200"]), .6, .4),
         "rule": "≥ 60% 安全，< 40% 危险"},
        {"name": "标普 500 相对 200 日线", "value": _pct(dist, sign=True), "level": trend,
         "rule": "在上方安全；跌破超过 3% 且 200 日线拐头向下为危险"},
        {"name": "高收益债相对投资级债（20 日）", "value": _pct(_v(f["hyg_lqd"]), sign=True),
         "level": _lvl(_v(f["hyg_lqd"]), -0.005, -0.015), "rule": "> −0.5% 安全，< −1.5% 危险"},
        {"name": "VIX ÷ VIX3M", "value": _num(_v(f["vix_ratio"])), "level": _lvl(_v(f["vix_ratio"]), .9, 1.0, False),
         "rule": "< 0.9 安全，> 1.0（倒挂）危险"},
    ]
    bad = sum(i["level"] == "危险" for i in items)
    good = sum(i["level"] == "安全" for i in items)
    verdict = "要怕" if bad >= 3 else ("不用怕" if good >= 3 else "要警惕")
    why = {"要怕": "宽度、信用、波动率一起转坏，这不是普通回调", "不用怕": "结构完好：宽度、信用和波动率都还健康，下跌更像正常回调",
           "要警惕": "有部分指标转坏，还没到结构性下跌"}[verdict]
    return {"q": "下跌该不该怕", "verdict": verdict, "tone": {"要怕": "bad", "不用怕": "good"}.get(verdict, "warn"),
            "summary": why, "items": items}


def q_distribution(f, aux):
    spx = aux["spx"]
    near_high = _v(spx / spx.rolling(252).max() - 1)
    a50_now, a50_then = _v(f["above50"]), _v(f["above50"], -21)
    diverge = near_high is not None and near_high >= -0.03 and a50_now is not None and a50_then is not None and a50_then - a50_now >= 0.10
    nh_now, nh_then = _v(aux["new_highs"]), _v(aux["new_highs"], -21)
    recent_high = bool((spx.iloc[-5:] >= spx.rolling(252).max().iloc[-5:]).any())
    nh_fade = recent_high and nh_now is not None and nh_then is not None and nh_now < nh_then
    items = [
        {"name": "指数近高点、宽度却在降", "value": f"距 52 周高点 {_pct(near_high, sign=True)}；站上 50 日线 {_pct(a50_then)} → {_pct(a50_now)}",
         "hit": bool(diverge), "rule": "距高点 3% 以内，且站上 50 日线比例 20 天内降 10 个百分点以上"},
        {"name": "等权跑输", "value": _pct(_v(f["rsp_spy"]), sign=True), "hit": (_v(f["rsp_spy"]) or 0) < -0.02,
         "rule": "RSP 相对 SPY 20 日 < −2%"},
        {"name": "指数新高、新高家数减少", "value": f"新高家数占比 {_pct(nh_then)} → {_pct(nh_now)}", "hit": bool(nh_fade),
         "rule": "近 5 日指数创 52 周新高，但新高家数比 20 天前少"},
        {"name": "派发日", "value": f"{int(_v(f['dist_days']) or 0)} 天", "hit": (_v(f["dist_days"]) or 0) >= 5,
         "rule": "近 25 日 SPY 收跌 ≥ 0.2% 且放量的天数 ≥ 5"},
        {"name": "上涨日的上涨量占比", "value": _pct(_v(f["upvol"])), "hit": (_v(f["upvol"]) or 1) < 0.6,
         "rule": "近 30 日里指数上涨的日子，上涨股票成交量占比平均 < 60%"},
    ]
    hits = sum(i["hit"] for i in items)
    verdict = "疑似出货" if hits >= 3 else ("需要留意" if hits == 2 else "健康上涨")
    up20 = _v(spx / spx.shift(20) - 1)
    summary = {"疑似出货": "指数在涨，但参与的股票和资金在减少", "需要留意": "出现两个出货特征，继续观察",
               "健康上涨": "上涨有足够多的股票和成交量参与"}[verdict]
    if up20 is not None and up20 < 0:
        summary += "（近 20 日指数下跌，这个问题参考价值较低）"
    return {"q": "这波上涨是不是拉高出货", "verdict": verdict,
            "tone": {"疑似出货": "bad", "健康上涨": "good"}.get(verdict, "warn"), "summary": summary, "items": items}


def bottom_states(f, aux):
    """逐日判断恐慌和确认，返回每天的状态序列（用于首页和回测）。"""
    a20 = aux["above20"]
    share = aux["upvol_share"]
    adv = aux["adv_ratio"].ewm(span=10, adjust=False).mean()
    vr = f["vix_ratio"]
    nl = aux["new_lows"]
    panic_sig = pd.DataFrame({
        "breadth_washout": a20 < 0.15,
        "down90": (1 - share).rolling(5).max() >= 0.9,
        "vix_backward": vr > 1.05,
        "new_lows": nl >= 0.20,
    })
    confirm_sig = pd.DataFrame({
        "a20_thrust": (a20.rolling(10).min() < 0.20) & (a20 > 0.55),
        "zweig": (adv.rolling(10).min() < 0.40) & (adv > 0.615),
        "up90": share.rolling(5).max() >= 0.9,
        "vix_normal": (vr < 0.95) & (vr.rolling(15).max() > 1.0),
    })
    panic = panic_sig.sum(axis=1) >= 2
    confirm = confirm_sig.sum(axis=1) >= 2
    state = pd.Series("未见恐慌", index=f.index)
    last_panic, last_conf = None, None
    for i, d in enumerate(f.index):
        if panic.iloc[i]:
            last_panic = i
        if confirm.iloc[i] and last_panic is not None and i - last_panic <= 30:
            last_conf = i
        if last_conf is not None and i - last_conf <= 15:
            state.iloc[i] = "底部已确认"
        elif last_panic is not None and i - last_panic <= 20:
            state.iloc[i] = "恐慌中，等确认"
    return state, panic_sig, confirm_sig


def q_bottom(f, aux):
    state, ps, cs = bottom_states(f, aux)
    names_p = {"breadth_washout": "站上 20 日线的比例 < 15%", "down90": "近 5 日出现 90% 下跌日", "vix_backward": "VIX ÷ VIX3M > 1.05",
               "new_lows": "创 52 周新低的成分股 ≥ 20%"}
    names_c = {"a20_thrust": "10 日内站上 20 日线比例从 < 20% 升到 > 55%", "zweig": "宽度推力（上涨家数占比 10 日均线 < 0.40 → > 0.615）",
               "up90": "近 5 日出现 90% 上涨日", "vix_normal": "VIX ÷ VIX3M 从倒挂回到 < 0.95"}
    items = [{"name": "恐慌：" + names_p[k], "hit": bool(ps[k].iloc[-1])} for k in names_p]
    items += [{"name": "确认：" + names_c[k], "hit": bool(cs[k].iloc[-1])} for k in names_c]
    v = state.iloc[-1]
    a20 = _v(aux["above20"])
    summary = {"未见恐慌": "目前不是恐慌底的环境；回调中的低点要看交易台的价位",
               "恐慌中，等确认": "已经出现恐慌（底部区域），但还没有确认，别急着重仓，也别追空",
               "底部已确认": "恐慌之后出现了确认信号，历史上这是比较好的分批进场窗口"}[v]
    return {"q": "离底部有多远", "verdict": v, "tone": {"底部已确认": "good", "恐慌中，等确认": "warn"}.get(v, "neutral"),
            "summary": summary + f"（站上 20 日线的成分股：{_pct(a20)}）", "items": items}, state


def _pct(x, sign=False):
    if x is None:
        return "—"
    return (f"{x * 100:+.1f}%" if sign else f"{x * 100:.0f}%")


def _num(x):
    return "—" if x is None else f"{x:.2f}"


# ---------------------------------------------------------------- 汇总

def run(close, volume, mk, as_of_note=""):
    f, aux = compute_factors(close, volume, mk)
    s, g, comp = risk_scores(f)
    dd, fwd = labels(aux["spx"])
    prob, base, nsamp, bins, q = walk_forward(comp, dd, fwd)
    cal = calibration(prob, base, dd)
    fear, dist = q_fear(f, aux), q_distribution(f, aux)
    bottom, bstate = q_bottom(f, aux)

    last = f.index[-1]
    p, b = _v(prob), _v(base)
    hist = prob.dropna()
    risk_score = float((hist <= p).mean() * 100) if p is not None and len(hist) else None
    if bstate.iloc[-1] == "底部已确认" and risk_score is not None:
        risk_score = min(risk_score, 50.0)          # 确认刚出现时趋势和波动还难看，不封顶会在好买点喊别买
    vix = _v(aux["vix"])
    cap = None
    if vix and p is not None and b:
        cap = min(1.0, 0.15 / (vix / 100)) * max(0.0, 1 - max(0.0, p - b) / max(1 - b, 1e-6))
    factors = []
    for k, (grp, name, high_bad) in FACTORS.items():
        if k in f:
            factors.append({"key": k, "group": grp, "name": name, "value": _v(f[k]), "risk": _v(s[k]) if k in s else None,
                            "higher_is_risk": high_bad})
    tier = None
    if risk_score is not None:
        tier = "低" if risk_score < 30 else ("中" if risk_score < 55 else ("高" if risk_score < 75 else "极高"))
    hist_rows = pd.DataFrame({"spx": aux["spx"], "prob": prob, "score": comp}).dropna(subset=["spx"]).iloc[-756:]
    out = {
        "as_of": str(last.date()), "note": as_of_note,
        "model": {
            "prob": p, "base": b, "samples": int(nsamp.iloc[-1]) if p is not None else 0,
            "bin": int(bins.iloc[-1]) if bins.iloc[-1] >= 0 else None, "composite": _v(comp),
            "risk_score": risk_score, "tier": tier, "fwd_q": q, "position_cap": cap,
            "horizon": HORIZON, "dd_event": DD_EVENT, "calibration": cal,
            "groups": {k: _v(g[k]) for k in GROUPS},
        },
        "questions": [fear, dist, bottom],
        "factors": factors,
        "history": [[str(d.date()), round(r.spx, 2), None if math.isnan(r.prob) else round(r.prob, 4),
                     None if math.isnan(r.score) else round(r.score, 1)] for d, r in hist_rows.iterrows()],
        "breadth_n": int(_v(aux["n"]) or 0),
    }
    return out
