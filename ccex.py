import asyncio
import os
from datetime import datetime, timezone
from time import perf_counter
import ccxt.async_support as ccxt
import pandas as pd

# Lista skanowanych par kryptowalut
PAIRS = [
    "BTC/USDT",
    "ETH/USDT",
    "SOL/USDT",
    "XRP/USDT",
    "BNB/USDT",
]

INPUT_FILE = "ccex.csv"
OUTPUT_FILE = "exchen2.csv"

# Filtry opłacalności (w procentach)
MIN_PROFIT = 0.3   # Odrzuca okazje poniżej 0.3% (zjedzone przez prowizje)
MAX_PROFIT = 3.0   # Odrzuca okazje powyżej 3.0% (zazwyczaj zablokowane portfele)

# Maksymalna liczba jednoczesnych zapytań do jednej giełdy (ochrona przed banem IP)
MAX_CONCURRENT_PER_EXCHANGE = 3

# Domyślna lista 28 aktywnych giełd (tworzona automatycznie, jeśli brak ccex.csv)
DEFAULT_EXCHANGES = [
    "ascendex", "bequant", "bigone", "binance", "bingx",
    "bitfinex", "bitget", "bitmart", "bitmex", "bitrue",
    "bitstamp", "bybit", "cex", "coinex", "cryptocom",
    "deribit", "digifinex", "exmo", "gate", "gemini",
    "htx", "kraken", "kucoin", "mexc", "okx",
    "phemex", "poloniex", "whitebit"
]


def load_exchanges(filename: str) -> list[str]:
    """Wczytuje listę giełd z pliku CSV lub tworzy domyślny plik, jeśli nie istnieje."""
    if not os.path.isfile(filename):
        with open(filename, "w", encoding="utf-8") as f:
            f.write("\n".join(DEFAULT_EXCHANGES) + "\n")
        return DEFAULT_EXCHANGES

    with open(filename, "r", encoding="utf-8") as f:
        content = f.read().replace("\n", ",").replace("\r", ",")
        return list(dict.fromkeys([ex.strip().lower() for ex in content.split(",") if ex.strip()]))


async def fetch_pair_for_exchange(
    exchange: ccxt.Exchange,
    exchange_id: str,
    pair: str,
    semaphore: asyncio.Semaphore,
) -> dict | None:
    """Pobiera cenę pojedynczej pary na danej giełdzie z kontrolą limitu zapytań."""
    async with semaphore:
        try:
            ticker = await exchange.fetch_ticker(pair)
            ask = ticker.get("ask")
            bid = ticker.get("bid")

            if ask is not None and bid is not None and ask > 0 and bid > 0:
                return {
                    "pair": pair,
                    "exchange": exchange_id,
                    "ask": float(ask),
                    "bid": float(bid),
                }
        except Exception:
            pass
    return None


async def fetch_all_pairs_from_exchange(exchange_id: str, pairs: list[str]) -> list[dict]:
    """Otwiera jedną sesję dla giełdy i pobiera wszystkie pary równolegle."""
    if not hasattr(ccxt, exchange_id):
        return []

    exchange_class = getattr(ccxt, exchange_id)
    exchange = exchange_class({"enableRateLimit": True, "timeout": 10000})
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_PER_EXCHANGE)

    try:
        tasks = [
            fetch_pair_for_exchange(exchange, exchange_id, pair, semaphore)
            for pair in pairs
        ]
        results = await asyncio.gather(*tasks)
        return [res for res in results if res is not None]
    finally:
        await exchange.close()


async def scan_market(exchanges: list[str], pairs: list[str]) -> list[dict]:
    """Skanuje wszystkie giełdy i wszystkie pary jednocześnie."""
    tasks = [fetch_all_pairs_from_exchange(ex, pairs) for ex in exchanges]
    nested_results = await asyncio.gather(*tasks)
    # Spłaszczenie listy list do jednej listy wyników
    return [item for sublist in nested_results for item in sublist]


async def main():
    exchanges = load_exchanges(INPUT_FILE)
    print(f"Załadowano {len(exchanges)} giełd z pliku {INPUT_FILE}.")
    print(f"Skanowane pary ({len(PAIRS)}): {', '.join(PAIRS)}")
    print(f"Filtr zysku: {MIN_PROFIT}% - {MAX_PROFIT}%\n")

    while True:
        start = perf_counter()
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        data = await scan_market(exchanges, PAIRS)

        if not data:
            print(f"[{now_utc} UTC] Brak danych z giełd, ponawiam próbę...")
            await asyncio.sleep(5)
            continue

        all_df = pd.DataFrame(data)
        cycle_results = []
        valid_opportunities = []

        # Analizujemy każdą parę walutową osobno
        for pair in PAIRS:
            pair_df = all_df[all_df["pair"] == pair].set_index("exchange")
            if len(pair_df) < 2:
                continue

            best_ask_ex = pair_df["ask"].idxmin()
            best_ask_val = pair_df.loc[best_ask_ex, "ask"]

            best_bid_ex = pair_df["bid"].idxmax()
            best_bid_val = pair_df.loc[best_bid_ex, "bid"]

            profit = round(((best_bid_val - best_ask_val) / best_ask_val) * 100, 2)

            row = {
                "timestamp_utc": now_utc,
                "pair": pair,
                "exchange ask": best_ask_ex,
                "price ask": best_ask_val,
                "exchange bid": best_bid_ex,
                "price bid": best_bid_val,
                "profit": profit,
                "exchanges_checked": len(pair_df),
            }
            cycle_results.append(row)

            if MIN_PROFIT <= profit <= MAX_PROFIT:
                valid_opportunities.append(row)

        if cycle_results:
            display_df = pd.DataFrame(cycle_results).drop(columns=["timestamp_utc"])
            print(f"[{now_utc} UTC] Wyniki bieżącego skanowania:")
            print(display_df.to_string(index=False))

        if valid_opportunities:
            save_df = pd.DataFrame(valid_opportunities).drop(columns=["exchanges_checked"])
            file_exists = os.path.isfile(OUTPUT_FILE)
            save_df.to_csv(OUTPUT_FILE, index=False, mode="a", header=not file_exists)
            print(f"\nZapisano {len(valid_opportunities)} okazję(i) do {OUTPUT_FILE}.")

            exch_history = pd.read_csv(OUTPUT_FILE)
            summary = (
                exch_history.groupby(["pair", "exchange ask", "exchange bid"])["profit"]
                .agg(okazje="count", suma_zysku="sum", sredni_zysk="mean")
                .sort_values(by="suma_zysku", ascending=False)
            )
            print("\nTOP 10 najbardziej dochodowych kombinacji (para + giełdy):")
            print(summary.head(10).round(2).to_string())

        elapsed = perf_counter() - start
        print(f"\nCzas pełnego skanowania ({len(PAIRS)} par x {len(exchanges)} giełd): {elapsed:.2f} s")
        print("-" * 65)

        await asyncio.sleep(3)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nZatrzymano skaner przez użytkownika.")

