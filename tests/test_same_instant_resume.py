"""A UTC day is saved only once read to its end; no trade is lost or saved twice."""

import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pyarrow.parquet as pq
import pytest
import respx
from click.testing import CliRunner, Result

from deribit_data import cli
from deribit_data.checkpoint import CheckpointManager
from deribit_data.config import DeribitConfig
from deribit_data.dead_letter import DeadLetterQueue
from deribit_data.fetcher import DAY_MS, DeribitFetcher
from deribit_data.storage import ParquetStorage

D2, D3, D4, D5 = (int(datetime(2024, 12, d, tzinfo=UTC).timestamp() * 1000) for d in (2, 3, 4, 5))
T0 = D2 + 10 * 3_600_000
NOW = D5 + 12 * 3_600_000  # what the CLI takes as the current time

Page = tuple[list[Any] | None, bool | None] | int  # an int is an HTTP error status
Asked = list[tuple[int, int]]
Serve = Callable[..., Asked]


class _Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return datetime.fromtimestamp(NOW / 1000, tz=tz)


def _raw(trade_id: str | None, timestamp: int) -> dict[str, Any]:
    trade = {"timestamp": timestamp, "instrument_name": "BTC-27DEC24-100000-C", "price": 0.05}
    trade |= {"iv": 65.0, "amount": 1.0, "direction": "buy"}
    return trade if trade_id is None else {**trade, "trade_id": trade_id}


A, B, C, NO_ID = _raw("a", T0), _raw("b", T0), _raw("c", T0 + 1), _raw(None, T0)
# With pages of three, the first page ends between "c" and "d", which share a millisecond.
SPLIT_INSTANT = [_raw(i, T0 + ms) for i, ms in (("a", 0), ("b", 1), ("c", 2), ("d", 2), ("e", 3))]


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DeribitConfig:
    """Config read from the environment, as the CLI commands do."""
    env = {"CATALOG_PATH": tmp_path / "catalog", "CHECKPOINT_DIR": tmp_path / "checkpoints"}
    for name, value in {**env, "RATE_LIMIT_DELAY": 0, "MAX_RETRIES": 1, "MAX_PAGES": 100}.items():
        monkeypatch.setenv(f"DERIBIT_{name}", str(value))
    monkeypatch.setattr("deribit_data.fetcher.time.sleep", lambda _: None)
    monkeypatch.setattr(cli, "datetime", _Clock)
    return DeribitConfig.from_env()


@pytest.fixture
def serve(respx_mock: respx.MockRouter) -> Serve:
    """Fake history API: answers `script` first, then `trades`; returns the ranges requested."""

    def _serve(trades: list[Any], page_size: int = 100, script: Iterable[Page] = ()) -> Asked:
        scripted = list(script)
        asked: Asked = []

        def handler(request: httpx.Request) -> httpx.Response:
            query = request.url.params
            start, end = int(query["start_timestamp"]), int(query["end_timestamp"])
            asked.append((start, end))
            pending = [t for t in trades if start <= t["timestamp"] <= end]
            page = scripted.pop(0) if scripted else (pending[:page_size], len(pending) > page_size)
            if isinstance(page, int):
                return httpx.Response(page)
            return httpx.Response(200, json={"result": {"trades": page[0], "has_more": page[1]}})

        respx_mock.get(path__regex=r".*/get_last_trades_by_currency$").mock(side_effect=handler)
        return asked

    return _serve


def _run(command: str, *args: str) -> Result:
    return CliRunner().invoke(cli.main, [command, "--currency", "BTC", *args])


def _backfill(start: int, end: int, *args: str) -> Result:
    return _run("backfill", "--start", f"2024-12-0{start}", "--end", f"2024-12-0{end}", *args)


def _sync() -> int:
    """Run `sync` and return the number of new trades it reports."""
    result = _run("sync")
    match = re.search(r"Synced (\d+) new trades", result.output)
    assert result.exit_code == 0 and match, result.output
    return int(match[1])


def _store(cfg: DeribitConfig, trades: list[dict[str, Any]]) -> list[Path]:
    with DeribitFetcher(cfg) as fetcher:
        parsed = [fetcher._parse_trade(t)[0] for t in trades]
    return ParquetStorage(cfg.catalog_path).save_trades([t for t in parsed if t], "BTC")


