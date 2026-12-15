import asyncio
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import ccxt.pro as ccxtpro
import polars as pl

# Konfiguracja wyświetlania tabel Polars w konsoli
pl.Config.set_tbl_rows(15)
pl.Config.set_tbl_cols(12)
pl.Config.set_tbl_hide_dataframe_shape(True)
pl.Config.set_tbl_hide_column_data_types(True)

# --- KONFIGURACJA SKANERA ---
PAIRS = [
    "BTC/USDT",
    "ETH/USDT",
    "SOL/USDT",
    "XRP/USDT",
    "BNB/USDT",
]

INPUT_FILE = "ccex.csv"
OUT_DIR = Path("history_parquet_ws")
ARCHIVE_FILE = OUT_DIR / "archive.parquet"

# Filtry opłacalności i płynności
MIN_PROFIT = 0.30              # Minimalny realny zysk brutto (%) po uwzględnieniu głębokości arkusza
MAX_PROFIT = 3.50              # Maksymalny zysk (%) - wyższe to zazwyczaj zablokowane portfele
TARGET_TRADE_USDT = 500.0      # Docelowa wielkość zlecenia w USDT do wyliczenia VWAP z order booka
MIN_24H_VOLUME_USDT = 100_000  # Minimalny dobowy wolumen na parze (w USDT), aby giełda była brana pod uwagę
ORDERBOOK_LIMIT = 10           # Ile poziomów arkusza zleceń pobierać po WebSocket

# Parametry wydajności i zapisu
EVAL_INTERVAL_SEC = 0.25       # Jak często ewaluować stan pamięci (co 250 ms)
ALERT_COOLDOWN_SEC = 15.0      # Cooldown na zapis tej samej kombinacji (para + giełdy), by nie spamować
FLUSH_EVERY_SEC = 5.0          # Co ile sekund zrzucać bufor okazji z RAM do pliku Parquet
COMPACT_EVERY_FLUSHES = 60     # Co ile zrzutów scalać pliki part_*.parquet w archive.parquet
VOL_REFRESH_SEC = 300          # Co ile sekund aktualizować wolumeny 24h (domyślnie co 5 min)

DEFAULT_EXCHANGES = [
    "ascendex", "bequant", "bigone", "binance", "bingx",
    "bitfinex", "bitget", "bitmart", "bitmex", "bitrue",
    "bitstamp", "bybit", "cex", "coinex", "cryptocom",
    "deribit", "digifinex", "exmo", "gate", "gemini",
    "htx", "kraken", "kucoin", "mexc", "okx",
    "phemex", "poloniex", "whitebit"
]


def load_exchanges(filename: str) -> list[str]:
    if not os.path.isfile(filename):
        with open(filename, "w", encoding="utf-8") as f:
            f.write("\n".join(DEFAULT_EXCHANGES) + "\n")
        return DEFAULT_EXCHANGES

    with open(filename, "r", encoding="utf-8") as f:
        content = f.read().replace("\n", ",").replace("\r", ",")
        return list(dict.fromkeys([ex.strip().lower() for ex in content.split(",") if ex.strip()]))


def init_ws_exchanges(exchange_ids: list[str]) -> dict[str, ccxtpro.Exchange]:
    """Inicjalizuje tylko te giełdy, które wspierają strumień watchOrderBook."""
    instances = {}
    for ex_id in exchange_ids:
        if hasattr(ccxtpro, ex_id):
            exchange_class = getattr(ccxtpro, ex_id)
            ex = exchange_class({"enableRateLimit": True, "newUpdates": True})
            if ex.has.get("watchOrderBook"):
                instances[ex_id] = ex
            else:
                # Zamykamy instancje bez wsparcia WebSocket dla order booka
                asyncio.create_task(ex.close())
    return instances


def calc_effective_price(levels: list[list[float]], target_usdt: float) -> tuple[float | None, float]:
    """
    Oblicza średnią cenę ważoną wolumenem (VWAP) dla zlecenia o wartości `target_usdt`.
    Zwraca (efektywna_cena, dostępna_płynność_w_usdt). Jeśli brakuje płynności, cena = None.
    """
    remaining_usdt = target_usdt
    total_base = 0.0
    available_usdt = 0.0

    for price, amount in levels:
        if price <= 0 or amount <= 0:
            continue
        level_usdt = price * amount
        available_usdt += level_usdt

        if remaining_usdt > 0:
            take_usdt = min(remaining_usdt, level_usdt)
            total_base += take_usdt / price
            remaining_usdt -= take_usdt

    if remaining_usdt > 1e-6 or total_base <= 0:
        return None, available_usdt

    return target_usdt / total_base, available_usdt


