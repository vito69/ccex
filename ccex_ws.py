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

async def load_market_fees(
    exchanges: dict[str, ccxtpro.Exchange], pairs: list[str]
) -> dict[tuple[str, str], float]:
    fees: dict[tuple[str, str], float] = {}
    failed_exchanges: list[str] = []

    async def fetch_one(ex_id: str, ex: ccxtpro.Exchange):
        try:
            markets = await ex.load_markets()
            for pair in pairs:
                fee = markets.get(pair, {}).get("taker")
                fees[(pair, ex_id)] = float(fee) if fee is not None else 0.001
        except Exception as e:
            print(f"[Ostrzeżenie] Pomijam {ex_id} (błąd load_markets: {e})")
            failed_exchanges.append(ex_id)

    await asyncio.gather(*(fetch_one(ex_id, ex) for ex_id, ex in exchanges.items()))

    # Zamykamy i usuwamy giełdy, które nie odpowiedziały
    for ex_id in failed_exchanges:
        ex = exchanges.pop(ex_id)
        await ex.close()

    return fees

async def init_ws_exchanges(exchange_ids: list[str]) -> dict[str, ccxtpro.Exchange]:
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
                await ex.close()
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


async def _update_single_exchange_volume(
    ex_id: str,
    ex: ccxtpro.Exchange,
    pairs: list[str],
    allowed_markets: set[tuple[str, str]],
) -> None:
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


async def volume_updater_loop(
    exchanges: dict[str, ccxtpro.Exchange],
    pairs: list[str],
    allowed_markets: set[tuple[str, str]],
) -> None:
    """W tle współbieżnie sprawdza wolumen 24h na wszystkich giełdach."""
    while True:
        await asyncio.gather(
            *(
                _update_single_exchange_volume(ex_id, ex, pairs, allowed_markets)
                for ex_id, ex in exchanges.items()
            ),
            return_exceptions=True,
        )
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


def _sync_write_batch(rows: list[dict], batch_path: Path) -> None:
    pl.DataFrame(rows).write_parquet(batch_path)