def _saved(cfg: DeribitConfig) -> dict[int, list[str]]:
    """Ids in each daily file, by day of the month."""
    files = cfg.catalog_path.glob("BTC/trades/*.parquet")
    return {int(f.stem[-2:]): sorted(pq.read_table(f)["trade_id"].to_pylist()) for f in files}


def _checkpoint(cfg: DeribitConfig, save_ms: int | None = None) -> int | None:
    """Timestamp in the checkpoint on disk, if any; `save_ms` writes one first."""
    manager = CheckpointManager(cfg.checkpoint_dir)
    if save_ms:
        manager.save(manager.create_initial("BTC").update_progress(save_ms, 100, 1))
    state = manager.load("BTC")
    return state.last_timestamp_ms if state else None


FULL, LAST_MS = ([A, B], True), ([_raw("a", D3 - 1), _raw("b", D3 - 1)], True)
REORDERED = dict(reversed(NO_ID.items()))  # the same row, with its keys in another order
NEW, LAST = _raw(None, T0 + 1), _raw(None, T0 + 2)
UNCLOSED: list[tuple[list[Page], str]] = [
    ([([], True)], "empty page"),
    ([FULL, ([A], None)], "has_more True.*malformed page"),
    ([(["x"], False)], "has_more False.*malformed page"),
    ([([C, A], False)], "has_more False.*order or range"),
    ([(None, True)], "has_more True.*malformed page"),
    ([([_raw("a", D2 - 1)], False)], "order or range"),
    ([FULL, ([A, C], False)], "2 distinct ids, has_more False.*omits"),
    ([([A], True), ([A], False)], "nothing new"),
    ([([A, NO_ID], True), ([A, REORDERED], False)], "nothing new"),
    ([([A, NO_ID, NO_ID], True), ([A, NO_ID, REORDERED], False)], "nothing new"),
    ([FULL, FULL, ([A, B], False), ([], False)], "nothing new"),
    ([LAST_MS, LAST_MS, (LAST_MS[0], False)], "nothing new"),
    ([FULL, FULL, ([A], False)], "has_more False.*omits"),
    ([FULL, FULL, FULL], "one millisecond"),
    ([([_raw(str(i + n), T0 + i + n) for n in (0, 1)], True) for i in range(100)], "max_pages"),
    ([FULL, 500], "BTC 2024-12-02.*2 distinct ids, has_more True.*Max retries"),
]
NO_ID_PAGES = [  # keys in another order, one more equal copy, only such rows, all in one instant
    ([([A, NO_ID], True), ([A, REORDERED, C, NEW], True), ([C, LAST], False)], ["a", "c"]),
    ([([A, C, NEW], True), ([C, NEW, NEW], False)], ["a", "c"]),
    ([([NO_ID, NEW], True), ([NEW, LAST], True), ([LAST, _raw("d", T0 + 3)], False)], ["d"]),
    ([*[([NO_ID, NO_ID], True)] * 2, ([NO_ID, NO_ID], False), ([C], False)], ["c"]),
]


@pytest.mark.parametrize(("script", "error"), UNCLOSED)
def test_unclosed_day_is_unsaved(cfg: DeribitConfig, serve: Serve, script: Any, error: str) -> None:
    serve([], script=script)
    result = _backfill(2, 3)
    assert result.exit_code != 0 and re.search(error, str(result.exception))
    assert (_saved(cfg), _checkpoint(cfg)) == ({}, None)


@pytest.mark.parametrize(("script", "saved"), NO_ID_PAGES)
def test_no_id_never_stops_a_day(cfg: DeribitConfig, serve: Serve, script: Any, saved: Any) -> None:
    """A page must repeat the ids already served; the rows without one all go to the queue."""
    serve([], script=script)
    assert _backfill(2, 3).exit_code == 0
    assert _saved(cfg) == {2: saved}
    queued = [f.raw_data for f in DeadLetterQueue(cfg.catalog_path).load_failures("BTC")]
    assert queued == [row for page, _ in script for row in page if "trade_id" not in row]


