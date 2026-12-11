"""资讯加工规则：标题整理、去重摘要、分类标签、情绪倾向、重要度、个股关联。

全部是可解释的关键词规则，想调整效果直接改下面的词表即可。以后接入大模型做
新闻解读时，可以在 NewsService 里替换或叠加这里的结果。
"""

from __future__ import annotations

import hashlib
from difflib import SequenceMatcher
import re
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

from quant_monitor.domain import NewsItem

CATEGORIES: Sequence[Tuple[str, Sequence[str]]] = (
    ("宏观政策", ("国务院", "国常会", "政治局", "发改委", "财政部", "两会", "GDP", "CPI", "PPI", "PMI", "财政政策", "稳增长", "十五五")),
    ("货币流动性", ("央行", "降准", "降息", "逆回购", "MLF", "LPR", "社融", "M2", "流动性", "国债收益率", "人民币汇率")),
    ("监管动态", ("证监会", "交易所", "问询函", "立案", "处罚", "退市", "IPO", "金融监管总局", "监管")),
    ("公司公告", ("公告", "回购", "增持", "减持", "业绩预告", "中标", "重组", "定增", "分红", "派现", "股权激励", "停牌", "复牌")),
    ("海外市场", ("美联储", "美股", "纳斯达克", "道指", "标普", "美元", "日元", "欧洲央行", "特朗普", "关税", "港股", "恒生")),
    ("大宗商品", ("原油", "黄金", "铜价", "铁矿石", "碳酸锂", "白银", "天然气", "期货")),
    ("科技", ("人工智能", "AI", "芯片", "半导体", "算力", "机器人", "大模型", "光刻", "量子", "卫星", "低空经济")),
    ("新能源", ("光伏", "锂电", "储能", "新能源车", "新能源汽车", "风电", "氢能", "固态电池")),
    ("地产基建", ("房地产", "楼市", "房贷", "土地", "基建", "城中村", "保障房")),
    ("消费医药", ("消费", "白酒", "医药", "创新药", "医保", "免税", "旅游", "零售", "家电")),
    ("金融", ("银行", "券商", "保险", "证券", "信托", "公募", "私募", "北向资金", "两融")),
)

POSITIVE: Sequence[Tuple[str, int]] = (
    ("涨停", 2), ("大涨", 2), ("利好", 2), ("回购", 2), ("增持", 2), ("降准", 2), ("降息", 2), ("超预期", 2),
    ("创新高", 2), ("扭亏", 2), ("预增", 2), ("增长", 1), ("中标", 1), ("突破", 1), ("签约", 1), ("获批", 1),
    ("提振", 1), ("支持", 1), ("分红", 1), ("派现", 1), ("走强", 1), ("拉升", 1), ("净买入", 1), ("净流入", 1),
    ("上调", 1), ("回暖", 1), ("复苏", 1),
)
NEGATIVE: Sequence[Tuple[str, int]] = (
    ("跌停", 2), ("大跌", 2), ("暴跌", 2), ("利空", 2), ("减持", 2), ("亏损", 2), ("处罚", 2), ("立案", 3),
    ("退市", 3), ("违约", 2), ("预亏", 2), ("预减", 2), ("冻结", 2), ("跳水", 2), ("制裁", 2), ("加征关税", 2),
    ("商誉减值", 2), ("下滑", 1), ("问询", 1), ("下调", 1), ("终止", 1), ("风险提示", 1), ("诉讼", 1),
    ("走弱", 1), ("净卖出", 1), ("净流出", 1), ("承压", 1), ("下降", 1),
)
IMPORTANT: Sequence[Tuple[str, int]] = (
    ("国务院", 3), ("中共中央", 3), ("政治局", 3), ("国常会", 3), ("降准", 3), ("降息", 3), ("印花税", 3),
    ("央行", 2), ("证监会", 2), ("财政部", 2), ("发改委", 2), ("美联储", 2), ("金融监管总局", 2), ("重磅", 2),
    ("突发", 2), ("关税", 2), ("LPR", 2), ("GDP", 2), ("社融", 1), ("CPI", 1), ("PMI", 1), ("非农", 1),
)

