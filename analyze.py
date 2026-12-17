from pathlib import Path
import polars as pl

DATA_DIR = Path("history_parquet_ws")


def load_data(folder: Path) -> pl.DataFrame | None:
    files = list(folder.glob("*.parquet"))
    if not files:
        return None
    raw = pl.scan_parquet(files).collect()
    return raw.with_columns(
        pl.col("timestamp_utc").str.to_datetime("%Y-%m-%d %H:%M:%S%.3f").alias("dt"),
        pl.col("profit_pct").alias("profit"),
    )
def run_report() -> None:
    df = load_data(DATA_DIR)
    if df is None or df.is_empty():
        return
    print(df.group_by("pair").agg(pl.len().alias("hits"), pl.col("profit").mean().round(2)))
    print(df.sort("profit", descending=True).head(10))

    # 4. Analiza godzinowa (mapa cieplna 00:00 - 23:00 UTC)
    hours_grid = pl.DataFrame({"godzina_utc": list(range(24))})

    hourly_raw = (
        df.with_columns(pl.col("dt").dt.hour().alias("godzina_utc"))
        .group_by("godzina_utc")
        .agg(
            pl.len().alias("liczba_okazji"),
            pl.col("profit").mean().round(2).alias("sredni_zysk_%"),
            pl.col("profit").max().round(2).alias("max_zysk_%"),
        )
    )

    hourly_stats = (
        hours_grid.join(hourly_raw, on="godzina_utc", how="left")
        .with_columns(
            pl.col("liczba_okazji").fill_null(0),
            pl.col("sredni_zysk_%").fill_null(0.0),
            pl.col("max_zysk_%").fill_null(0.0),
        )
        .sort("godzina_utc")
    )

    max_hits = hourly_stats["liczba_okazji"].max() or 1
    bar_width = 25

    hourly_heatmap = hourly_stats.with_columns(
        pl.col("godzina_utc")
        .map_elements(lambda h: f"{h:02d}:00 - {h:02d}:59", return_dtype=pl.String)
        .alias("przedzial_utc"),
        pl.col("liczba_okazji")
        .map_elements(
            lambda c: "█" * int(round((c / max_hits) * bar_width)),
            return_dtype=pl.String,
        )
        .alias("aktywnosc"),
    ).select([
        "przedzial_utc",
        "liczba_okazji",
        "sredni_zysk_%",
        "max_zysk_%",
        "aktywnosc",
    ])

    pl.Config.set_tbl_rows(24)
    print("\n4. Mapa aktywności według godzin (UTC):")
    print(hourly_heatmap)

if __name__ == "__main__":
    run_report()