def _sync_compact_parquet(part_files: list[Path], archive_path: Path) -> int:
    if not part_files:
        return 0

    sources = [str(p) for p in part_files if p.exists()]
    if not sources:
        return 0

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
    fees: dict[tuple[str, str], float],
    out_dir: Path,
    archive_path: Path,
) -> None:
    """Co 250 ms analizuje stan w pamięci i asynchronicznie zapisuje okazje do Parquet."""
    last_alert_ts: dict[tuple[str, str, str], float] = {}
    buffer_rows: list[dict] = []
    last_flush = time.monotonic()
    flush_count = 0
    compaction_task: asyncio.Task | None = None

    try:
        while True:
            await asyncio.sleep(EVAL_INTERVAL_SEC)
            now_mono = time.monotonic()
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

            for pair, ex_map in state.items():
                valid_recs = [
                    rec for rec in ex_map.values()
                    if now_mono - rec["updated_at"] <= 5.0
                ]
                if len(valid_recs) < 2:
                    continue

                best_ask_rec = min(valid_recs, key=lambda r: r["eff_ask"])
                best_bid_rec = max(valid_recs, key=lambda r: r["eff_bid"])

                ex_ask = best_ask_rec["exchange"]
                ex_bid = best_bid_rec["exchange"]
                if ex_ask == ex_bid:
                    continue

                vwap_ask = best_ask_rec["eff_ask"]
                vwap_bid = best_bid_rec["eff_bid"]
                gross_pct = ((vwap_bid - vwap_ask) / vwap_ask) * 100
                fee_pct = (fees.get((pair, ex_ask), 0.001) + fees.get((pair, ex_bid), 0.001)) * 100
                net_pct = round(gross_pct - fee_pct, 3)

                if MIN_PROFIT <= net_pct <= MAX_PROFIT:
                    key = (pair, ex_ask, ex_bid)

                    if now_mono - last_alert_ts.get(key, 0.0) >= ALERT_COOLDOWN_SEC:
                        last_alert_ts[key] = now_mono
                        record = {
                            "timestamp_utc": now_utc,
                            "pair": pair,
                            "exchange_ask": ex_ask,
                            "vwap_ask": round(vwap_ask, 6),
                            "liq_ask_usdt": best_ask_rec["ask_liq_usdt"],
                            "exchange_bid": ex_bid,
                            "vwap_bid": round(vwap_bid, 6),
                            "liq_bid_usdt": best_bid_rec["bid_liq_usdt"],
                            "gross_pct": round(gross_pct, 3),
                            "profit_pct": net_pct,
                        }
                        buffer_rows.append(record)
                        print(
                            f"[{now_utc}] {record['pair']} | "
                            f"KUP: {record['exchange_ask']} @ {record['vwap_ask']} (płynność: {record['liq_ask_usdt']}$) -> "
                            f"SPRZEDAJ: {record['exchange_bid']} @ {record['vwap_bid']} (płynność: {record['liq_bid_usdt']}$) | "
                            f"Zysk netto VWAP: +{record['profit_pct']}% (brutto: {record['gross_pct']}%)"
                        )

            # Nieblokujący zrzut bufora z RAM do Parquet
            if buffer_rows and (now_mono - last_flush >= FLUSH_EVERY_SEC):
                rows_to_write = buffer_rows.copy()
                buffer_rows.clear()
                last_flush = now_mono
                flush_count += 1

                batch_path = out_dir / f"part_{int(time.time() * 1000)}.parquet"
                await asyncio.to_thread(_sync_write_batch, rows_to_write, batch_path)
                print(f"  [Parquet] Zapisano {len(rows_to_write)} okazji do {batch_path.name}")

                if flush_count % COMPACT_EVERY_FLUSHES == 0:
                    if compaction_task is None or compaction_task.done():
                        parts_snapshot = sorted(out_dir.glob("part_*.parquet"))
                        if parts_snapshot:
                            compaction_task = asyncio.create_task(
                                asyncio.to_thread(_sync_compact_parquet, parts_snapshot, archive_path)
                            )
    finally:
        if compaction_task is not None and not compaction_task.done():
            await asyncio.shield(compaction_task)
        # Bezpieczny zrzut pozostałych rekordów przy zatrzymaniu programu (Ctrl+C)
        if buffer_rows:
            batch_path = out_dir / f"part_{int(time.time() * 1000)}_final.parquet"
            _sync_write_batch(buffer_rows, batch_path)
            print(f"  [Parquet] Zapisano pozostałe {len(buffer_rows)} okazji do {batch_path.name}")


async def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    exchange_ids = load_exchanges(INPUT_FILE)
    exchanges = await init_ws_exchanges(exchange_ids)
    if not exchanges:
        print("Żadna z wybranych giełd nie wspiera WebSocket watchOrderBook.")
        return

    print("Pobieranie tabeli prowizji taker z giełd...")
    fees = await load_market_fees(exchanges, PAIRS)
    print(f"Uruchamianie strumieni WebSocket dla {len(exchanges)} giełd: {', '.join(exchanges.keys())}")
    print(f"Pary: {', '.join(PAIRS)} | Wielkość symulacji VWAP: {TARGET_TRADE_USDT} USDT")
    print(f"Min. wolumen 24h: {MIN_24H_VOLUME_USDT:,} USDT | Filtr zysku: {MIN_PROFIT}% - {MAX_PROFIT}%\n")

    state: dict[str, dict[str, dict]] = {pair: {} for pair in PAIRS}
    allowed_markets: set[tuple[str, str]] = {(p, ex) for p in PAIRS for ex in exchanges}

    tasks = [asyncio.create_task(volume_updater_loop(exchanges, PAIRS, allowed_markets))]
    for ex_id, ex in exchanges.items():
        for pair in PAIRS:
            tasks.append(asyncio.create_task(watch_pair_loop(ex_id, ex, pair, state, allowed_markets)))

    tasks.append(asyncio.create_task(evaluator_and_writer_loop(state, fees, OUT_DIR, ARCHIVE_FILE)))

    try:
        await asyncio.gather(*tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0.1)
        await asyncio.gather(*(ex.close() for ex in exchanges.values()), return_exceptions=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nZatrzymano skaner WebSocket.")
