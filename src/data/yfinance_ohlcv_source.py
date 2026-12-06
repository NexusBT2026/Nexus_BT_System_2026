"""
YFinance OHLCV Data Source
Provides clean interface for fetching stock/ETF OHLCV data via yfinance.
Completely free — no API key required.
"""

import logging
import time

import pandas as pd
import requests
import yfinance as yf
from typing import Any, Optional
from yfinance.exceptions import YFRateLimitError

try:
    from curl_cffi.requests.exceptions import RequestException as CurlRequestException
except ImportError:
    CurlRequestException = requests.exceptions.RequestException

logger = logging.getLogger(__name__)

YFINANCE_MAX_RETRIES = 3
YFINANCE_BACKOFF_BASE_SECONDS = 2
YFINANCE_BACKOFF_MAX_SECONDS = 60
YFINANCE_RETRYABLE_ERRORS = (
    YFRateLimitError,
    CurlRequestException,
    requests.exceptions.RequestException,
    TimeoutError,
    ConnectionError,
)

# Map Nexus timeframe strings to yfinance interval strings
TIMEFRAME_MAP = {
    '1m':  '1m',
    '5m':  '5m',
    '15m': '15m',
    '30m': '30m',
    '1h':  '60m',
    '1d':  '1d',
    '1w':  '1wk',
}

# Yahoo limits intraday history; daily and weekly intervals can request all available history.
PERIOD_MAP = {
    '1m':  '7d',    # yfinance max for 1m data
    '5m':  '60d',   # yfinance max for sub-daily intervals
    '15m': '60d',
    '30m': '60d',
    '60m': '730d',  # ~2 years for hourly
    '1d':  'max',
    '1wk': 'max',
}

class YFinanceOHLCVDataSource:
    """Fetches OHLCV data from Yahoo Finance via yfinance — completely free, no API key required."""

    def __init__(self):
        logger.info("Initialized YFinanceOHLCVDataSource (free, no auth required)")

    @staticmethod
    def _limit_intraday_start(interval: str, start: pd.Timestamp) -> pd.Timestamp:
        period = PERIOD_MAP.get(interval, '')
        if not period.endswith('d'):
            return start
        max_days = int(period[:-1])

        earliest_allowed = (
            pd.Timestamp.now(tz='UTC').normalize()
            - pd.Timedelta(days=max_days - 1)
        )
        if start < earliest_allowed:
            logger.info(
                f"[YFINANCE] {interval} history is limited to about {max_days} days; "
                f"adjusting start from {start} to {earliest_allowed}"
            )
            return earliest_allowed
        return start

    def fetch_historical_data(
        self,
        symbol: str,
        timeframe: str = '1d',
        limit: Optional[int] = None,
        since: Optional[int] = None
    ) -> pd.DataFrame:
        """
        Fetch historical OHLCV data from Yahoo Finance.

        Args:
            symbol: Ticker symbol (e.g., 'AAPL', 'MSFT', 'SPY')
            timeframe: Nexus timeframe string ('1m', '5m', '15m', '30m', '1h', '1d', '1w')
            limit: Unused — yfinance uses period-based fetching
            since: Start timestamp in milliseconds (optional)

        Returns:
            DataFrame with columns: timestamp, open, high, low, close, volume
        """
        interval = TIMEFRAME_MAP.get(timeframe)
        if interval is None:
            logger.warning(f"[YFINANCE] Unsupported timeframe '{timeframe}' for {symbol}")
            return pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])

        period = PERIOD_MAP.get(interval, 'max')

        try:
            ticker = yf.Ticker(symbol)
            history_options: dict[str, Any] = {
                'interval': interval,
                # Preserve the adjusted OHLC behavior the current fetcher gets by default.
                'auto_adjust': True,
                'actions': False,
                'timeout': 30,
            }
            if since is not None:
                start_dt = pd.Timestamp(since, unit='ms', tz='UTC')
                history_options['start'] = self._limit_intraday_start(interval, start_dt)
            else:
                history_options['period'] = period

            for attempt in range(YFINANCE_MAX_RETRIES + 1):
                try:
                    df = ticker.history(**history_options, raise_errors=True)
                    break
                except YFINANCE_RETRYABLE_ERRORS as error:
                    if attempt == YFINANCE_MAX_RETRIES:
                        raise
                    delay = min(
                        YFINANCE_BACKOFF_MAX_SECONDS,
                        YFINANCE_BACKOFF_BASE_SECONDS * 2 ** attempt,
                    )
                    logger.warning(
                        f"[YFINANCE] Temporary request failure for {symbol} "
                        f"({timeframe}); retry {attempt + 1}/{YFINANCE_MAX_RETRIES} "
                        f"in {delay}s: {error}"
                    )
                    time.sleep(delay)

            if df is None or df.empty:
                logger.warning(f"[YFINANCE] No data returned for {symbol} ({timeframe})")
                return pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])

            # Reset index so the datetime index becomes a regular column
            df = df.reset_index()

            # Daily data uses 'Date'; intraday uses 'Datetime'
            if 'Datetime' in df.columns:
                df = df.rename(columns={'Datetime': 'timestamp'})
            elif 'Date' in df.columns:
                df = df.rename(columns={'Date': 'timestamp'})

            # Normalize to lowercase OHLCV column names
            df = df.rename(columns={
                'Open': 'open',
                'High': 'high',
                'Low': 'low',
                'Close': 'close',
                'Volume': 'volume',
            })

            # Keep only the columns we need
            df = df[['timestamp', 'open', 'high', 'low', 'close', 'volume']].copy()

            # Ensure numeric types
            for col in ['open', 'high', 'low', 'close', 'volume']:
                df[col] = pd.to_numeric(df[col], errors='coerce')

            # Drop rows with NaN OHLC values
            df = df.dropna(subset=['open', 'high', 'low', 'close'])

            # Strip timezone info for consistency with other data sources
            if hasattr(df['timestamp'], 'dt') and df['timestamp'].dt.tz is not None:
                df['timestamp'] = df['timestamp'].dt.tz_localize(None)

            logger.info(f"[YFINANCE] Fetched {len(df)} candles for {symbol} ({timeframe})")
            return df

        except Exception as e:
            logger.error(f"[YFINANCE] Error fetching data for {symbol} ({timeframe}): {e}")
            return pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])

    def get_available_timeframes(self) -> list:
        """Get list of supported Nexus timeframe strings for yfinance."""
        return list(TIMEFRAME_MAP.keys())

    def validate_symbol(self, symbol: str) -> bool:
        """Check if a ticker symbol has data available on Yahoo Finance."""
        try:
            ticker = yf.Ticker(symbol)
            df = ticker.history(period='5d', interval='1d')
            return df is not None and not df.empty
        except Exception:
            return False
