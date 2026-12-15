import asyncio
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

import ccxt.async_support as ccxt
import polars as pl

# Konfiguracja wyświetlania tabel Polars w konsoli
pl.Config.set_tbl_rows(15)
pl.Config.set_tbl_cols(10)
pl.Config.set_tbl_hide_dataframe_shape(True)
pl.Config.set_tbl_hide_column_data_types(True)

# Lista skanowanych par kryptowalut
PAIRS = [
    "BTC/USDT",
    "ETH/USDT",
    "SOL/USDT",
    "XRP/USDT",
    "BNB/USDT",
]

INPUT_FILE = "ccex.csv"
OUT_DIR = Path("history_parquet")
ARCHIVE_FILE = OUT_DIR / "archive.parquet"

# Filtry opłacalności (w procentach)
MIN_PROFIT = 0.3   # Odrzuca okazje poniżej 0.3% (zjedzone przez prowizje)
MAX_PROFIT = 3.0   # Odrzuca okazje powyżej 3.0% (zazwyczaj zablokowane portfele)

# Odstęp między kolejnymi pełnymi skanowaniami (w sekundach)
SCAN_INTERVAL = 15

# Co ile cykli scalać małe pliki partycji w jeden plik archive.parquet
COMPACT_EVERY_CYCLES = 100

# Maksymalna liczba jednoczesnych zapytań do jednej giełdy (dla giełd bez fetch_tickers)
MAX_CONCURRENT_PER_EXCHANGE = 2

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
    """Wczytuje listę giełd z pliku CSV/tekstowego lub tworzy domyślny plik, jeśli nie istnieje."""
    if not os.path.isfile(filename):
        with open(filename, "w", encoding="utf-8") as f:
            f.write("\n".join(DEFAULT_EXCHANGES) + "\n")
        return DEFAULT_EXCHANGES

    with open(filename, "r", encoding="utf-8") as f:
        content = f.read().replace("\n", ",").replace("\r", ",")
        return list(dict.fromkeys([ex.strip().lower() for ex in content.split(",") if ex.strip()]))


def init_exchanges(exchange_ids: list[str]) -> dict[str, ccxt.Exchange]:
    """Tworzy instancje giełd RAZ na starcie programu, aby nie pobierać rynków w kółko."""
    instances = {}
    for ex_id in exchange_ids:
        if hasattr(ccxt, ex_id):
            exchange_class = getattr(ccxt, ex_id)
            instances[ex_id] = exchange_class({"enableRateLimit": True, "timeout": 10000})
    return instances


async def fetch_single_pair(
    exchange: ccxt.Exchange,
    exchange_id: str,
    pair: str,
    semaphore: asyncio.Semaphore,
) -> dict | None:
    """Fallback: pobiera pojedynczą parę, jeśli giełda nie wspiera fetch_tickers."""
    async with semaphore:
        try:
            ticker = await exchange.fetch_ticker(pair)
            ask = ticker.get("ask")
            bid = ticker.get("bid")
            if ask and bid and ask > 0 and bid > 0:
                return {
                    "pair": pair,
                    "exchange": exchange_id,
                    "ask": float(ask),
                    "bid": float(bid),
                }
        except Exception:
            pass
    return None


async def fetch_pairs_from_exchange(
    exchange_id: str,
    exchange: ccxt.Exchange,
    pairs: list[str],
) -> list[dict]:
    """Pobiera wszystkie pary jednym zapytaniem (fetch_tickers) lub awaryjnie pojedynczo."""
    results = []

    if exchange.has.get("fetchTickers"):
        try:
            tickers = await exchange.fetch_tickers(pairs)
            for pair in pairs:
                ticker = tickers.get(pair)
                if ticker:
                    ask = ticker.get("ask")
                    bid = ticker.get("bid")
                    if ask and bid and ask > 0 and bid > 0:
                        results.append({
                            "pair": pair,
                            "exchange": exchange_id,
                            "ask": float(ask),
                            "bid": float(bid),
                        })
            return results
        except Exception:
            pass

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_PER_EXCHANGE)
    tasks = [fetch_single_pair(exchange, exchange_id, pair, semaphore) for pair in pairs]
    fallback_results = await asyncio.gather(*tasks)
    return [res for res in fallback_results if res is not None]


async def scan_market(exchanges: dict[str, ccxt.Exchange], pairs: list[str]) -> list[dict]:
    """Skanuje wszystkie giełdy równolegle na utrzymywanych sesjach."""
    tasks = [
        fetch_pairs_from_exchange(ex_id, exchange, pairs)
        for ex_id, exchange in exchanges.items()
    ]
    nested_results = await asyncio.gather(*tasks)
    return [item for sublist in nested_results for item in sublist]


def _sync_compact_parquet(out_dir: Path, archive_path: Path) -> int:
    """Synchronicznie scala pliki part_*.parquet w jeden plik archive.parquet."""
    part_files = sorted(out_dir.glob("part_*.parquet"))
    if not part_files:
        return 0

    sources = [str(p) for p in part_files]
    if archive_path.exists():
        sources.insert(0, str(archive_path))

    tmp_archive = archive_path.with_suffix(".parquet.tmp")
    pl.scan_parquet(sources).collect().write_parquet(tmp_archive)

    tmp_archive.replace(archive_path)
    for p in part_files:
        p.unlink(missing_ok=True)

    return len(part_files)


