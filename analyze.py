import sys
from pathlib import Path
import polars as pl

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DATA_DIR = Path("history_parquet_ws")

def build_reports(df: pl.DataFrame) -> None:
    profit_col = "net_profit_pct" if "net_profit_pct" in df.columns else "profit_pct"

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
    print(df.sort(profit_col, descending=True).head(10))

    print("\n--- 4. Mapa aktywności godzinowej (UTC) ---")
    hours = pl.DataFrame({"godzina": list(range(24))})
    hourly = (
        df.with_columns(pl.col("dt").dt.hour().alias("godzina"))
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
    pl.Config.set_tbl_rows(24)
    print(heatmap)
