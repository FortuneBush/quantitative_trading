"""历史检验：情绪和板块热度到底有没有预测力。研发段 2010-06 ~ 2022-12，样本外 2023 年以后。

    python -m q_platform.sentiment study            # 打印并写 data/sentiment/study.md；--save-model 时用研发段重新训练并保存
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

from q_platform.sentiment import groups, model
from q_platform.sentiment import mood as moods
from q_platform.universe.pool import PoolData

DEV, TEST = ("2010-06-01", "2022-12-31"), ("2023-01-01", "9999")
STAGES = ["冰点", "低迷", "平稳", "活跃", "亢奋"]


def _t(x: pd.Series) -> Tuple[float, float]:
    x = x.dropna()
    return (float(x.mean()), float(x.mean() / x.std() * len(x) ** 0.5)) if len(x) > 2 and x.std() > 0 else (float("nan"), float("nan"))


def run(data: PoolData, industry_rows: List[Tuple[str, str, str]]) -> Dict[str, Any]:
    panel = moods.load_panel(data)
    flags = moods.limit_flags(panel)
    mood = moods.mood(panel, flags)
    group, codes = groups.industry_matrix(industry_rows, panel.dates, panel.symbols)
    size = len(codes)
    f = groups.features(panel, flags, group, size)
    dates = np.array(panel.dates)
    segment = {"2010-2022": (dates >= DEV[0]) & (dates <= DEV[1]), "2023 年以后": dates >= TEST[0]}
    everyone = np.zeros_like(group)
    out: Dict[str, Any] = {"mood": [], "chase": []}
    stages = np.array([moods.stage(t) for t in mood["temperature"]])
    for h in (1, 5):
        market = groups.forward(panel, flags, everyone, 1, h)[:, 0]
        for label, seg in segment.items():
            idx = np.where(seg & np.isfinite(market))[0][::h]
            for s in STAGES:
                part = market[idx][stages[idx] == s]
                out["mood"].append((label, h, s, len(part), float(part.mean()) if len(part) else float("nan"), _t(pd.Series(part))[1]))
    top = pd.DataFrame(f["heat"]).rank(axis=1, ascending=False).to_numpy() <= 5
    temperature = mood["temperature"].to_numpy()[:, None]
    for h in (1, 5):
        y = groups.forward(panel, flags, group, size, h)
        y = y - np.nanmean(y, axis=1, keepdims=True)
        for name, mask in (("最热 5 个板块", top), ("情绪高（>60）时的最热 5 个", top & (temperature > 60)), ("情绪低（<40）时的最热 5 个", top & (temperature < 40))):
            series = pd.Series(np.nanmean(np.where(mask, y, np.nan), axis=1))
            for label, seg in segment.items():
                out["chase"].append((label, h, name) + _t(series[seg].iloc[::h]))
    x, target = model.design(f, mood["temperature"].to_numpy()), model.label(f)
    ok = np.isfinite(x).all(-1) & np.isfinite(target)
    train = ok & segment["2010-2022"][:, None]
    out["weights"] = model.fit(x[train], target[train])
    p = model.predict(x, out["weights"])
    out["hit"] = [(label, model.top_hit_rate(p, target, seg), model.top_hit_rate(f["heat"], target, seg)) for label, seg in segment.items()]
    test = ok & segment["2023 年以后"][:, None]
    bins = pd.cut(p[test], [0, 0.15, 0.2, 0.25, 0.3, 1])
    out["calibration"] = pd.DataFrame({"p": p[test], "y": target[test]}).groupby(bins, observed=True).agg(p=("p", "mean"), y=("y", "mean"), n=("y", "size"))
    out["last"] = panel.dates[-1]
    return out


def report(r: Dict[str, Any]) -> str:
    bp = lambda x: "—" if x != x else "{:+.0f}".format(x * 1e4)  # noqa: E731
    lines = ["# 情绪与热点的历史检验", "", "数据到 {}。收益都按 t 日收盘看到信号、t+1 开盘买入计算，扣成本前，单位基点（0.01%）。".format(r["last"]), "",
             "## 情绪温度之后，全市场等权涨跌", "", "| 区间 | 持有 | " + " | ".join(STAGES) + " |", "| --- | --- |" + " ---: |" * 5]
    for label in ("2010-2022", "2023 年以后"):
        for h in (1, 5):
            row = {m[2]: m for m in r["mood"] if m[0] == label and m[1] == h}
            lines.append("| {} | {} 天 | {} |".format(label, h, " | ".join("{}（{} 次）".format(bp(row[s][4]), row[s][3]) for s in STAGES)))
    lines += ["", "## 追热点：买入后相对其他板块的超额", "", "| 做法 | 持有 | 2010-2022 | 2023 年以后 |", "| --- | --- | ---: | ---: |"]
    for name in dict.fromkeys(c[2] for c in r["chase"]):
        for h in (1, 5):
            cell = {c[0]: "{}（t={:.1f}）".format(bp(c[3]), c[4]) for c in r["chase"] if c[2] == name and c[1] == h}
            lines.append("| {} | {} 天 | {} | {} |".format(name, h, cell["2010-2022"], cell["2023 年以后"]))
    lines += ["", "## 能不能预测明天哪个板块热", "", "命中 = 选出的 5 个板块，次日涨幅进入全部板块前 20%（随机 20%）。", "",
              "| 区间 | 模型 | 直接看今天热度 |", "| --- | ---: | ---: |"]
    lines += ["| {} | {:.1%} | {:.1%} |".format(*h) for h in r["hit"]]
    lines += ["", "2023 年以后的概率校准：", "", "| 模型给的概率 | 实际比例 | 样本 |", "| ---: | ---: | ---: |"]
    lines += ["| {:.1%} | {:.1%} | {:,} |".format(c.p, c.y, int(c.n)) for c in r["calibration"].itertuples()]
    return "\n".join(lines) + "\n"


def save_model(weights: np.ndarray) -> None:
    model.MODEL_PATH.write_text(json.dumps({"names": model.NAMES, "intercept": round(float(weights[0]), 6),
                                            "weights": [round(float(w), 6) for w in weights[1:]], "train": list(DEV),
                                            "target": "次日涨幅进入全部板块前 20%", "groups": "申万二级行业（时点归属）"},
                                           ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
