"""Trades sharing a millisecond must survive page breaks and resumes, exactly once."""

import re
import runpy
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pyarrow.parquet as pq
import pytest
import respx
from click.testing import CliRunner

from deribit_data.checkpoint import CheckpointManager
from deribit_data.cli import main
from deribit_data.config import DeribitConfig
from deribit_data.dead_letter import DeadLetterQueue
from deribit_data.fetcher import DeribitFetcher
from deribit_data.storage import ParquetStorage

DAY = datetime(2024, 12, 2, tzinfo=UTC)
NEXT_DAY = datetime(2024, 12, 3, tzinfo=UTC)
T0 = int(datetime(2024, 12, 2, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)

Page = tuple[list[dict[str, Any]], bool | None]
Serve = Callable[..., list[tuple[int, int]]]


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
    """Fake history API: inclusive time range, ascending, `has_more` when truncated.

    Answers with the `script` pages first, if any. Returns the ranges requested so far.
    """

    def _serve(
        trades: list[dict[str, Any]], page_size: int = 100, script: Iterable[Page] = ()
    ) -> list[tuple[int, int]]:
        scripted = list(script)
        asked: list[tuple[int, int]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            query = request.url.params
            start, end = int(query["start_timestamp"]), int(query["end_timestamp"])
            asked.append((start, end))
            pending = [t for t in trades if start <= t["timestamp"] <= end]
            page = scripted.pop(0) if scripted else (pending[:page_size], len(pending) > page_size)
            result = {"trades": page[0], "has_more": page[1]}
            return httpx.Response(200, json={"result": result})

        respx_mock.get(path__regex=r".*/get_last_trades_by_currency$").mock(side_effect=handler)
        return asked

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


A, B = _raw("a", T0), _raw("b", T0)


@pytest.mark.parametrize(
    ("script", "prefix", "error"),
    [
        ([([_raw("a", T0 + 1)], True), ([], True)], ["a"], "empty page"),
        ([([A], None)], [], "malformed page"),
        ([([_raw("a", T0 + 9), _raw("b", T0 + 2)], False)], [], "order or range"),
        ([([_raw("a", T0 - 1)], False)], [], "order or range"),
        ([([A, B], True), ([A], False)], [], "omits"),
    ],
)
def test_untrusted_page_fails_after_the_valid_prefix(
    cfg: DeribitConfig, serve: Serve, script: list[Page], prefix: list[str], error: str
) -> None:
    serve([], script=script)
    ids: list[str] = []
    with DeribitFetcher(cfg) as fetcher, pytest.raises(RuntimeError, match=error):
        for batch in fetcher.fetch_trades_streaming("BTC", DAY, NEXT_DAY, resume_from_ms=T0):
            ids += [trade.trade_id for trade in batch]
    assert ids == prefix


def test_page_limit_is_an_error(cfg: DeribitConfig, serve: Serve) -> None:
    serve(SPLIT_INSTANT, page_size=2)
    with pytest.raises(RuntimeError, match="max_pages"):
        _fetch_ids(cfg.model_copy(update={"max_pages": 1}))


def _backfill(*args: str) -> int:
    command = ["backfill", "--currency", "BTC", *args]
    return CliRunner().invoke(main, command).exit_code


def _file_ids(cfg: DeribitConfig, day: str) -> list[str]:
    table = pq.read_table(cfg.catalog_path / "BTC" / "trades" / f"{day}.parquet")
    return sorted(table.column("trade_id").to_pylist())


def test_full_instant_before_midnight_continues_after_it(cfg: DeribitConfig, serve: Serve) -> None:
    midnight = int(NEXT_DAY.timestamp() * 1000)
    trades = [_raw("a", midnight - 1), _raw("b", midnight - 1), _raw("c", midnight)]
    asked = serve(trades, page_size=2)
    assert _backfill("--start", "2024-12-02", "--end", "2024-12-04") == 0
    assert asked[-1][0] == midnight
    assert _file_ids(cfg, "2024-12-02") == ["a", "b"]
    assert _file_ids(cfg, "2024-12-03") == ["c"]


def test_failed_backfill_resumes_from_what_it_saved(cfg: DeribitConfig, serve: Serve) -> None:
    trades = [_raw("a", T0), _raw("b", T0 + 1), _raw("c", T0 + 1)]
    asked = serve(trades, script=[(trades[:2], True), ([], True)])
    window = ("--start", "2024-12-02", "--end", "2024-12-03")
    checkpoints = CheckpointManager(cfg.checkpoint_dir)

    assert _backfill(*window) != 0
    assert _stored_ids(cfg) == ["a", "b"]
    checkpoint = checkpoints.load("BTC")
    assert checkpoint is not None
    assert checkpoint.last_timestamp_ms == T0 + 1

    assert _backfill(*window, "--resume") == 0
    assert asked[2][0] == T0 + 1
    assert _stored_ids(cfg) == ["a", "b", "c"]
    assert not checkpoints.exists("BTC")


def test_one_valid_copy_of_a_trade_is_kept(cfg: DeribitConfig, serve: Serve) -> None:
    _store(cfg, [A])
    new_day = _raw("c", T0 + 86_400_000)
    serve([A, {**B, "price": "bad"}, B, B, new_day, new_day])
    assert _run_sync_command(cfg) == 2
    assert _stored_ids(cfg) == ["a", "b", "c"]


def test_trades_without_id_are_logged_without_a_queue(
    cfg: DeribitConfig, serve: Serve, caplog: pytest.LogCaptureFixture
) -> None:
    serve([_raw(None, T0)])
    assert _fetch_ids(cfg) == []
    assert "Missing trade_id" in caplog.text


def test_example_queues_trades_without_id(cfg: DeribitConfig, serve: Serve) -> None:
    _store(cfg, [A])
    serve([A, _raw(None, T0)])
    assert _run_example(cfg) == 0
    assert len(DeadLetterQueue(cfg.catalog_path).load_failures("BTC")) == 1


def test_legacy_tail_names_the_gap_and_the_restart(cfg: DeribitConfig, serve: Serve) -> None:
    """The restart skips the rest of the legacy day: the error says so, nothing recovers it."""
    tail = int(datetime(2024, 12, 2, 23, 59, 54, 560000, tzinfo=UTC).timestamp() * 1000)
    (legacy,) = _store(cfg, [_raw("a", tail)])
    _strip_ids(legacy)
    before = legacy.read_bytes()
    result = CliRunner().invoke(main, ["sync", "--currency", "BTC"])
    for part in ("2024-12-02T23:59:54.560000+00:00", "--start 2024-12-03", "#14"):
        assert part in str(result.exception)
    assert _example()["main"]() == 1

    midnight = int(NEXT_DAY.timestamp() * 1000)
    serve([_raw("lost", tail), _raw("lost2", tail + 1440), _raw("n", midnight + 1000)])
    assert _backfill("--start", "2024-12-03", "--end", "2024-12-04") == 0
    assert _run_sync_command(cfg) == 0
    assert _file_ids(cfg, "2024-12-03") == ["n"]
    assert legacy.read_bytes() == before


def test_trades_without_id_go_to_dead_letters(cfg: DeribitConfig, serve: Serve) -> None:
    serve([_raw(None, T0), _raw(None, T0), _raw("a", T0)])
    dlq = DeadLetterQueue(cfg.catalog_path)
    assert _fetch_ids(cfg, dead_letter_queue=dlq) == ["a"]
    assert dlq.get_total_failures("BTC") == 2


def _run_sync_command(cfg: DeribitConfig) -> int:
    """Run `sync` and return the number of new trades it reports."""
    result = CliRunner().invoke(main, ["sync", "--currency", "BTC"])
    assert result.exit_code == 0, result.output
    match = re.search(r"Synced (\d+) new trades", result.output)
    assert match, result.output
    return int(match[1])


def _example() -> dict[str, Any]:
    return runpy.run_path(str(Path(__file__).parents[1] / "examples/daily_sync.py"))


def _run_example(cfg: DeribitConfig) -> int:
    return _example()["sync_currency"](cfg, "BTC")


@pytest.mark.parametrize("run_sync", [_run_sync_command, _run_example])
def test_sync_keeps_trades_within_a_second_of_the_last_one(
    cfg: DeribitConfig, serve: Serve, run_sync: Callable[[DeribitConfig], int]
) -> None:
    """F-1418: the daily run restarted one second after the last stored trade."""
    upstream = [_raw("a", T0), _raw("b", T0 + 1), _raw("c", T0 + 999), _raw("d", T0 + 1000)]
    _store(cfg, upstream[:1])
    serve(upstream)
    assert run_sync(cfg) == 3
    assert run_sync(cfg) == 0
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