async def volume_updater_loop(
    exchanges: dict[str, ccxtpro.Exchange],
    pairs: list[str],
    allowed_markets: set[tuple[str, str]],
) -> None:
    """W tle okresowo sprawdza wolumen 24h i aktualizuje białą listę płynnych rynków."""
    while True:
        for ex_id, ex in exchanges.items():
            try:
                if ex.has.get("fetchTickers"):
                    tickers = await ex.fetch_tickers(pairs)
                    for pair in pairs:
                        t = tickers.get(pair)
                        if t:
                            qv = t.get("quoteVolume")
                            if qv is None and t.get("baseVolume") and t.get("last"):
                                qv = float(t["baseVolume"]) * float(t["last"])
                            if qv is not None and float(qv) >= MIN_24H_VOLUME_USDT:
                                allowed_markets.add((pair, ex_id))
                            else:
                                allowed_markets.discard((pair, ex_id))
                else:
                    # Jeśli giełda nie zwraca zbiorczego wolumenu, dopuszczamy rynek do weryfikacji arkuszem
                    for pair in pairs:
                        allowed_markets.add((pair, ex_id))
            except Exception:
                # W razie błędu zapytania o wolumen nie blokujemy istniejących rynków
                for pair in pairs:
                    allowed_markets.add((pair, ex_id))

        await asyncio.sleep(VOL_REFRESH_SEC)


async def watch_pair_loop(
    ex_id: str,
    ex: ccxtpro.Exchange,
    pair: str,
    state: dict[str, dict[str, dict]],
    allowed_markets: set[tuple[str, str]],
) -> None:
    """Nieskończona pętla odbierająca aktualizacje arkusza zleceń po WebSocket."""
    while True:
        try:
            ob = await ex.watch_order_book(pair, limit=ORDERBOOK_LIMIT)
            if (pair, ex_id) not in allowed_markets:
                continue

            asks = ob.get("asks", [])
            bids = ob.get("bids", [])
            if not asks or not bids:
                continue

            eff_ask, ask_liq = calc_effective_price(asks, TARGET_TRADE_USDT)
            eff_bid, bid_liq = calc_effective_price(bids, TARGET_TRADE_USDT)

            if eff_ask is not None and eff_bid is not None and eff_ask > 0 and eff_bid > 0:
                state[pair][ex_id] = {
                    "pair": pair,
                    "exchange": ex_id,
                    "eff_ask": eff_ask,
                    "eff_bid": eff_bid,
                    "ask_liq_usdt": round(ask_liq, 1),
                    "bid_liq_usdt": round(bid_liq, 1),
                    "updated_at": time.monotonic(),
                }
        except asyncio.CancelledError:
            break
        except Exception:
            # Krótka pauza przed automatycznym reconnectem w ccxt.pro
            await asyncio.sleep(3.0)


def _sync_compact_parquet(out_dir: Path, archive_path: Path) -> int:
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