async def run_compaction_in_background(out_dir: Path, archive_path: Path) -> None:
    """Uruchamia kompakcję w osobnym wątku, nie blokując pętli skanera."""
    merged_count = await asyncio.to_thread(_sync_compact_parquet, out_dir, archive_path)
    if merged_count > 0:
        print(f"[Kompakcja] Scalono {merged_count} plików partycji do {archive_path.name}.")


async def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    exchange_ids = load_exchanges(INPUT_FILE)
    exchanges = init_exchanges(exchange_ids)

    print(f"Załadowano {len(exchanges)} giełd z pliku {INPUT_FILE}.")
    print(f"Skanowane pary ({len(PAIRS)}): {', '.join(PAIRS)}")
    print(f"Filtr zysku: {MIN_PROFIT}% - {MAX_PROFIT}%")
    print(f"Katalog zapisu Parquet: {OUT_DIR}/")
    print(f"Interwał skanowania: {SCAN_INTERVAL} s | Kompakcja co: {COMPACT_EVERY_CYCLES} cykli\n")

    cycle_count = 0
    compaction_task: asyncio.Task | None = None

    try:
        while True:
            cycle_count += 1
            start = perf_counter()
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            data = await scan_market(exchanges, PAIRS)

            if not data:
                print(f"[{now_utc} UTC] Brak danych z giełd, ponawiam próbę...")
                await asyncio.sleep(SCAN_INTERVAL)
                continue

            all_df = pl.DataFrame(data)

            # Wektorowe wyznaczenie najniższego ask i najwyższego bid dla każdej pary
            cycle_df = (
                all_df.group_by("pair")
                .agg(
                    pl.col("exchange").sort_by("ask").first().alias("exchange ask"),
                    pl.col("ask").min().alias("price ask"),
                    pl.col("exchange").sort_by("bid").last().alias("exchange bid"),
                    pl.col("bid").max().alias("price bid"),
                    pl.len().alias("exchanges_checked"),
                )
                .filter(pl.col("exchanges_checked") >= 2)
                .with_columns(
                    (
                        ((pl.col("price bid") - pl.col("price ask")) / pl.col("price ask")) * 100
                    )
                    .round(2)
                    .alias("profit"),
                    pl.lit(now_utc).alias("timestamp_utc"),
                )
                .sort("pair")
            )

            if not cycle_df.is_empty():
                print(f"[{now_utc} UTC] Wyniki bieżącego skanowania (cykl #{cycle_count}):")
                print(
                    cycle_df.select([
                        "pair",
                        "exchange ask",
                        "price ask",
                        "exchange bid",
                        "price bid",
                        "profit",
                        "exchanges_checked",
                    ])
                )

            valid_df = cycle_df.filter(pl.col("profit").is_between(MIN_PROFIT, MAX_PROFIT))

            if not valid_df.is_empty():
                batch_path = OUT_DIR / f"part_{int(time.time() * 1000)}.parquet"
                valid_df.select([
                    "timestamp_utc",
                    "pair",
                    "exchange ask",
                    "price ask",
                    "exchange bid",
                    "price bid",
                    "profit",
                ]).write_parquet(batch_path)

                print(f"\nZapisano {valid_df.height} okazję(i) do {batch_path.name}.")

                # Leniwa agregacja wszystkich plików Parquet (archiwum + bieżące partycje)
                summary = (
                    pl.scan_parquet(str(OUT_DIR / "*.parquet"))
                    .group_by(["pair", "exchange ask", "exchange bid"])
                    .agg(
                        pl.len().alias("okazje"),
                        pl.col("profit").sum().round(2).alias("suma_zysku"),
                        pl.col("profit").mean().round(2).alias("sredni_zysk"),
                    )
                    .sort("suma_zysku", descending=True)
                    .head(10)
                    .collect()
                )
                print("\nTOP 10 najbardziej dochodowych kombinacji (para + giełdy):")
                print(summary)

            # Okresowa kompakcja małych plików w tle
            if cycle_count % COMPACT_EVERY_CYCLES == 0:
                if compaction_task is None or compaction_task.done():
                    compaction_task = asyncio.create_task(
run_compaction_in_background(OUT_DIR, ARCHIVE_FILE)
)
elapsed = perf_counter() - start
print(f"\nCzas pełnego skanowania ({len(PAIRS)} par x {len(exchanges)} giełd): {elapsed:.2f} s")
print("-" * 65)
await asyncio.sleep(SCAN_INTERVAL)
finally:
if compaction_task and not compaction_task.done():
await compaction_task
await asyncio.gather(*(ex.close() for ex in exchanges.values()), return_exceptions=True)
if name == "main":
try:
asyncio.run(main())
except KeyboardInterrupt:
print("\nZatrzymano skaner przez użytkownika.")
