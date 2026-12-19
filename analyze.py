import sys
from pathlib import Path
import polars as pl

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# Konfiguracja wyświetlania tabel w konsoli
pl.Config.set_tbl_rows(24)
pl.Config.set_tbl_cols(15)
pl.Config.set_tbl_hide_dataframe_shape(True)
pl.Config.set_tbl_hide_column_data_types(True)

DATA_DIR = Path("history_parquet_ws")


def load_data(data_dir: Path) -> pl.DataFrame:
    """Wczytuje i łączy wszystkie pliki Parquet (archive.parquet oraz part_*.parquet)."""
    if not data_dir.exists():
        return pl.DataFrame()

    parquet_files = sorted(data_dir.glob("*.parquet"))
    if not parquet_files:
        return pl.DataFrame()

    df = pl.scan_parquet([str(f) for f in parquet_files]).collect()
    if df.is_empty():
        return df

    # Parsowanie tekstowego znacznika czasu z ccex_ws.py na obiekt datetime
    if "timestamp_utc" in df.columns and "dt" not in df.columns:
        df = df.with_columns(
            pl.col("timestamp_utc")
            .str.to_datetime("%Y-%m-%d %H:%M:%S.%3f", strict=False)
            .alias("dt")
        )

    return df


def build_reports(df: pl.DataFrame) -> None:
    profit_col = "net_profit_pct" if "net_profit_pct" in df.columns else "profit_pct"

    print(f"Załadowano rekordów: {len(df)}")
    if "dt" in df.columns and df["dt"].null_count() < len(df):
        print(f"Zakres danych (UTC): {df['dt'].min()}  ->  {df['dt'].max()}")

    print("\n--- 1. Podsumowanie według kryptowalut ---")
    print(
        df.group_by("pair")
        .agg(
            pl.len().alias("okazje"),
            pl.col(profit_col).mean().round(2).alias("sr_zysk_%"),
            pl.col(profit_col).max().round(2).alias("max_zysk_%"),
        )
        .sort("okazje", descending=True)
    )

    print("\n--- 2. Najlepsze trasy (Kup -> Sprzedaj) ---")
    print(
        df.group_by(["exchange_ask", "exchange_bid"])
        .agg(
            pl.len().alias("okazje"),
            pl.col(profit_col).mean().round(2).alias("sr_zysk_%"),
            pl.col("pair").n_unique().alias("liczba_par"),
        )
        .sort("okazje", descending=True)
        .head(10)
    )

    print("\n--- 3. Top 10 najbardziej zyskownych okazji ---")
    cols_to_show = [c for c in df.columns if c != "dt"]
    print(df.sort(profit_col, descending=True).select(cols_to_show).head(10))

    print("\n--- 4. Mapa aktywności godzinowej (UTC) ---")
    hours = pl.DataFrame({"godzina": list(range(24))})
    hourly = (
        df.filter(pl.col("dt").is_not_null())
        .with_columns(pl.col("dt").dt.hour().alias("godzina"))
        .group_by("godzina")
        .agg(
            pl.len().alias("okazje"),
            pl.col(profit_col).mean().round(2).alias("sr_zysk_%"),
        )
    )
    stats = hours.join(hourly, on="godzina", how="left").fill_null(0).sort("godzina")
    peak = stats["okazje"].max() or 1

    heatmap = stats.with_columns(
        pl.col("okazje")
        .map_elements(lambda c: "█" * int(round((c / peak) * 25)), return_dtype=pl.String)
        .alias("wykres")
    )
    print(heatmap)


def main() -> None:
    df = load_data(DATA_DIR)
    if df.is_empty():
        print(f"Brak danych do analizy w katalogu '{DATA_DIR}'. Uruchom najpierw skaner ccex_ws.py.")
        return

    build_reports(df)


if __name__ == "__main__":
    main()
