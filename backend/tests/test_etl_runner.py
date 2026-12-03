"""Runs generated-code scripts through the real child-process entry point (in-process,
against a temporary warehouse) to check what gets committed."""
import queue

import pandas as pd
import pytest

from app import etl_runner

DF = pd.DataFrame([
    {"app_id": "10", "name": "Alpha", "windows": True, "mac": False, "linux": True},
    {"app_id": "20", "name": "Beta", "windows": True, "mac": True, "linux": False},
])

LOOKUP_PLATFORMS = """
    platforms = {(w, m, l): sk for sk, w, m, l in conn.execute(
        "SELECT platform_sk, supports_windows, supports_mac, supports_linux FROM dim_platform")}
"""
LOAD_GAMES = """
    for _, row in df.iterrows():
        conn.execute("INSERT OR IGNORE INTO dim_game (app_id, game_name) VALUES (?, ?)", (row.app_id, row["name"]))
        game_sk = conn.execute("SELECT game_sk FROM dim_game WHERE app_id = ?", (row.app_id,)).fetchone()[0]
        key = (int(row.windows), int(row.mac), int(row.linux))
        conn.execute("INSERT OR REPLACE INTO fact_game (game_sk, date_sk, platform_sk, price_usd) "
                     "VALUES (?, 20261203, ?, 1.0)", (game_sk, platforms[key]))
    return {"fact_game": len(df)}
"""


def _run(code):
    results = queue.Queue()
    etl_runner._child_entry(code, DF, results)
    return results.get_nowait()


def _counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("dim_platform", "dim_game", "fact_game")}


def test_first_import_into_an_empty_warehouse_finds_every_platform(conn):
    # The question this guards: with platforms never inserted by ETL code, a first
    # import must still work - the backend seeded all 8 combinations at startup.
    assert _counts(conn) == {"dim_platform": 8, "dim_game": 0, "fact_game": 0}
    status, _ = _run("def run_etl(df, conn):" + LOOKUP_PLATFORMS + LOAD_GAMES)
    assert status == "success"
    assert _counts(conn) == {"dim_platform": 8, "dim_game": 2, "fact_game": 2}


def test_insert_or_ignore_of_platforms_is_harmless_and_reimport_does_not_double(conn):
    # What the 11:42 script did - now a no-op, so a second import can't pick a copy.
    insert_copies = """
    for w in (0, 1):
        for m in (0, 1):
            for l in (0, 1):
                conn.execute("INSERT OR IGNORE INTO dim_platform (supports_windows, supports_mac, "
                             "supports_linux, platform_combo) VALUES (?, ?, ?, 'copy')", (w, m, l))
"""
    for _ in range(2):
        status, _ = _run("def run_etl(df, conn):" + insert_copies + LOOKUP_PLATFORMS + LOAD_GAMES)
        assert status == "success"
    assert _counts(conn) == {"dim_platform": 8, "dim_game": 2, "fact_game": 2}


@pytest.mark.parametrize("change, expected", [
    ("conn.execute(\"INSERT INTO dim_platform (supports_windows, supports_mac, supports_linux) VALUES (1, 1, 1)\")",
     "UNIQUE"),
    ("conn.execute(\"UPDATE dim_platform SET platform_combo = 'Windows, Mac' WHERE platform_combo = 'Windows+Mac'\")",
     "dim_platform"),
    ("conn.execute(\"INSERT INTO dim_date (date_sk, full_date, year, month, quarter) VALUES (20410101, '2041-01-01', 2041, 1, 1)\")",
     "dim_date"),
])
def test_changing_reference_tables_fails_the_attempt_and_rolls_everything_back(conn, change, expected):
    code = "def run_etl(df, conn):" + LOOKUP_PLATFORMS + LOAD_GAMES.replace(
        '    return {"fact_game": len(df)}', f'    {change}\n    return {{"fact_game": len(df)}}'
    )
    status, message = _run(code)
    assert status == "error"
    assert expected in message
    assert _counts(conn) == {"dim_platform": 8, "dim_game": 0, "fact_game": 0}  # nothing kept
