from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from q_platform.data import backfill
from q_platform.data.storage import SQLiteStorage


SINCE, TARGET = "2023-12-28", "2024-01-08"
STOCKS = pd.DataFrame({
    "symbol": ["600000", "000001", "920001"],
    "market": ["SH", "SZ", "BJ"],
    "asset_type": "stock",
    "list_date": "20100101",
})


def response(stage, symbol):
    if stage == "daily_bars":
        return pd.DataFrame({
            "trade_date": ["2024-01-05", TARGET], "symbol": symbol,
            "open": 10., "high": 11., "low": 9., "close": 10., "volume": 100,
        })
    if stage == "adj_factors":
        return pd.DataFrame({
            "symbol": symbol,
            "trade_date": ["2024-01-10", "2024-01-07", "2023-11-01"],
            "hfq_factor": [5., 2., 1.],
        })
    if stage == "valuations":
        return pd.DataFrame([{"symbol": symbol, "trade_date": TARGET,
                              "total_mv": 99., "pe_ttm": 10., "pb": 0.9}])
    return pd.DataFrame([{"symbol": symbol, "report_date": "2023-12-31",
                          "announce_date": TARGET, "report_type": "annual", "revenue": 10.,
                          "total_assets": 20., "operating_cf": 2.}])


class BackfillTests(unittest.TestCase):
    def test_resume_retries_only_interrupted_datasets(self):
        failures = {("600000", "adj_factors"), ("600000", "valuations"), ("000001", "financial_reports")}
        calls = []

        def download(_source, stage, symbol, *_args):
            calls.append((symbol, stage))
            if (symbol, stage) in failures:
                raise TimeoutError("test network failure")
            return response(stage, symbol)

        with TemporaryDirectory() as directory, patch.object(backfill, "fetch", download):
            path = Path(directory) / "test.db"
            with SQLiteStorage(path) as db:
                self.assertEqual(backfill.run(db, None, STOCKS, SINCE, TARGET, 3, 1), len(failures))
            retry_jobs = failures.copy()
            failures.clear()
            calls.clear()
            with SQLiteStorage(path) as db:
                self.assertEqual(backfill.run(db, None, STOCKS, SINCE, TARGET, 3, 1), 0)
                self.assertEqual(Counter(calls), Counter(retry_jobs))
                calls.clear()
                self.assertEqual(backfill.run(db, None, STOCKS, SINCE, TARGET, 3, 1), 0)
                self.assertEqual(calls, [])

    def test_factors_align_to_observed_bars_without_using_future_events(self):
        sym = "600000"
        with SQLiteStorage(":memory:") as db:
            db.upsert_dataframe("daily_bars", response("daily_bars", sym))
            events = response("adj_factors", sym)
            with self.assertRaises(ValueError):
                backfill.persist(db, "adj_factors", sym, events.iloc[:2], SINCE, TARGET)
            self.assertEqual(db.count("adj_factors"), 0)

            backfill.persist(db, "adj_factors", sym, events, SINCE, TARGET)
            self.assertEqual(db.conn.execute(
                "SELECT trade_date, hfq_factor FROM adj_factors ORDER BY trade_date"
            ).fetchall(), [("2024-01-05", 1.), (TARGET, 2.)])