def test_failed_backfill_resumes_from_the_last_closed_day(cfg: DeribitConfig, serve: Serve) -> None:
    x, *day3 = [_raw("x", T0), _raw("a", D3 + 5), _raw("b", D3 + 6), _raw("c", D3 + 6)]
    asked = serve([x, *day3], script=[([x], False), (day3[:2], True), 500])
    assert _backfill(2, 4).exit_code != 0
    assert (_saved(cfg), _checkpoint(cfg)) == ({2: ["x"]}, T0)
    assert _backfill(2, 4, "--resume").exit_code == 0
    assert asked[3] == (D2, D3 - 1)
    assert (_saved(cfg), _checkpoint(cfg)) == ({2: ["x"], 3: ["a", "b", "c"]}, None)


def test_old_checkpoint_restarts_from_midnight(cfg: DeribitConfig, serve: Serve) -> None:
    """Checkpoints written before this rule point inside a day that was never closed."""
    _store(cfg, [SPLIT_INSTANT[2]])
    _checkpoint(cfg, save_ms=T0 + 2)
    asked = serve(SPLIT_INSTANT, page_size=3)
    assert _backfill(2, 3, "--resume").exit_code == 0
    assert asked[0][0] == D2
    assert _saved(cfg) == {2: ["a", "b", "c", "d", "e"]}


def test_failed_sync_does_not_move_past_the_day(cfg: DeribitConfig, serve: Serve) -> None:
    x = _raw("x", T0 - 1)
    _store(cfg, [x])
    serve([x, A, B, C, _raw("d", D3)], script=[([x, A, B], True), 500])
    assert _run("sync").exit_code != 0
    assert _saved(cfg) == {2: ["x"]}
    assert _sync() == 4
    assert _saved(cfg) == {2: ["a", "b", "c", "x"], 3: ["d"]}


def test_sync_closes_one_day_at_a_time(cfg: DeribitConfig, serve: Serve) -> None:
    _store(cfg, [A])
    trades = [A, C, _raw("q", D3 + 7), _raw("r", D5 + 7)]
    asked = serve(trades, script=[([A, C], False), (trades[2:3], False), 500])
    assert _run("sync").exit_code != 0
    assert _saved(cfg) == {2: ["a", "c"], 3: ["q"]}

    assert _sync() == 1  # the 4th is empty and still asked for
    assert asked[3:] == [(D3, D4 - 1), (D4, D5 - 1), (D5, NOW)]

    trades.insert(3, _raw("late", D5 + 6))  # older than the last saved trade
    assert _sync() == 1
    assert asked[6:] == [(D5, NOW)]
    assert _saved(cfg) == {2: ["a", "c"], 3: ["q"], 5: ["late", "r"]}


@pytest.mark.parametrize("probed_b", [{}, {"price": "bad"}])
def test_full_instant_continues_after_it(cfg: DeribitConfig, serve: Serve, probed_b: Any) -> None:
    full = [_raw("a", D3 - 2), _raw("b", D3 - 2)]
    script = [(full, True), (full, True), ([full[0], {**full[1], **probed_b}], False)]
    asked = serve([*full, _raw("c", D3 - 1), _raw("d", D3)], script=script)
    assert _backfill(2, 4).exit_code == 0
    assert asked[2:4] == [(D3 - 2, D3 - 2), (D3 - 1, D3 - 1)]
    assert _saved(cfg) == {2: ["a", "b", "c"], 3: ["d"]}


@pytest.mark.parametrize("bad", [{"price": "bad"}, {"iv": "bad"}, {"instrument_name": 7}])
def test_one_valid_copy_of_a_trade_is_kept(cfg: DeribitConfig, serve: Serve, bad: Any) -> None:
    _store(cfg, [A])
    serve([A, {**B, **bad}, B, B, _raw("c", D3), _raw("c", D3)])
    assert _sync() == 2
    assert _saved(cfg) == {2: ["a", "b"], 3: ["c"]}
    assert len(DeadLetterQueue(cfg.catalog_path).load_failures("BTC")) == 1


def test_no_id_is_logged_without_a_queue(cfg: DeribitConfig, serve: Serve, caplog: Any) -> None:
    serve([NO_ID])
    day = datetime(2024, 12, 2, tzinfo=UTC)
    with DeribitFetcher(cfg) as fetcher:
        assert list(fetcher.fetch_trades_streaming("BTC", day, day.replace(hour=23))) == []
    assert "Missing trade_id" in caplog.text


