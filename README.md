# Multi-Pair Crypto Arbitrage Monitor (CCEX)

An asynchronous Python script for real-time cryptocurrency market monitoring and detecting arbitrage opportunities across multiple trading pairs (**BTC/USDT**, **ETH/USDT**, **SOL/USDT**, **XRP/USDT**, **BNB/USDT**) and dozens of exchanges simultaneously.

## Key Features
- **Multi-Pair Concurrent Scanning (`asyncio`)** – Reuses single exchange sessions to query multiple trading pairs in parallel with semaphore rate-limit protection, completing full multi-market scans in just a few seconds.
- **Smart Spread Filtering** – Filters out micro-spreads consumed by trading fees (`< 0.3%`) as well as unrealistic price spikes caused by suspended wallets or low liquidity (`> 3.0%`).
- **Automated History Logging** – Logs valid opportunities with UTC timestamps and pair identifiers to `exchen2.csv` and displays a live **TOP 10** ranking across all pairs and exchanges.
- **Self-Healing Configuration** – Supports both comma-separated and newline-separated exchange lists, and automatically generates a default `ccex.csv` file if missing.

## Tech Stack
- **Python 3.10+** – Core programming language.
- **CCXT (`ccxt.async_support`)** – Unified API library for connecting to cryptocurrency exchanges.
- **Asyncio** – Asynchronous I/O with semaphores and timeout protection for safe parallel requests.
- **Pandas** – Data processing, multi-pair statistical aggregation, and CSV file handling.

## Installation & Usage

1. **Clone the repository:**
   ```bash
   git clone https://github.com/vito69/ccex.git
   cd ccex
   ```

2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Run the scanner:**
   ```bash
   python ccex.py
   ```
   *(Press `Ctrl + C` at any time to safely stop the script.)*

## Configuration
You can easily customize the scanner parameters at the top of `ccex.py`:
- `PAIRS` – List of target trading pairs (default: `["BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT", "BNB/USDT"]`).
- `MIN_PROFIT` / `MAX_PROFIT` – Accepted gross profit range in percentage (default: `0.3` – `3.0`).
- `MAX_CONCURRENT_PER_EXCHANGE` – Semaphore limit for simultaneous requests per exchange (default: `3`).
- `ccex.csv` – List of CCXT-supported exchange IDs (one per line or comma-separated).

## Disclaimer
This project is for educational and analytical purposes only. It does not account for exchange-specific maker/taker fees, network withdrawal fees, or order book slippage. Nothing in this repository constitutes financial or investment advice.
