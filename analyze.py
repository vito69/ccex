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
