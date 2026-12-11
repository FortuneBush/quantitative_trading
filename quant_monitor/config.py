"""运行配置：``config/default.json`` + ``QUANT_MONITOR_*`` 环境变量覆盖。

程序不会自动读取 ``.env``。任何密钥（例如将来接入的大模型 API Key）只允许来自
环境变量，绝不写入 JSON、日志或前端。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from quant_monitor.domain.symbols import normalize_symbol

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "default.json"
ENV_PREFIX = "QUANT_MONITOR_"
PROVIDERS = ("akshare", "mock")


@dataclass(frozen=True)
class IndexSpec:
    symbol: str
    name: str


DEFAULT_INDICES: Tuple[IndexSpec, ...] = (
    IndexSpec("000001.SH", "上证指数"),
    IndexSpec("399001.SZ", "深证成指"),
    IndexSpec("399006.SZ", "创业板指"),
    IndexSpec("000300.SH", "沪深300"),
    IndexSpec("000688.SH", "科创50"),
    IndexSpec("000852.SH", "中证1000"),
)


@dataclass(frozen=True)
class Settings:
    app_name: str = "A股复盘台"
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "INFO"

    data_provider: str = "akshare"
    database_path: str = ""  # 留空时按数据源自动选择 data/quant_desk_<provider>.db
    mock_seed: int = 20260101

    # 首次启动时写入自选表的种子；之后以数据库中的自选为准。
    watchlist: Tuple[str, ...] = ()
    indices: Tuple[IndexSpec, ...] = DEFAULT_INDICES
    benchmark_index: str = "000001.SH"

    history_days: int = 260  # 指数与自选股保留的日线数量
    auto_sync: bool = True  # 启动后及每个交易日收盘后自动采集
    daily_sync_time: str = "15:35"
    news_poll_minutes: float = 10.0
    news_retention_days: int = 120
    narrator: str = "rules"  # 复盘文字生成器；预留 AI 接口，见 docs/architecture.md

    def __post_init__(self) -> None:
        if self.data_provider not in PROVIDERS:
            raise ValueError("data_provider 必须是 {} 之一".format(" / ".join(PROVIDERS)))
        if not 1 <= int(self.port) <= 65535:
            raise ValueError("port 超出范围")
        if self.history_days < 60:
            raise ValueError("history_days 至少为 60，否则无法计算 60 日均线")
        if self.news_poll_minutes < 1:
            raise ValueError("news_poll_minutes 不能小于 1")
        hour, _, minute = self.daily_sync_time.partition(":")
        if not (hour.isdigit() and minute.isdigit() and int(hour) < 24 and int(minute) < 60):
            raise ValueError("daily_sync_time 应为 HH:MM")
        if (int(hour), int(minute)) < (15, 5):
            raise ValueError("daily_sync_time 不能早于 15:05（收盘数据尚未稳定）")
        object.__setattr__(
            self, "watchlist", tuple(dict.fromkeys(normalize_symbol(s) for s in self.watchlist))
        )
        indices = tuple(
            item if isinstance(item, IndexSpec) else IndexSpec(**item) for item in self.indices
        )
        if not indices:
            raise ValueError("indices 不能为空")
        object.__setattr__(self, "indices", indices)
        if self.benchmark_index not in {item.symbol for item in indices}:
            raise ValueError("benchmark_index 必须包含在 indices 中")
        if not self.database_path:
            object.__setattr__(
                self, "database_path", "data/quant_desk_{}.db".format(self.data_provider)
            )

    @property
    def database_file(self) -> Path:
        path = Path(self.database_path)
        return path if path.is_absolute() else PROJECT_ROOT / path

    def public_dict(self) -> Dict[str, Any]:
        """可以安全返回给前端的配置（不含任何密钥）。"""

        return {
            "app_name": self.app_name,
            "data_provider": self.data_provider,
            "indices": [{"symbol": i.symbol, "name": i.name} for i in self.indices],
            "benchmark_index": self.benchmark_index,
            "auto_sync": self.auto_sync,
            "daily_sync_time": self.daily_sync_time,
            "news_poll_minutes": self.news_poll_minutes,
            "history_days": self.history_days,
            "narrator": self.narrator,
        }


def _coerce(name: str, raw: str, current: Any) -> Any:
    if isinstance(current, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(current, int):
        return int(raw)
    if isinstance(current, float):
        return float(raw)
    if name == "watchlist":
        return tuple(part for part in raw.replace(";", ",").split(",") if part.strip())
    return raw


def load_settings(
    config_path: Optional[str] = None, env: Optional[Mapping[str, str]] = None
) -> Settings:
    """读取 JSON 配置并应用环境变量覆盖。"""

    env = os.environ if env is None else env
    path = Path(config_path or env.get(ENV_PREFIX + "CONFIG_PATH") or DEFAULT_CONFIG_PATH)
    data: Dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    elif config_path:
        raise FileNotFoundError("找不到配置文件: {}".format(path))

    known = {item.name: item for item in fields(Settings)}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ValueError("配置文件包含未知字段: {}".format(", ".join(unknown)))
    if "watchlist" in data:
        data["watchlist"] = tuple(data["watchlist"])
    if "indices" in data:
        data["indices"] = tuple(IndexSpec(**item) for item in data["indices"])

    settings = Settings(**data)
    overrides: Dict[str, Any] = {}
    for name in known:
        if name == "indices":
            continue
        raw = env.get(ENV_PREFIX + name.upper())
        if raw is not None and raw != "":
            overrides[name] = _coerce(name, raw, getattr(settings, name))
    if "data_provider" in overrides and "database_path" not in overrides:
        # 切换数据源时自动切换数据库文件，避免模拟数据和真实数据混在一起。
        if "database_path" not in data:
            overrides["database_path"] = ""
    return replace(settings, **overrides) if overrides else settings
