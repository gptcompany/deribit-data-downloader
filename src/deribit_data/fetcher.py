"""Streaming fetcher for Deribit historical data.

Yields batches of trades instead of accumulating all in memory.
Supports checkpointing for crash recovery.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Generator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from deribit_data.models import (
    DVOLCandle,
    FailedTrade,
    OptionTrade,
    OptionType,
    TradeDirection,
)

if TYPE_CHECKING:
    from deribit_data.config import DeribitConfig
    from deribit_data.dead_letter import DeadLetterQueue

logger = logging.getLogger(__name__)


DAY_MS = 86_400_000


def _ids(trades_data: list[dict[str, Any]]) -> set[str]:
    """Ids of the served trades; a row without one has no identity to check."""
    return {str(t["trade_id"]) for t in trades_data if t.get("trade_id")}


def _trusted(answer: Any, start_ts: int, end_ts: int, served: set[str]) -> list[dict[str, Any]]:
    """The trades of one page, or RuntimeError; it must repeat the ids in `served`."""
    match answer:
        case {"result": {"trades": list(page), "has_more": bool()}}:
            if not all(isinstance(t, dict) for t in page):
                raise RuntimeError("malformed page: a trade is not an object")
        case _:
            raise RuntimeError("malformed page: trades or has_more missing")
    instants = [start_ts, *(t.get("timestamp") for t in page), end_ts]
    if any(type(ts) is not int for ts in instants) or instants != sorted(instants):
        raise RuntimeError("timestamps not integer, or out of order or range")
    if missing := served - _ids(page):
        raise RuntimeError(f"page omits {len(missing)} trades already served at {start_ts}")
    return page


class DeribitFetcher:
    """Streaming fetcher for Deribit historical data.

    Features:
    - Generator-based streaming (no RAM accumulation)
    - Configurable retry with exponential backoff
    - Rate limiting
    - DVOL index support

    Example:
        ```python
        config = DeribitConfig.from_env()
        fetcher = DeribitFetcher(config)

        # Streaming fetch
        for batch in fetcher.fetch_trades_streaming("ETH", start_date, end_date):
            storage.save_trades(batch, "ETH")
            checkpoint.save(state)
        ```
    """

    # Instrument pattern: BTC-27DEC24-100000-C
    INSTRUMENT_PATTERN = re.compile(
        r"^(?P<underlying>[A-Z]+)-"
        r"(?P<expiry>\d{1,2}[A-Z]{3}\d{2})-"
        r"(?P<strike>\d+)-"
        r"(?P<type>[CP])$"
    )

    def __init__(self, config: DeribitConfig) -> None:
        """Initialize fetcher.

        Args:
            config: Deribit configuration.
        """
        self.config = config
        self._client = httpx.Client(timeout=config.http_timeout)
        self._last_request_time: float = 0.0

    def close(self) -> None:
        """Close HTTP client."""
        self._client.close()

    def __enter__(self) -> DeribitFetcher:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _rate_limit(self) -> None:
        """Apply rate limiting between requests."""
        if self.config.rate_limit_delay > 0:
            elapsed = time.time() - self._last_request_time
            if elapsed < self.config.rate_limit_delay:
                time.sleep(self.config.rate_limit_delay - elapsed)
        self._last_request_time = time.time()

    def _request_with_backoff(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        """Make API request with exponential backoff.

        Args:
            url: API endpoint URL.
            params: Query parameters.

        Returns:
            JSON response data.

        Raises:
            RuntimeError: After max retries exceeded.
        """
        for attempt in range(self.config.max_retries):
            self._rate_limit()

            try:
                response = self._client.get(url, params=params)
                response.raise_for_status()
                result: dict[str, Any] = response.json()
                return result

            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:  # Rate limited
                    wait_time = self.config.backoff_base ** (attempt + 1)
                    logger.warning(
                        f"Rate limited, waiting {wait_time:.1f}s "
                        f"(attempt {attempt + 1}/{self.config.max_retries})"
                    )
                    time.sleep(wait_time)
                elif e.response.status_code >= 500:  # Server error
                    wait_time = self.config.backoff_base**attempt
                    logger.warning(
                        f"Server error {e.response.status_code}, retrying in {wait_time:.1f}s"
                    )
                    time.sleep(wait_time)
                elif e.response.status_code == 400:  # Bad request - may be transient
                    wait_time = self.config.backoff_base ** (attempt + 1)
                    logger.warning(
                        f"Bad request 400, retrying in {wait_time:.1f}s "
                        f"(attempt {attempt + 1}/{self.config.max_retries})"
                    )
                    time.sleep(wait_time)
                else:
                    raise

            except httpx.RequestError as e:
                wait_time = self.config.backoff_base**attempt
                logger.warning(f"Request error: {e}, retrying in {wait_time:.1f}s")
                time.sleep(wait_time)

        raise RuntimeError(f"Max retries ({self.config.max_retries}) exceeded for {url}")

    def _parse_instrument(self, instrument_name: str) -> dict[str, Any] | None:
        """Parse instrument name to extract details."""
        match = self.INSTRUMENT_PATTERN.match(instrument_name)
        if not match:
            return None

        groups = match.groupdict()

        # Parse expiry: DDMMMYY -> datetime (08:00 timezone.utc)
        try:
            expiry = datetime.strptime(groups["expiry"], "%d%b%y")
            expiry = expiry.replace(hour=8, minute=0, second=0, tzinfo=UTC)
        except ValueError:
            return None

        return {
            "underlying": groups["underlying"],
            "expiry": expiry,
            "strike": float(groups["strike"]),
            "option_type": OptionType.CALL if groups["type"] == "C" else OptionType.PUT,
        }

    def _parse_trade(self, trade_data: dict[str, Any]) -> tuple[OptionTrade | None, str | None]:
        """Parse raw trade data into OptionTrade.

        Returns:
            Tuple of (trade, error). If trade is None, error contains the reason.
        """
        instrument_name = trade_data.get("instrument_name", "")
        parsed = self._parse_instrument(str(instrument_name))
        if not parsed:
            return None, f"Invalid instrument format: {instrument_name}"

        # No substitute id: storage deduplicates on it and would merge distinct trades.
        trade_id = trade_data.get("trade_id")
        if not trade_id:
            return None, "Missing trade_id"

        try:
            # IV may be None for some trades
            iv = trade_data.get("iv")
            iv_decimal = iv / 100.0 if iv and iv > 0 else None
            trade = OptionTrade(
                trade_id=str(trade_id),
                instrument_id=instrument_name,
                timestamp=datetime.fromtimestamp(trade_data["timestamp"] / 1000, tz=UTC),
                price=float(trade_data["price"]),
                iv=iv_decimal,
                amount=float(trade_data["amount"]),
                direction=TradeDirection(trade_data["direction"]),
                underlying=parsed["underlying"],
                strike=parsed["strike"],
                expiry=parsed["expiry"],
                option_type=parsed["option_type"],
                index_price=trade_data.get("index_price"),
                mark_price=trade_data.get("mark_price"),
            )
            return trade, None
        except (KeyError, ValueError, TypeError, OverflowError) as e:
            return None, f"Parse error: {e}"

    def fetch_trades_streaming(
        self,
        currency: str,
        start_date: datetime,
        end_date: datetime,
        resume_from_ms: int | None = None,
        dead_letter_queue: DeadLetterQueue | None = None,
        stored_ids: frozenset[str] = frozenset(),
    ) -> Generator[list[OptionTrade], None, None]:
        """Fetch trades as a generator (streaming).

        Yields one UTC day at a time, once read to its end. A day that cannot be raises
        RuntimeError and yields nothing: the next run reads it again from midnight.

        Args:
            currency: Currency (BTC, ETH).
            start_date: Start date (timezone.utc), read from its midnight.
            end_date: End date (timezone.utc), instant included.
            resume_from_ms: Resume from the midnight of this timestamp (milliseconds).
            dead_letter_queue: Optional DLQ for failed trade parsing.
            stored_ids: Ids saved for the first day: they must be served and are not yielded.

        Yields:
            Batches of OptionTrade objects.
        """
        start_ts = int(start_date.timestamp() * 1000)
        end_ts = int(end_date.timestamp() * 1000)

        # Resume from checkpoint if provided
        if resume_from_ms and resume_from_ms > start_ts:
            start_ts = resume_from_ms
            logger.info(f"Resuming from timestamp {resume_from_ms}")

        for day_ts in range(start_ts - start_ts % DAY_MS, end_ts + 1, DAY_MS):
            rows = self._read_window(currency, day_ts, min(day_ts + DAY_MS - 1, end_ts), stored_ids)
            batch = self._accept(currency, rows, set(stored_ids), dead_letter_queue)
            stored_ids = frozenset()
            if batch:
                yield batch

    def _read_page(self, currency: str, start_ts: int, end_ts: int) -> dict[str, Any]:
        """The answer for one page, still to be checked."""
        url = f"{self.config.base_url}/get_last_trades_by_currency"
        params: dict[str, Any] = {
            "currency": currency,
            "kind": "option",
            "count": self.config.batch_size,
            "include_old": "true",
            "sorting": "asc",
            "start_timestamp": start_ts,
            "end_timestamp": end_ts,
        }
        return self._request_with_backoff(url, params)

    def _read_window(
        self, currency: str, start_ts: int, end_ts: int, stored_ids: frozenset[str]
    ) -> list[dict[str, Any]]:
        """All the trades served in a window, repeated copies included, or RuntimeError.

        Each page restarts from the last instant, included: it may have more trades. When one
        instant fills the page, a probe of that instant alone must prove it complete.
        """
        day = f"{currency} {datetime.fromtimestamp(start_ts / 1000, tz=UTC):%Y-%m-%d}"
        trades_data: list[dict[str, Any]] = []
        edge: list[dict[str, Any]] = []  # rows of the last page at start_ts, served again
        has_more: bool | None = None
        owed = probing = False  # owed: after has_more true, a new trade must come
        try:
            for _ in range(self.config.max_pages):
                upper = start_ts if probing else end_ts
                match answer := self._read_page(currency, start_ts, upper):
                    case {"result": {"has_more": bool(received)}}:
                        has_more = received  # the error reports it for a refused page too
                page = _trusted(answer, start_ts, upper, _ids(edge))
                no_id = [t for t in page if not _ids([t])]  # equal rows are distinct trades
                if _ids(page) - _ids(edge) or any(no_id.count(t) > edge.count(t) for t in no_id):
                    owed = False
                trades_data += page
                if has_more:
                    if not page:
                        raise RuntimeError("empty page with has_more true")
                    if probing:
                        raise RuntimeError(f"one millisecond ({start_ts}) fills a page")
                    last_ts = page[-1]["timestamp"]
                    owed, probing, start_ts = True, last_ts == start_ts, last_ts
                    edge = [t for t in page if t["timestamp"] == last_ts]
                elif probing and start_ts < end_ts:
                    probing, start_ts, edge = False, start_ts + 1, []
                elif owed:
                    raise RuntimeError("nothing new after has_more true")
                elif missing := stored_ids - _ids(trades_data):
                    raise RuntimeError(f"{len(missing)} stored trades are not served")
                else:
                    logger.info(f"{day}: closed, {len(trades_data)} rows served")
                    return trades_data
            raise RuntimeError(f"max_pages ({self.config.max_pages}) reached")
        except (RuntimeError, ValueError, httpx.HTTPError) as e:
            state = f"{len(_ids(trades_data))} distinct ids, has_more {has_more}"
            raise RuntimeError(f"{day}: not closed, not saved; {state}: {e}") from e

    def _accept(
        self, currency: str, rows: list[dict[str, Any]], seen: set[str], dlq: DeadLetterQueue | None
    ) -> list[OptionTrade]:
        """Valid trades not in `seen`, once each: a malformed copy does not hide a valid one."""
        batch: list[OptionTrade] = []
        for row in rows:
            if _ids([row]) & seen:
                continue
            trade, error = self._parse_trade(row)
            if trade:
                batch.append(trade)
                seen.add(trade.trade_id)
            elif error and dlq:
                dlq.add(FailedTrade(raw_data=row, error=error, currency=currency))
            else:
                logger.warning(f"Discarded {currency} trade: {error} ({row})")
        return batch

    def fetch_dvol(
        self,
        currency: str,
        start_date: datetime,
        end_date: datetime,
        resolution: int = 3600,
    ) -> list[DVOLCandle]:
        """Fetch DVOL (Deribit Volatility Index) data with pagination.

        Deribit DVOL API returns the most recent data first and uses a
        continuation token for backward pagination.

        Args:
            currency: Currency (BTC, ETH).
            start_date: Start date (timezone.utc).
            end_date: End date (timezone.utc).
            resolution: Candle resolution in seconds (default: 1 hour).

        Returns:
            List of DVOLCandle objects sorted by timestamp ascending.
        """
        # DVOL endpoint on main API
        url = "https://www.deribit.com/api/v2/public/get_volatility_index_data"

        start_ts = int(start_date.timestamp() * 1000)
        current_end_ts = int(end_date.timestamp() * 1000)

        all_candles: list[DVOLCandle] = []
        page = 0
        max_pages = 100  # Safety limit (~100K candles max)

        while page < max_pages:
            params = {
                "currency": currency,
                "start_timestamp": start_ts,
                "end_timestamp": current_end_ts,
                "resolution": resolution,
            }

            response = self._request_with_backoff(url, params)
            result = response.get("result", {})
            data = result.get("data", [])
            continuation = result.get("continuation")

            if not data:
                break

            batch_candles: list[DVOLCandle] = []
            for row in data:
                # row format: [timestamp, open, high, low, close]
                try:
                    candle = DVOLCandle(
                        timestamp=datetime.fromtimestamp(row[0] / 1000, tz=UTC),
                        open=float(row[1]),
                        high=float(row[2]),
                        low=float(row[3]),
                        close=float(row[4]),
                    )
                    batch_candles.append(candle)
                except (IndexError, ValueError, TypeError) as e:
                    logger.debug(f"Failed to parse DVOL candle: {e}")

            if not batch_candles:
                break

            all_candles.extend(batch_candles)
            page += 1

            logger.info(
                f"DVOL page {page}: fetched {len(batch_candles)} candles, total {len(all_candles)}"
            )

            # Use continuation token as new end_timestamp for backward pagination
            if not continuation or continuation <= start_ts:
                break

            current_end_ts = continuation

        # Sort by timestamp ascending (data comes newest-first)
        all_candles.sort(key=lambda c: c.timestamp)

        logger.info(f"Fetched {len(all_candles)} DVOL candles for {currency}")
        return all_candles

    def get_currencies(self) -> list[str]:
        """Get available currencies.

        Returns:
            List of currency codes.
        """
        url = f"{self.config.base_url}/get_currencies"
        response = self._request_with_backoff(url, {})
        result = response.get("result", [])
        return [c.get("currency", "") for c in result if c.get("currency")]