def test_sync_keeps_trades_within_a_second(cfg: DeribitConfig, serve: Serve) -> None:
    """F-1418: the daily run restarted one second after the last stored trade."""
    _store(cfg, [A])
    serve([A, _raw("b", T0 + 1), _raw("c", T0 + 999), _raw("d", T0 + 1000)])
    assert (_sync(), _sync()) == (3, 0)
    assert _saved(cfg) == {2: ["a", "b", "c", "d"]}


def test_sync_fails_if_a_stored_trade_is_not_served(cfg: DeribitConfig, serve: Serve) -> None:
    (stored,) = _store(cfg, [A, B])
    before = stored.read_bytes()
    serve([A, C])
    assert "1 stored trades are not served" in str(_run("sync").exception)
    assert stored.read_bytes() == before


def test_day_without_ids_stops_sync_and_backfill(cfg: DeribitConfig, serve: Serve) -> None:
    """Without stored ids there is nothing to merge on: fail, leave the file as it is."""
    (legacy,) = _store(cfg, [A])
    table = pq.read_table(legacy)  # old reduced schema, issue #14
    pq.write_table(table.drop_columns(["trade_id", "index_price", "mark_price"]), legacy)
    before = legacy.read_bytes()
    asked = serve(SPLIT_INSTANT)
    error = str(_run("sync").exception)
    assert "#14" in error and legacy.name in error and "backfill" not in error
    assert asked == []
    assert _backfill(2, 3).exit_code != 0
    assert legacy.read_bytes() == before


def test_recovery_backfill_only_adds(cfg: DeribitConfig, serve: Serve) -> None:
    """Re-running a stored window keeps rows the API no longer serves."""
    (unserved_file, _) = _store(cfg, [_raw("x", T0 - DAY_MS), A, _raw("y", T0 + 5)])
    before = unserved_file.read_bytes()
    serve(SPLIT_INSTANT, page_size=3)
    assert _backfill(1, 3).exit_code == 0
    assert _saved(cfg) == {1: ["x"], 2: ["a", "b", "c", "d", "e", "y"]}
    assert unserved_file.read_bytes() == before


AROUND_MIDNIGHT = [_raw("a", D4 - 1), _raw("b", D4), _raw("c", D4 + 1)]
WHOLE_3, INSTANT_4 = (D3, D4 - 1), (D4, D4)
ENDS = [  # start, end, checkpoint, ranges asked, ids saved
    (3, 4, None, [WHOLE_3, INSTANT_4], {3: ["a"], 4: ["b"]}),
    (4, 4, None, [INSTANT_4], {4: ["b"]}),
    (3, 4, D4, [INSTANT_4], {3: ["a"], 4: ["b"]}),
    (3, 5, D4, [(D4, D5 - 1), (D5, D5)], {3: ["a"], 4: ["b", "c"]}),
]


@pytest.mark.parametrize("case", ENDS)
def test_end_instant_is_included(cfg: DeribitConfig, serve: Serve, case: Any) -> None:
    start, end, checkpoint, ranges, saved = case
    if checkpoint:
        _store(cfg, AROUND_MIDNIGHT[:2])
        _checkpoint(cfg, save_ms=checkpoint)
    asked = serve(AROUND_MIDNIGHT)
    assert _backfill(start, end, "--resume").exit_code == 0
    assert asked == ranges
    assert (_saved(cfg), _checkpoint(cfg)) == (saved, None)


def test_end_instant_is_included_after_a_failure(cfg: DeribitConfig, serve: Serve) -> None:
    asked = serve(AROUND_MIDNIGHT, script=[(AROUND_MIDNIGHT[:1], False), 500])
    assert _backfill(3, 4).exit_code != 0
    assert (_saved(cfg), _checkpoint(cfg)) == ({3: ["a"]}, D4 - 1)
    assert _backfill(3, 4, "--resume").exit_code == 0
    assert asked[2:] == [WHOLE_3, INSTANT_4]
    assert (_saved(cfg), _checkpoint(cfg)) == ({3: ["a"], 4: ["b"]}, None)
