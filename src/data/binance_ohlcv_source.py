"""
Binance OHLCV Data Source
Provides archive-first Binance USD-M history with CCXT fallback and direct CCXT access.
"""

import io
import logging
import pandas as pd
import ccxt
import requests
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from typing import Optional
import json
try:
    from src.exchange.config import load_config
except Exception:
    # Fallback: simple loader from repo config.json
    def load_config(config_path: str = 'config.json'):
        import json, os
        if os.path.exists(config_path):
            with open(config_path, 'r') as f:
                return json.load(f)
        return {}
import os

logger = logging.getLogger(__name__)

ARCHIVE_BASE_URL = 'https://data.binance.vision/data/futures/um'
ARCHIVE_START = (2019, 9)
ARCHIVE_REQUEST_PAUSE = 0.2
ARCHIVE_HTTP_RETRIES = 3
ARCHIVE_NETWORK_RETRIES = 6
BINANCE_API_RETRIES = 3
BINANCE_API_BACKOFF_BASE_SECONDS = 2
BINANCE_API_BACKOFF_MAX_SECONDS = 60


class BinanceOHLCVDataSource:
    """Fetches Binance OHLCV through CCXT, with an archive-first USD-M path."""

    ARCHIVE_REFRESH_DAYS = 90
    
    def __init__(self, api_key: Optional[str] = None, api_secret: Optional[str] = None, market_type: str = 'spot'):
        """Initialize Binance CCXT client for futures or spot"""
        # Load credentials from parameters, env, or central config loader
        self.api_key = api_key or os.environ.get('BINANCE_API_KEY')
        self.api_secret = api_secret or os.environ.get('BINANCE_API_SECRET')
        if not self.api_key or not self.api_secret:
            try:
                config = load_config()
                self.api_key = self.api_key or config.get('binance_api_key')
                self.api_secret = self.api_secret or config.get('binance_api_secret')
            except Exception as e:
                logger.warning(f'Could not load Binance API credentials from central config loader: {e}')        
        # Treat placeholder strings as None for public API access
        if self.api_key and ('YOUR_' in self.api_key.upper() or self.api_key == ''):
            self.api_key = None
        if self.api_secret and ('YOUR_' in self.api_secret.upper() or self.api_secret == ''):
            self.api_secret = None        
        self.market_type = market_type
        config = {
            'apiKey': self.api_key,  # None = public API access (no auth required for OHLCV)
            'secret': self.api_secret,  # None = public API access
            'enableRateLimit': True,
            'options': {
                'defaultType': market_type,  # 'future' for USDT-M futures, 'spot' for spot
            },
        }
        self.exchange = ccxt.binance(config)  # type: ignore
        logger.info(f"Initialized BinanceOHLCVDataSource for {market_type}")

    @staticmethod
    def _archive_symbol_variants(symbol: str) -> list[str]:
        base = symbol.strip().upper().split('/', 1)[0]
        if base.endswith('USDT'):
            base = base[:-4]

        variants = [f'{base}USDT']
        if not base.startswith('1000'):
            variants.append(f'1000{base}USDT')
        return list(dict.fromkeys(variants))

    @staticmethod
    def _archive_interval(timeframe: str) -> str:
        return '1mo' if timeframe in ('1M', '1mo') else timeframe

    @staticmethod
    def merge_candles(*frames: pd.DataFrame) -> pd.DataFrame:
        valid_frames = [frame.copy() for frame in frames if frame is not None and not frame.empty]
        if not valid_frames:
            return pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])

        normalized = []
        for frame in valid_frames:
            frame['timestamp'] = pd.to_datetime(frame['timestamp'], errors='coerce', utc=True)
            frame = frame.dropna(subset=['timestamp'])
            frame['timestamp'] = (
                frame['timestamp'].dt.tz_localize(None).dt.strftime('%Y-%m-%d %H:%M:%S')
            )
            normalized.append(frame)

        merged = (
            pd.concat(normalized, ignore_index=True)
            .drop_duplicates('timestamp', keep='last')
            .sort_values('timestamp')
        )
        return merged[['timestamp', 'open', 'high', 'low', 'close', 'volume']].reset_index(drop=True)

    @staticmethod
    def _download_archive_file(url: str) -> bytes | None:
        retryable_statuses = {429, 500, 502, 503, 504}
        for attempt in range(ARCHIVE_NETWORK_RETRIES + 1):
            time.sleep(ARCHIVE_REQUEST_PAUSE)
            try:
                response = requests.get(url, timeout=60)
            except (requests.ConnectionError, requests.Timeout):
                if attempt == ARCHIVE_NETWORK_RETRIES:
                    raise
                time.sleep(min(120, 10 * 2 ** attempt))
                continue

            if response.status_code == 200:
                return response.content
            if response.status_code == 404:
                return None
            if response.status_code in retryable_statuses and attempt < ARCHIVE_HTTP_RETRIES:
                time.sleep(min(60, 10 * 2 ** attempt))
                continue
            response.raise_for_status()

        raise RuntimeError(f'Archive request did not complete: {url}')

    @staticmethod
    def _read_archive_zip(content: bytes) -> pd.DataFrame:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            csv_files = [name for name in archive.namelist() if not name.endswith('/')]
            if not csv_files:
                raise ValueError('Binance archive zip contains no CSV file')
            with archive.open(csv_files[0]) as csv_file:
                frame = pd.read_csv(csv_file, header=None, usecols=range(6))

        frame.columns = ['open_time', 'open', 'high', 'low', 'close', 'volume']
        return frame.apply(pd.to_numeric, errors='coerce').dropna()

    @staticmethod
    def _archive_months(start: tuple[int, int], today: date):
        year, month = start
        while (year, month) <= (today.year, today.month):
            yield year, month
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)

    def _fetch_archive_series(
        self,
        symbol: str,
        timeframe: str,
        start: tuple[int, int] = ARCHIVE_START,
        today: date | None = None,
    ) -> pd.DataFrame:
        today = today or datetime.now(timezone.utc).date()
        interval = self._archive_interval(timeframe)
        previous_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
        yesterday = today - timedelta(days=1)

        for archive_symbol in self._archive_symbol_variants(symbol):
            frames = []
            for year, month in self._archive_months(start, today):
                month_start = date(year, month, 1)
                monthly_url = (
                    f'{ARCHIVE_BASE_URL}/monthly/klines/{archive_symbol}/{interval}/'
                    f'{archive_symbol}-{interval}-{year}-{month:02d}.zip'
                )
                content = self._download_archive_file(monthly_url)
                if content is not None:
                    frames.append(self._read_archive_zip(content))
                    continue

                if month_start >= previous_month:
                    day = month_start
                    while day.month == month and day <= yesterday:
                        daily_url = (
                            f'{ARCHIVE_BASE_URL}/daily/klines/{archive_symbol}/{interval}/'
                            f'{archive_symbol}-{interval}-{day:%Y-%m-%d}.zip'
                        )
                        content = self._download_archive_file(daily_url)
                        if content is not None:
                            frames.append(self._read_archive_zip(content))
                        day += timedelta(days=1)

            if frames:
                frame = (
                    pd.concat(frames, ignore_index=True)
                    .drop_duplicates('open_time')
                    .sort_values('open_time')
                )
                open_time = frame['open_time'].astype('int64')
                open_time_ms = open_time.where(open_time < 10**14, open_time // 1000)
                timestamps = (
                    pd.to_datetime(open_time_ms, unit='ms', utc=True)
                    .dt.tz_localize(None)
                    .dt.strftime('%Y-%m-%d %H:%M:%S')
                )
                return pd.DataFrame({
                    'timestamp': timestamps.to_numpy(),
                    'open': frame['open'].to_numpy(),
                    'high': frame['high'].to_numpy(),
                    'low': frame['low'].to_numpy(),
                    'close': frame['close'].to_numpy(),
                    'volume': frame['volume'].to_numpy(),
                })

        return pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])

    def fetch_historical_data_archive_first(
        self,
        symbol: str,
        timeframe: str = '1h',
    ) -> pd.DataFrame:
        """Fetch full Binance USD-M history from the public archive, with CCXT fallback."""
        if self.market_type != 'future':
            logger.info("Binance archive supports USD-M futures; using CCXT for spot data")
            frame = self.fetch_historical_data(symbol, timeframe)
            frame.attrs['binance_archive'] = False
            return frame

        try:
            frame = self._fetch_archive_series(symbol, timeframe)
        except Exception as error:
            logger.warning(
                f"Binance archive failed for {symbol} ({timeframe}); "
                f"falling back to CCXT: {error}"
            )
            frame = pd.DataFrame()

        if not frame.empty:
            try:
                recent = self.fetch_historical_data(symbol, timeframe)
                if not recent.empty:
                    frame = self.merge_candles(frame, recent)
                else:
                    logger.warning(
                        f"CCXT returned no recent candles for {symbol} ({timeframe}); "
                        "keeping archive history"
                    )
            except Exception as error:
                logger.warning(
                    f"CCXT recent-data update failed for {symbol} ({timeframe}); "
                    f"keeping archive history: {error}"
                )
            frame.attrs['binance_archive'] = True
            logger.info(
                f"Loaded {len(frame)} candles for {symbol} ({timeframe}) from Binance archive"
            )
            return frame

        logger.warning(
            f"No Binance archive candles for {symbol} ({timeframe}); falling back to CCXT"
        )
        fallback = self.fetch_historical_data(symbol, timeframe)
        fallback.attrs['binance_archive'] = False
        if fallback.empty:
            logger.error(
                f"Binance archive and CCXT fallback both returned no candles for "
                f"{symbol} ({timeframe})"
            )
        return fallback
    
    def fetch_historical_data(
        self,
        symbol: str,
        timeframe: str = '1h',
        limit: int = 1000,
        since: Optional[int] = None
    ) -> pd.DataFrame:
        """
        Fetch historical OHLCV data directly from CCXT.
        
        Args:
            symbol: Trading pair (e.g., 'BTC/USDT:USDT' or 'BTC/USDC')
            timeframe: Timeframe ('1m', '5m', '15m', '1h', '4h', etc.)
            limit: Number of candles to fetch (max 1500 for Binance)
            since: Timestamp in milliseconds (optional)
        
        Returns:
            DataFrame with columns: timestamp, open, high, low, close, volume
        """
        try:
            # Convert symbol format if needed (BTC -> BTC/USDT or BTC/USDC)
            if '/' not in symbol:
                if self.market_type == 'future':
                    if not symbol.endswith('USDT'):
                        symbol = f"{symbol}/USDT"
                elif self.market_type == 'spot':
                    if not symbol.endswith('USDC'):
                        symbol = f"{symbol}/USDC"
            
            logger.debug(f"Fetching Binance data for {symbol} ({timeframe}), limit={limit}")
            
            retryable_errors = (
                ccxt.NetworkError,
                ccxt.RateLimitExceeded,
                ccxt.DDoSProtection,
            )
            for attempt in range(BINANCE_API_RETRIES + 1):
                try:
                    ohlcv = self.exchange.fetch_ohlcv(
                        symbol=symbol,
                        timeframe=timeframe,
                        limit=min(limit, 1500),  # Binance max is 1500
                        since=since
                    )
                    break
                except retryable_errors as error:
                    if attempt == BINANCE_API_RETRIES:
                        raise
                    delay = min(
                        BINANCE_API_BACKOFF_MAX_SECONDS,
                        BINANCE_API_BACKOFF_BASE_SECONDS * 2 ** attempt,
                    )
                    logger.warning(
                        f"Temporary Binance API failure for {symbol} ({timeframe}); "
                        f"retry {attempt + 1}/{BINANCE_API_RETRIES} in {delay}s: {error}"
                    )
                    time.sleep(delay)
            
            if not ohlcv:
                logger.warning(f"No OHLCV data returned for {symbol} ({timeframe})")
                return pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            
            # Convert to DataFrame
            df = pd.DataFrame(
                ohlcv,
                columns=['timestamp', 'open', 'high', 'low', 'close', 'volume']
            )
            
            # Convert timestamp from milliseconds to datetime
            df['timestamp'] = pd.to_datetime(df['timestamp'], unit='ms')
            
            # Ensure numeric types
            for col in ['open', 'high', 'low', 'close', 'volume']:
                df[col] = pd.to_numeric(df[col], errors='coerce')
            
            # Remove any rows with NaN values
            df = df.dropna()
            
            logger.info(f"Successfully fetched {len(df)} candles for {symbol} ({timeframe})")
            return df
            
        except Exception as e:
            logger.error(f"Error fetching Binance data for {symbol} ({timeframe}): {e}")
            return pd.DataFrame(columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
    
    def get_available_timeframes(self) -> list:
        """Get list of supported timeframes for Binance"""
        return ['1m', '3m', '5m', '15m', '30m', '1h', '2h', '4h', '6h', '8h', '12h', '1d', '3d', '1w']
    
    def validate_symbol(self, symbol: str) -> bool:
        """Check if symbol is available on Binance futures"""
        try:
            # Convert symbol format if needed
            if '/' not in symbol:
                if not symbol.endswith('USDT'):
                    symbol = f"{symbol}/USDT"
            
            markets = self.exchange.load_markets()
            return symbol in markets and markets[symbol].get('future', False)
        except Exception as e:
            logger.error(f"Error validating symbol {symbol}: {e}")
            return False