async def evaluator_and_writer_loop(
    state: dict[str, dict[str, dict]],
    out_dir: Path,
    archive_path: Path,
) -> None:
    """Co 250 ms analizuje stan w pamięci za pomocą Polars i zapisuje okazje do Parquet."""
    last_alert_ts: dict[tuple[str, str, str], float] = {}
    buffer_rows: list[dict] = []
    last_flush = time.monotonic()
    flush_count = 0
    compaction_task: asyncio.Task | None = None

    while True:
        await asyncio.sleep(EVAL_INTERVAL_SEC)
        now_mono = time.monotonic()
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

        # Zbieramy aktualne notowania (nie starsze niż 5 sekund)
        snapshot = []
        for pair, ex_map in state.items():
            for ex_id, rec in list(ex_map.items()):
                if now_mono - rec["updated_at"] <= 5.0:
                    snapshot.append(rec)

        if len(snapshot) >= 2:
            df = pl.DataFrame(snapshot)

            opps_df = (
                df.group_by("pair")
                .agg(
                    pl.col("exchange").sort_by("eff_ask").first().alias("ex_ask"),
                    pl.col("eff_ask").min().alias("vwap_ask"),
                    pl.col("ask_liq_usdt").sort_by("eff_ask").first().alias("liq_ask_usdt"),
                    pl.col("exchange").sort_by("eff_bid").last().alias("ex_bid"),
                    pl.col("eff_bid").max().alias("vwap_bid"),
                    pl.col("bid_liq_usdt").sort_by("eff_bid").last().alias("liq_bid_usdt"),
                    pl.len().alias("active_ex"),
                )
                .filter(pl.col("active_ex") >= 2)
                .with_columns(
                    (((pl.col("vwap_bid") - pl.col("vwap_ask")) / pl.col("vwap_ask")) * 100)
                    .round(3)
                    .alias("net_spread_%")
                )
                .filter(pl.col("net_spread_%").is_between(MIN_PROFIT, MAX_PROFIT))
            )

            if not opps_df.is_empty():
                for row in opps_df.iter_rows(named=True):
                    key = (row["pair"], row["ex_ask"], row["ex_bid"])
                    if now_mono - last_alert_ts.get(key, 0.0) >= ALERT_COOLDOWN_SEC:
                        last_alert_ts[key] = now_mono
                        record = {
                            "timestamp_utc": now_utc,
                            "pair": row["pair"],
                            "exchange_ask": row["ex_ask"],
                            "vwap_ask": round(row["vwap_ask"], 6),
                            "liq_ask_usdt": row["liq_ask_usdt"],
                            "exchange_bid": row["ex_bid"],
"vwap_bid": round(row["vwap_bid"], 6),
"liq_bid_usdt": row["liq_bid_usdt"],
"profit_pct": row["net_spread_%"],
}
buffer_rows.append(record)
print(
f"[{now_utc}] {record['pair']} | "
f"KUP: {record['exchange_ask']} @ {record['vwap_ask']} (płynność: {record['liq_ask_usdt']}$) -> "
f"SPRZEDAJ: {record['exchange_bid']} @ {record['vwap_bid']} (płynność: {record['liq_bid_usdt']}$) | "
f"Zysk VWAP: +{record['profit_pct']}%"
)
# Okresowy zrzut bufora z RAM do Parquet
if buffer_rows and (now_mono - last_flush >= FLUSH_EVERY_SEC):
batch_path = out_dir / f"part_{int(time.time() * 1000)}.parquet"
pl.DataFrame(buffer_rows).write_parquet(batch_path)
print(f"  [Parquet] Zapisano {len(buffer_rows)} okazji do {batch_path.name}")
buffer_rows.clear()
last_flush = now_mono
flush_count += 1
if flush_count % COMPACT_EVERY_FLUSHES == 0:
if compaction_task is None or compaction_task.done():
compaction_task = asyncio.create_task(
asyncio.to_thread(_sync_compact_parquet, out_dir, archive_path)
)
async def main():
OUT_DIR.mkdir(parents=True, exist_ok=True)
exchange_ids = load_exchanges(INPUT_FILE)
exchanges = init_ws_exchanges(exchange_ids)
if not exchanges:
print("Żadna z wybranych giełd nie wspiera WebSocket watchOrderBook.")
return
print(f"Uruchamianie strumieni WebSocket dla {len(exchanges)} giełd: {', '.join(exchanges.keys())}")
print(f"Pary: {', '.join(PAIRS)} | Wielkość symulacji VWAP: {TARGET_TRADE_USDT} USDT")
print(f"Min. wolumen 24h: {MIN_24H_VOLUME_USDT:,} USDT | Filtr zysku: {MIN_PROFIT}% - {MAX_PROFIT}%\n")
state: dict[str, dict[str, dict]] = {pair: {} for pair in PAIRS}
allowed_markets: set[tuple[str, str]] = {(p, ex) for p in PAIRS for ex in exchanges}
tasks = [asyncio.create_task(volume_updater_loop(exchanges, PAIRS, allowed_markets))]
for ex_id, ex in exchanges.items():
for pair in PAIRS:
tasks.append(asyncio.create_task(watch_pair_loop(ex_id, ex, pair, state, allowed_markets)))
tasks.append(asyncio.create_task(evaluator_and_writer_loop(state, OUT_DIR, ARCHIVE_FILE)))
try:
await asyncio.gather(*tasks)
finally:
for t in tasks:
t.cancel()
await asyncio.gather(tasks, return_exceptions=True)
await asyncio.gather((ex.close() for ex in exchanges.values()), return_exceptions=True)
if name == "main":
try:
asyncio.run(main())
except KeyboardInterrupt:
print("\nZatrzymano skaner WebSocket.")
