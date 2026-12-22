"""板块次日走强的概率模型：逻辑回归，只用 2010-06 ~ 2022-12 的申万二级行业训练，系数冻结在 model.json。

目标：该板块明天的（成分等权）涨幅排进全部板块前 20%。随机命中率就是 20%。
注意它预测的是"热不热"，不是"买了赚不赚"：最热的板块次日高开，开盘追进去历史上平均是亏的（见 study.py）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

NAMES = ["ret1", "ret5", "ret20", "limit_share", "surge", "vol", "often_hot", "ret1×ret5", "ret1×ret20", "|ret1|", "|ret5|",
         "ret1×情绪", "ret5×情绪", "limit_share×情绪"]
MODEL_PATH = Path(__file__).with_name("model.json")
HOT = 0.8


def _rank(a: np.ndarray) -> np.ndarray:
    return pd.DataFrame(a).rank(axis=1, pct=True).to_numpy() - 0.5


def design(features: Dict[str, np.ndarray], temperature: np.ndarray) -> np.ndarray:
    """日期 × 板块 × 特征；全部是当天及以前的截面排名。"""

    base = [_rank(features[k]) for k in ("ret1", "ret5", "ret20", "limit_share", "surge")]
    hot = np.where(np.isfinite(base[0]), (base[0] > HOT - 0.5).astype(float), np.nan)
    vol = pd.DataFrame(features["ret1"]).rolling(60, min_periods=40).std().to_numpy()
    often = pd.DataFrame(hot).rolling(60, min_periods=40).mean().to_numpy()
    mood = np.nan_to_num((np.asarray(temperature, dtype=float)[:, None] - 50) / 50) * np.ones_like(base[0])
    parts = base + [_rank(vol), _rank(often), base[0] * base[1], base[0] * base[2], np.abs(base[0]), np.abs(base[1]),
                    base[0] * mood, base[1] * mood, base[3] * mood]
    return np.stack(parts, axis=-1)


def label(features: Dict[str, np.ndarray]) -> np.ndarray:
    rank = _rank(features["ret1"])
    out = np.full(rank.shape, np.nan)
    out[:-1] = np.where(np.isfinite(rank[1:]), rank[1:] > HOT - 0.5, np.nan)
    return out


def fit(x: np.ndarray, y: np.ndarray, iterations: int = 30, ridge: float = 1e-5) -> np.ndarray:
    a = np.column_stack([np.ones(len(x)), x])
    w = np.zeros(a.shape[1])
    penalty = ridge * len(a) * np.eye(len(w))
    penalty[0, 0] = 0.0
    for _ in range(iterations):
        q = 1 / (1 + np.exp(-a @ w))
        w = w + np.linalg.solve((a * (q * (1 - q))[:, None]).T @ a + penalty, a.T @ (y - q) - penalty @ w)
    return w


def predict(x: np.ndarray, w: np.ndarray) -> np.ndarray:
    ok = np.isfinite(x).all(axis=-1)
    return np.where(ok, 1 / (1 + np.exp(-(w[0] + np.nan_to_num(x) @ np.asarray(w[1:])))), np.nan)


def load(path: Optional[Path] = None) -> List[float]:
    body = json.loads((path or MODEL_PATH).read_text(encoding="utf-8"))
    if body["names"] != NAMES:
        raise ValueError("model.json 与当前特征不一致，先运行 study 重新训练")
    return [body["intercept"]] + body["weights"]


def top_hit_rate(score: np.ndarray, y: np.ndarray, rows: np.ndarray, k: int = 5) -> float:
    s = np.where(np.isfinite(y), score, np.nan)
    picked = pd.DataFrame(s).rank(axis=1, ascending=False, method="first").to_numpy() <= k
    return float(np.nanmean(np.where(picked, y, np.nan)[rows]))
