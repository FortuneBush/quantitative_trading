"""快讯打标：重要度、偏多 / 偏空、关联股票和题材。关键词规则，会有误判；只用来排序和提示。

词表沿用复盘台 quant_monitor/analysis/news_rules.py，并补充了公告类用语。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Sequence, Tuple

POSITIVE: Sequence[Tuple[str, int]] = (
    ("涨停", 2), ("大涨", 2), ("利好", 2), ("回购", 2), ("增持", 2), ("降准", 2), ("降息", 2), ("超预期", 2), ("创新高", 2), ("扭亏", 2),
    ("预增", 2), ("终止减持", 4), ("增长", 1), ("中标", 2), ("突破", 1), ("签约", 1), ("获批", 1), ("提振", 1), ("支持", 1), ("分红", 1),
    ("派现", 1), ("走强", 1), ("拉升", 1), ("净买入", 1), ("净流入", 1), ("上调", 1), ("回暖", 1), ("复苏", 1), ("涨价", 1), ("量产", 1), ("涨超", 2), ("上涨", 1), ("普涨", 2), ("走高", 1))
NEGATIVE: Sequence[Tuple[str, int]] = (
    ("跌停", 2), ("大跌", 2), ("暴跌", 2), ("利空", 2), ("减持", 2), ("亏损", 2), ("处罚", 2), ("立案", 3), ("退市", 3), ("违约", 2),
    ("预亏", 2), ("预减", 2), ("冻结", 2), ("跳水", 2), ("制裁", 2), ("加征关税", 2), ("商誉减值", 2), ("监管函", 2), ("警示函", 2),
    ("下滑", 1), ("问询", 1), ("下调", 1), ("终止", 1), ("风险提示", 2), ("诉讼", 1), ("仲裁", 1), ("走弱", 1), ("下挫", 1), ("净卖出", 1),
    ("净流出", 1), ("承压", 1), ("下降", 1), ("质押", 1), ("跌超", 2), ("下跌", 1), ("普跌", 2), ("走低", 1), ("跌幅", 1), ("低开", 1))
IMPORTANT: Sequence[Tuple[str, int]] = (
    ("国务院", 3), ("中共中央", 3), ("政治局", 3), ("国常会", 3), ("降准", 3), ("降息", 3), ("印花税", 3), ("央行", 2), ("证监会", 2),
    ("财政部", 2), ("发改委", 2), ("美联储", 2), ("金融监管总局", 2), ("重磅", 2), ("突发", 2), ("关税", 2), ("LPR", 2), ("GDP", 2),
    ("立案", 2), ("退市", 2), ("重组", 2), ("停牌", 1), ("工信部", 1), ("社融", 1), ("CPI", 1), ("PMI", 1), ("非农", 1))
# 与常用词重合、容易误关联的股票简称
AMBIGUOUS = frozenset({"太平洋", "机器人", "新产业", "国新能源", "数据港", "创新医疗", "老百姓", "驱动力", "线上线下", "好想你", "大东方", "新动力",
                       "三六五网", "金融街", "国际医学", "中国化学", "电子城", "东方财富", "同花顺", "财富趋势"})
VAGUE_THEMES = frozenset({"传媒", "通信", "电子", "银行", "保险", "旅游", "汽车", "军工", "医药", "消费", "煤炭", "钢铁", "环保", "新材料", "半导体概念"})
KEY_LEVEL = 3


@dataclass(frozen=True)
class Tag:
    importance: int
    tone: int                         # >0 偏多，<0 偏空，0 中性
    symbols: Tuple[str, ...]
    themes: Tuple[str, ...]


def _score(text: str, table: Iterable[Tuple[str, int]]) -> int:
    return sum(weight for word, weight in table if word in text)


def clean_name(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).translate(str.maketrans("ＡＢ", "AB"))


class Tagger:
    def __init__(self, stocks: Dict[str, str], themes: Iterable[str]) -> None:
        """stocks：{代码: 简称}；themes：题材名。"""

        self.names: Dict[str, str] = {}
        for symbol, name in stocks.items():
            plain = re.sub(r"^(\*?ST|XD|XR|DR|N|C)(?=[\u4e00-\u9fa5])", "", clean_name(name))
            if len(plain) >= 3 and plain not in AMBIGUOUS:
                self.names[plain] = symbol
        self.codes = set(stocks)
        self.themes = {}
        for theme in themes:
            short = re.sub(r"(概念股?|\(.*?\)|（.*?）)$", "", theme).strip()
            if len(short) >= 2 and short not in VAGUE_THEMES:
                self.themes[short] = theme

    def tag(self, title: str, content: str, *, flagged: bool = False, sources: int = 1) -> Tag:
        body = content if len(content) <= 300 else content[:300]
        text = "{} {}".format(title, body)
        plain = re.sub(r"\s+", "", text)
        found = [s for n, s in self.names.items() if n in plain]
        found += [c for c in re.findall(r"(?<!\d)([036]\d{5})(?!\d)", text) if c in self.codes]
        themes = [full for short, full in self.themes.items() if short in title or (len(content) <= 300 and short in body)]
        up, down = (2 * _score(title, table) + _score(body, table) for table in (POSITIVE, NEGATIVE))      # 标题说了算，正文作补充
        if "终止减持" in text:
            down = max(0, down - 9)
        importance = _score(text, IMPORTANT) + (3 if flagged else 0) + min(2, max(0, sources - 1))
        return Tag(importance, up - down, tuple(dict.fromkeys(found)), tuple(themes))


def heating(counts_recent: Dict[str, int], counts_before: Dict[str, int], hours_recent: float, hours_before: float,
            minimum: int = 3) -> List[Tuple[str, int, float]]:
    """正在升温的题材：最近几小时的提及频率 ÷ 之前的频率。返回 [(题材, 最近条数, 倍数)]，历史不足 6 小时时倍数为 nan。"""

    out = []
    for name, n in counts_recent.items():
        if n < minimum:
            continue
        if hours_before < 6:
            out.append((name, n, float("nan")))
            continue
        usual = (counts_before.get(name, 0) + 0.5) / hours_before
        out.append((name, n, n / hours_recent / usual))
    return sorted(out, key=lambda x: (-(x[2] if x[2] == x[2] else 0), -x[1]))
