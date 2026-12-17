# Crypto Arbitrage Monitor (CCEX)

Real-time WebSocket scanner built in Python to detect cross-exchange price spreads using order book depth and Polars data storage.

## Features

- **Live WebSocket Streaming**: Connects via `ccxt.pro` to watch order book updates across multiple crypto exchanges at once.
- **VWAP Execution Pricing**: Simulates a `500 USDT` trade across top order book levels to verify real liquidity before logging a spread.
- **Volume & Spread Filters**: Ignores low-volume markets under `100,000 USDT` daily and keeps spreads between `0.30%` and `3.50%`.
- **Async Parquet Storage**: Flushes detected spreads to disk every 5 seconds and compacts batch files into an archive using background threads.

## Setup & Run

```bash
git clone https://github.com/vito69/ccex.git
cd ccex
pip install -r requirements.txt
python ccex_ws.py
```

## Data Analysis

Once the scanner logs spreads into the `history_parquet_ws/` directory, run the analysis script to inspect pair summaries, top spreads, and a 24-hour UTC activity heatmap:

```bash
python analyze.py
```

## Key Settings (`ccex_ws.py`)

- `PAIRS`: Target markets to monitor (`BTC/USDT`, `ETH/USDT`, `SOL/USDT`, `XRP/USDT`, `BNB/USDT`).
- `MIN_PROFIT` / `MAX_PROFIT`: Gross spread boundaries set to `0.30%` and `3.50%`.
- `TARGET_TRADE_USDT`: Order size (`500.0`) used for effective price calculation.
- `MIN_24H_VOLUME_USDT`: Minimum 24-hour market volume (`100_000`).
- `ccex.csv`: Plain text list of supported exchange IDs; generated automatically if missing.

## Disclaimer

For educational and research purposes only. Does not factor in trading fees, withdrawal costs, or transfer delays. Not financial advice.