# 与常用词重合、容易误关联的股票简称。
AMBIGUOUS_NAMES = frozenset({"太平洋", "机器人", "新产业", "国新能源", "数据港", "创新医疗", "老百姓", "驱动力", "线上线下"})

_HEADLINE = re.compile(r"^【(.+?)】")
_CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_NOISE = re.compile(r"[\s\W_]+", re.UNICODE)


def split_title(title: str, content: str) -> Tuple[str, str]:
    """整理标题与正文：快讯常把标题放在正文开头的【】里。"""

    title, content = title.strip(), content.strip()
    match = _HEADLINE.match(content)
    if match:
        if not title:
            title = match.group(1).strip()
        content = content[match.end():].strip()
    if not title:
        title = content if len(content) <= 46 else content[:46] + "…"
    if content == title:
        content = ""
    return title, content


def digest_of(title: str, content: str) -> str:
    """去重摘要：同一条快讯被多个来源转载时，标题通常一致。"""

    basis = _NOISE.sub("", title) if len(title) >= 8 else _NOISE.sub("", title + content[:80])
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()


def similar_titles(first: str, second: str) -> bool:
    """两条标题是否在讲同一件事（不同来源改写了前后缀）。用于要闻列表去重。"""

    a, b = _NOISE.sub("", first), _NOISE.sub("", second)
    if not a or not b:
        return False
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 10 and short in long_:
        return True
    match = SequenceMatcher(None, a, b).find_longest_match(0, len(a), 0, len(b))
    return match.size >= 12 and match.size >= 0.6 * len(short)


def _score(text: str, table: Iterable[Tuple[str, int]]) -> int:
    return sum(weight for word, weight in table if word in text)


def classify(text: str) -> List[str]:
    return [label for label, words in CATEGORIES if any(word in text for word in words)]


def sentiment_of(text: str) -> float:
    """-1（偏利空）到 1（偏利好）；只是词频倾向，不是对股价影响的判断。"""

    positive, negative = _score(text, POSITIVE), _score(text, NEGATIVE)
    if positive == negative:
        return 0.0
    return round((positive - negative) / float(positive + negative), 2)


def importance_of(text: str) -> int:
    """0–5 的重要度。"""

    return min(5, _score(text, IMPORTANT))


class SymbolLinker:
    """按股票简称和 6 位代码把资讯关联到个股。"""

    def __init__(self, names: Mapping[str, str]) -> None:
        self._names = {
            name: symbol for name, symbol in names.items()
            if len(name.replace("*", "").replace("ST", "")) >= 3 and name not in AMBIGUOUS_NAMES
        }
        self._codes = {symbol[:6]: symbol for symbol in names.values()}

    def __len__(self) -> int:
        return len(self._names)

    def link(self, text: str) -> List[str]:
        found: Dict[str, None] = {}
        for name, symbol in self._names.items():
            if name in text:
                found[symbol] = None
        for code in _CODE.findall(text):
            symbol = self._codes.get(code)
            if symbol:
                found[symbol] = None
        return list(found)[:12]


def enrich(item: NewsItem, linker: SymbolLinker) -> Dict[str, Any]:
    """把原始资讯加工成可入库的记录。"""

    title, content = split_title(item.title, item.content)
    text = title + " " + content
    symbols = list(dict.fromkeys(list(item.symbols) + linker.link(text)))
    tags = classify(text)
    if symbols and "公司公告" not in tags and len(symbols) <= 3:
        tags.append("个股")
    return {
        "digest": digest_of(title, content),
        "source": item.source,
        "published_at": item.published_at.isoformat(timespec="seconds"),
        "title": title,
        "content": content,
        "url": item.url,
        "tags": tags,
        "symbols": symbols,
        "sentiment": sentiment_of(text),
        "importance": importance_of(text),
    }
