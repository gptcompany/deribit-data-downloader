"""Trades sharing a millisecond must survive page breaks and resumes, exactly once."""

import runpy
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pyarrow.parquet as pq
import pytest
import respx
from click.testing import CliRunner

from deribit_data.cli import main
from deribit_data.config import DeribitConfig
from deribit_data.dead_letter import DeadLetterQueue
from deribit_data.fetcher import DeribitFetcher
from deribit_data.reconciliation import DataReconciler
from deribit_data.storage import ParquetStorage

DAY = datetime(2024, 12, 2, tzinfo=UTC)
NEXT_DAY = datetime(2024, 12, 3, tzinfo=UTC)
T0 = int(datetime(2024, 12, 2, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)

Serve = Callable[..., None]


def _raw(trade_id: str | None, timestamp: int) -> dict[str, Any]:
    trade = {
        "instrument_name": "BTC-27DEC24-100000-C",
        "timestamp": timestamp,
        "price": 0.05,
        "iv": 65.0,
        "amount": 1.0,
        "direction": "buy",
    }
    return trade if trade_id is None else {**trade, "trade_id": trade_id}


# With pages of three, the first page ends between "c" and "d", which share a millisecond.
SPLIT_INSTANT = [
    _raw("a", T0),
    _raw("b", T0 + 1),
    _raw("c", T0 + 2),
    _raw("d", T0 + 2),
    _raw("e", T0 + 3),
]


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DeribitConfig:
    """Config read from the environment, as the CLI commands do."""
    monkeypatch.setenv("DERIBIT_CATALOG_PATH", str(tmp_path / "catalog"))
    monkeypatch.setenv("DERIBIT_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    monkeypatch.setenv("DERIBIT_RATE_LIMIT_DELAY", "0")
    return DeribitConfig.from_env()


@pytest.fixture
def serve(respx_mock: respx.MockRouter) -> Serve:
    """Fake history API: inclusive time range, ascending, `has_more` when truncated."""

    def _serve(trades: list[dict[str, Any]], page_size: int = 100) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            query = request.url.params
            start, end = int(query["start_timestamp"]), int(query["end_timestamp"])
            pending = [t for t in trades if start <= t["timestamp"] <= end]
            result = {"trades": pending[:page_size], "has_more": len(pending) > page_size}
            return httpx.Response(200, json={"result": result})

        respx_mock.get(path__regex=r".*/get_last_trades_by_currency$").mock(side_effect=handler)

    return _serve


def _fetch_ids(cfg: DeribitConfig, **kwargs: Any) -> list[str]:
    with DeribitFetcher(cfg) as fetcher:
        batches = list(fetcher.fetch_trades_streaming("BTC", DAY, NEXT_DAY, **kwargs))
    return [trade.trade_id for batch in batches for trade in batch]


def _store(cfg: DeribitConfig, trades: list[dict[str, Any]]) -> list[Path]:
    with DeribitFetcher(cfg) as fetcher:
        parsed = [fetcher._parse_trade(t)[0] for t in trades]
    return ParquetStorage(cfg.catalog_path).save_trades([t for t in parsed if t], "BTC")


def _stored_ids(cfg: DeribitConfig) -> list[str]:
    table = ParquetStorage(cfg.catalog_path).load_trades("BTC")
    return sorted(table.column("trade_id").to_pylist())


def test_instant_split_across_pages_is_returned_once(cfg: DeribitConfig, serve: Serve) -> None:
    serve(SPLIT_INSTANT, page_size=3)
    assert _fetch_ids(cfg) == ["a", "b", "c", "d", "e"]


def test_checkpoint_resume_includes_the_last_instant(cfg: DeribitConfig, serve: Serve) -> None:
    serve(SPLIT_INSTANT)
    assert _fetch_ids(cfg, resume_from_ms=T0 + 2) == ["c", "d", "e"]


def test_page_filled_by_one_instant_fails(cfg: DeribitConfig, serve: Serve) -> None:
    serve([_raw(i, T0) for i in ("a", "b", "c")], page_size=2)
    with pytest.raises(RuntimeError, match="one millisecond"):
        _fetch_ids(cfg)


def test_trades_without_id_go_to_dead_letters(cfg: DeribitConfig, serve: Serve) -> None:
    serve([_raw(None, T0), _raw(None, T0), _raw("a", T0)])
    dlq = DeadLetterQueue(cfg.catalog_path)
    assert _fetch_ids(cfg, dead_letter_queue=dlq) == ["a"]
    assert dlq.get_total_failures("BTC") == 2


def test_sync_resumes_from_the_last_stored_instant(cfg: DeribitConfig, serve: Serve) -> None:
    upstream = [_raw("a", T0), _raw("b", T0), _raw("c", T0 + 400), _raw("d", T0 + 2000)]
    _store(cfg, upstream[:1])
    serve(upstream)
    result = CliRunner().invoke(main, ["sync", "--currency", "BTC"])
    assert result.exit_code == 0, result.output
    assert _stored_ids(cfg) == ["a", "b", "c", "d"]


def _run_sync_command(cfg: DeribitConfig) -> None:
    result = CliRunner().invoke(main, ["sync", "--currency", "BTC"])
    assert result.exit_code == 0, result.output


def _run_example(cfg: DeribitConfig) -> None:
    path = Path(__file__).parents[1] / "examples/daily_sync.py"
    runpy.run_path(str(path))["sync_currency"](cfg, "BTC")


@pytest.mark.parametrize("run_sync", [_run_sync_command, _run_example])
def test_sync_keeps_trades_within_a_second_of_the_last_one(
    cfg: DeribitConfig, serve: Serve, run_sync: Callable[[DeribitConfig], None]
) -> None:
    """F-1418: the daily run restarted one second after the last stored trade."""
    upstream = [_raw("a", T0), _raw("b", T0 + 1), _raw("c", T0 + 999), _raw("d", T0 + 1000)]
    _store(cfg, upstream[:1])
    serve(upstream)
    run_sync(cfg)
    assert _stored_ids(cfg) == ["a", "b", "c", "d"]


def test_recovery_backfill_only_adds(cfg: DeribitConfig, serve: Serve) -> None:
    """Re-running a stored window keeps rows the API no longer serves."""
    day_before = T0 - 86_400_000
    (unserved_file, _) = _store(cfg, [_raw("x", day_before), _raw("a", T0), _raw("y", T0 + 5)])
    before = unserved_file.read_bytes()
    serve(SPLIT_INSTANT, page_size=3)
    args = ["backfill", "--currency", "BTC", "--start", "2024-12-01", "--end", "2024-12-03"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert _stored_ids(cfg) == ["a", "b", "c", "d", "e", "x", "y"]
    assert unserved_file.read_bytes() == before


def _strip_ids(path: Path) -> None:
    """Rewrite a day with the old reduced schema (issue #14)."""
    table = pq.read_table(path)
    pq.write_table(table.drop_columns(["trade_id", "index_price", "mark_price"]), path)


def test_recovery_backfill_stops_on_a_day_without_ids(cfg: DeribitConfig, serve: Serve) -> None:
    """Without stored ids there is nothing to merge on: fail, leave the file as it is."""
    (old_file,) = _store(cfg, [_raw("a", T0)])
    _strip_ids(old_file)
    before = old_file.read_bytes()
    serve(SPLIT_INSTANT)
    args = ["backfill", "--currency", "BTC", "--start", "2024-12-02", "--end", "2024-12-03"]
    assert CliRunner().invoke(main, args).exit_code != 0
    assert old_file.read_bytes() == before


def test_reconciliation_counts_rows_of_a_day_without_ids(cfg: DeribitConfig, serve: Serve) -> None:
    (old_file,) = _store(cfg, [_raw("a", T0), _raw("b", T0)])
    _strip_ids(old_file)
    serve([_raw("a", T0), _raw("b", T0)])
    with DataReconciler(cfg, cfg.catalog_path) as reconciler:
        assert reconciler.reconcile_date("BTC", DAY).local_count == 2


def test_reconciliation_counts_split_instant_once(cfg: DeribitConfig, serve: Serve) -> None:
    serve(SPLIT_INSTANT, page_size=3)
    with DataReconciler(cfg, cfg.catalog_path) as reconciler:
        assert reconciler.reconcile_date("BTC", DAY).api_count == 5


def test_reconciliation_ignores_duplicated_local_rows(cfg: DeribitConfig, serve: Serve) -> None:
    """A duplicated row must not hide a missing trade."""
    _store(cfg, [_raw("a", T0), _raw("a", T0)])
    serve([_raw("a", T0), _raw("b", T0)])
    with DataReconciler(cfg, cfg.catalog_path) as reconciler:
        result = reconciler.reconcile_date("BTC", DAY)
    assert (result.local_count, result.api_count, result.matched) == (1, 2, False)


def test_reconciliation_reports_a_page_filled_by_one_instant(
    cfg: DeribitConfig, serve: Serve
) -> None:
    serve([_raw(i, T0) for i in ("a", "b", "c")], page_size=2)
    with DataReconciler(cfg, cfg.catalog_path) as reconciler:
        result = reconciler.reconcile_date("BTC", DAY)
    assert (result.api_count, result.error) == (None, "API error")
