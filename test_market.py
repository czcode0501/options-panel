# -*- coding: utf-8 -*-
"""
用模拟行情检查市场环境模型（不联网）：
  1. 整套流程能跑通，输出的概率、分数都在合理范围
  2. 没有偷看未来：把数据截到某一天重算，那一天的概率和用全部数据算出来的完全一样
  3. 采集器能写数据库、存快照，页面接口能读到
运行：python test_market.py
"""
import os, sys, time, tempfile, shutil
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from market import model, store, collector, sources


def synth(n_stocks=120, start="2003-01-01", end="2026-12-07", seed=7):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(start, end)
    T = len(idx)
    # 市场：大部分时间平稳上涨，偶尔进入高波动下跌状态（状态会持续一段时间）
    stress = np.zeros(T)
    s = 0.0
    for t in range(1, T):
        s = 0.97 * s + (rng.random() < 0.004) * rng.uniform(1, 3)
        stress[t] = s
    vol = 0.008 + 0.012 * np.tanh(stress)
    mret = 0.0004 - 0.002 * np.tanh(stress) + vol * rng.standard_normal(T)
    spx = 1000 * np.exp(np.cumsum(mret))
    betas = rng.uniform(0.6, 1.5, n_stocks)
    idio = 0.015 * rng.standard_normal((T, n_stocks))
    r = mret[:, None] * betas[None, :] + idio
    close = pd.DataFrame(50 * np.exp(np.cumsum(r, axis=0)), index=idx, columns=[f"S{i}" for i in range(n_stocks)])
    volume = pd.DataFrame(1e6 * (1 + stress[:, None]) * rng.uniform(0.5, 1.5, (T, n_stocks)), index=idx, columns=close.columns)
    rv = pd.Series(mret, index=idx).rolling(20).std().bfill() * np.sqrt(252) * 100
    mk = {
        "^GSPC": pd.Series(spx, index=idx), "SPY": pd.Series(spx / 10, index=idx),
        "RSP": pd.Series(spx / 10 * np.exp(np.cumsum(0.003 * rng.standard_normal(T))), index=idx),
        "IWM": pd.Series(spx / 15 * np.exp(np.cumsum(-0.0003 * stress + 0.004 * rng.standard_normal(T))), index=idx),
        "SMH": pd.Series(spx / 5 * np.exp(np.cumsum(0.006 * rng.standard_normal(T))), index=idx),
        "QQQ": pd.Series(spx / 3, index=idx),
        "HYG": pd.Series(80 * np.exp(np.cumsum(-0.0004 * stress + 0.002 * rng.standard_normal(T))), index=idx),
        "LQD": pd.Series(100 * np.exp(np.cumsum(0.002 * rng.standard_normal(T))), index=idx),
        "^VIX": rv * 1.1 + 2, "^VIX3M": rv.rolling(60).mean().bfill() * 1.1 + 4,
        "^TNX": pd.Series(3 + np.cumsum(0.03 * rng.standard_normal(T)), index=idx),
        "DX-Y.NYB": pd.Series(95 * np.exp(np.cumsum(0.003 * rng.standard_normal(T))), index=idx),
        "SPY_vol": pd.Series(5e7 * (1 + stress) * rng.uniform(0.7, 1.3, T), index=idx),
    }
    return close, volume, mk


def main():
    close, volume, mk = synth()
    t0 = time.time()
    out = model.run(close, volume, mk)
    took = time.time() - t0
    m = out["model"]
    assert m["prob"] is not None and 0 < m["prob"] < 1, m
    assert 0 <= m["risk_score"] <= 100 and m["tier"] in "低中高极高"
    assert m["calibration"] and m["calibration"]["table"], m["calibration"]
    assert len(out["questions"]) == 3 and all(q["verdict"] for q in out["questions"])
    assert len(out["factors"]) == 16 and all(f["risk"] is not None for f in out["factors"])
    cal = m["calibration"]
    print(f"1. 跑通（{took:.1f} 秒）：回撤概率 {m['prob']:.1%}（历史平均 {m['base']:.1%}），风险分 {m['risk_score']:.0f}（{m['tier']}），"
          f"该档样本 {m['samples']} 天；滚动预测 Brier {cal['brier']} vs 基准 {cal['brier_base']}，技能分 {cal['skill']}")
    for q in out["questions"]:
        print("   ", q["q"], "→", q["verdict"])

    # 2. 没有偷看未来：截到 2018-06-29 重算
    cut = pd.Timestamp("2018-06-29")
    f_all, aux_all = model.compute_factors(close, volume, mk)
    _, _, comp_all = model.risk_scores(f_all)
    dd_all, fwd_all = model.labels(aux_all["spx"])
    prob_all = model.walk_forward(comp_all, dd_all, fwd_all)[0]
    cl, vo = close.loc[:cut], volume.loc[:cut]
    mk_cut = {k: v.loc[:cut] for k, v in mk.items()}
    f_c, aux_c = model.compute_factors(cl, vo, mk_cut)
    _, _, comp_c = model.risk_scores(f_c)
    dd_c, fwd_c = model.labels(aux_c["spx"])
    prob_c = model.walk_forward(comp_c, dd_c, fwd_c)[0]
    a, b = prob_all.loc[cut], prob_c.loc[cut]
    assert abs(comp_all.loc[cut] - comp_c.loc[cut]) < 1e-9, (comp_all.loc[cut], comp_c.loc[cut])
    assert abs(a - b) < 1e-12, (a, b)
    print(f"2. 没有偷看未来：截到 {cut.date()} 重算，当天综合分和回撤概率与全量计算完全一致（{b:.4f}）")

    # 3. 采集器 → 数据库 → 快照（用模拟数据代替下载）
    tmp = tempfile.mkdtemp()
    try:
        store.DB_PATH = os.path.join(tmp, "market.db")
        rows = []
        for sym in close.columns:
            rows.append(pd.DataFrame({"symbol": sym, "date": close.index.strftime("%Y-%m-%d"), "open": close[sym].values,
                                      "high": close[sym].values, "low": close[sym].values, "close": close[sym].values,
                                      "volume": volume[sym].values}))
        for sym in sources.MARKET_SERIES:
            v = mk["SPY_vol"].values if sym == "SPY" else 0
            rows.append(pd.DataFrame({"symbol": sym, "date": mk[sym].index.strftime("%Y-%m-%d"), "open": mk[sym].values,
                                      "high": mk[sym].values, "low": mk[sym].values, "close": mk[sym].values, "volume": v}))
        store.upsert_prices(pd.concat(rows))
        store.set_meta("constituents", {"source": "模拟", "count": close.shape[1], "symbols": list(close.columns)})
        snap = collector.compute(list(close.columns))
        again = store.latest_snapshot()
        assert again["as_of"] == snap["as_of"] == str(close.index[-1].date())
        assert abs(again["model"]["prob"] - m["prob"]) < 1e-9
        print("3. 数据库写入、重算、存快照正常；快照日期", again["as_of"])
        import json
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "market", "demo_snapshot.json"), "w", encoding="utf-8") as f:
            json.dump(dict(again, demo=True), f, ensure_ascii=False)
    finally:
        shutil.rmtree(tmp)
    print("全部通过")


if __name__ == "__main__":
    main()
