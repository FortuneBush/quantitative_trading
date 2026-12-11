import json

import pytest

from quant_monitor.config import Settings, load_settings


def test_defaults_are_local_only():
    settings = load_settings(env={})
    assert settings.host == "127.0.0.1"
    assert settings.data_provider in ("akshare", "mock")
    assert settings.benchmark_index in {spec.symbol for spec in settings.indices}


def test_env_overrides_and_database_follows_provider():
    settings = load_settings(env={
        "QUANT_MONITOR_DATA_PROVIDER": "mock",
        "QUANT_MONITOR_PORT": "8123",
        "QUANT_MONITOR_WATCHLIST": "600519, 000001.sz",
        "QUANT_MONITOR_AUTO_SYNC": "false",
    })
    assert settings.data_provider == "mock"
    assert settings.port == 8123
    assert settings.watchlist == ("600519.SH", "000001.SZ")
    assert settings.auto_sync is False
    assert settings.database_file.name == "quant_desk_mock.db"


def test_invalid_values_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        Settings(data_provider="tushare")
    with pytest.raises(ValueError):
        Settings(daily_sync_time="14:00")  # 收盘前不允许做日终采集
    with pytest.raises(ValueError):
        Settings(benchmark_index="999999.SH")
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"api_key": "should-not-be-here"}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_settings(str(bad), env={})


def test_public_config_has_no_paths_or_secrets():
    public = Settings(data_provider="mock").public_dict()
    assert "database_path" not in public
    assert not any("key" in name or "token" in name or "secret" in name for name in public)
