import logging
import sqlite3
from datetime import date, timedelta
from pathlib import Path

logger = logging.getLogger("steam_etl.db")

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "warehouse.db"

DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS dim_date (
        date_sk INT PRIMARY KEY,
        full_date DATE,
        year INT,
        month INT,
        quarter INT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dim_platform (
        platform_sk INTEGER PRIMARY KEY AUTOINCREMENT,
        supports_windows BOOLEAN,
        supports_mac BOOLEAN,
        supports_linux BOOLEAN,
        platform_combo VARCHAR(50)
    )
    """,
    # dim_platform holds every Windows/Mac/Linux combination (8 rows), filled by the
    # backend at startup - ETL code only looks rows up. Without this, generated code
    # that "inserted" platforms (INSERT OR IGNORE ignores nothing with no unique key)
    # created a second copy of each, and fact rows pointing at the copy duplicated
    # every game past UNIQUE(game_sk, date_sk, platform_sk).
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_dim_platform_flags
        ON dim_platform (supports_windows, supports_mac, supports_linux)
    """,
    """
    CREATE TABLE IF NOT EXISTS dim_game (
        game_sk INTEGER PRIMARY KEY AUTOINCREMENT,
        app_id VARCHAR(50) UNIQUE NOT NULL,
        game_name VARCHAR(255),
        required_age INT,
        release_date DATE,
        estimated_owners VARCHAR(50),
        owners_min INT,
        owners_max INT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dim_genre (
        genre_sk INTEGER PRIMARY KEY AUTOINCREMENT,
        genre_name VARCHAR(100) UNIQUE NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bridge_game_genre (
        game_sk INT REFERENCES dim_game(game_sk),
        genre_sk INT REFERENCES dim_genre(genre_sk),
        PRIMARY KEY (game_sk, genre_sk)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fact_game (
        fact_sk INTEGER PRIMARY KEY AUTOINCREMENT,
        game_sk INT NOT NULL REFERENCES dim_game(game_sk),
        date_sk INT NOT NULL REFERENCES dim_date(date_sk),
        platform_sk INT NOT NULL REFERENCES dim_platform(platform_sk),
        price_usd DECIMAL(10,2),
        discount_pct INT,
        peak_ccu INT,
        positive_reviews INT,
        negative_reviews INT,
        average_playtime_mins INT,
        UNIQUE (game_sk, date_sk, platform_sk)
    )
    """,
    # Re-running the same file on the same day previously kept appending a fresh
    # fact_game row per game with no way to tell it apart from the last run's -
    # the UNIQUE constraint above lets generated code use INSERT OR REPLACE instead,
    # so a same-day re-import updates that snapshot rather than duplicating it.
    # The NOT NULLs on the three key columns are what make that UNIQUE actually
    # hold: SQLite treats every NULL as distinct from every other NULL, so a row
    # whose date_sk/platform_sk lookup came back empty (e.g. generated code keying
    # date_sk off a pre-2015 release date, outside the dim_date seed) slipped past
    # the constraint and was duplicated on every re-upload. Now such an insert
    # fails instead, and the error goes back to the LLM for a corrected attempt.
    "CREATE INDEX IF NOT EXISTS idx_dim_game_name ON dim_game(game_name)",
    "CREATE INDEX IF NOT EXISTS idx_fact_game_game_sk ON fact_game(game_sk)",
]


def get_ddl_text() -> str:
    """DDL as a single string, used to prime the LLM prompt with the target schema."""
    return "\n".join(stmt.strip() + ";" for stmt in DDL_STATEMENTS)


# Structured mirror of the DDL above, for the schema browser UI. Kept as data (not
# parsed out of the DDL strings) so it's simple and can't silently drift out of sync
# with the actual CREATE TABLE statements without someone noticing in review.
SCHEMA_INFO: list[dict] = [
    {
        "name": "dim_date",
        "kind": "dimension",
        "columns": [
            {"name": "date_sk", "type": "INT", "key": "PK"},
            {"name": "full_date", "type": "DATE", "key": ""},
            {"name": "year", "type": "INT", "key": ""},
            {"name": "month", "type": "INT", "key": ""},
            {"name": "quarter", "type": "INT", "key": ""},
        ],
    },
    {
        "name": "dim_platform",
        "kind": "dimension",
        "columns": [
            {"name": "platform_sk", "type": "INTEGER", "key": "PK"},
            {"name": "supports_windows", "type": "BOOLEAN", "key": ""},
            {"name": "supports_mac", "type": "BOOLEAN", "key": ""},
            {"name": "supports_linux", "type": "BOOLEAN", "key": ""},
            {"name": "platform_combo", "type": "VARCHAR(50)", "key": ""},
            {"name": "", "type": "", "key": "UNIQUE (supports_windows, supports_mac, supports_linux)"},
        ],
    },
    {
        "name": "dim_game",
        "kind": "dimension",
        "columns": [
            {"name": "game_sk", "type": "INTEGER", "key": "PK"},
            {"name": "app_id", "type": "VARCHAR(50)", "key": "UNIQUE"},
            {"name": "game_name", "type": "VARCHAR(255)", "key": ""},
            {"name": "required_age", "type": "INT", "key": ""},
            {"name": "release_date", "type": "DATE", "key": ""},
            {"name": "estimated_owners", "type": "VARCHAR(50)", "key": ""},
            {"name": "owners_min", "type": "INT", "key": ""},
            {"name": "owners_max", "type": "INT", "key": ""},
        ],
    },
    {
        "name": "dim_genre",
        "kind": "dimension",
        "columns": [
            {"name": "genre_sk", "type": "INTEGER", "key": "PK"},
            {"name": "genre_name", "type": "VARCHAR(100)", "key": "UNIQUE"},
        ],
    },
    {
        "name": "bridge_game_genre",
        "kind": "bridge",
        "columns": [
            {"name": "game_sk", "type": "INT", "key": "PK, FK → dim_game.game_sk"},
            {"name": "genre_sk", "type": "INT", "key": "PK, FK → dim_genre.genre_sk"},
        ],
    },
    {
        "name": "fact_game",
        "kind": "fact",
        "columns": [
            {"name": "fact_sk", "type": "INTEGER", "key": "PK"},
            {"name": "game_sk", "type": "INT NOT NULL", "key": "FK → dim_game.game_sk"},
            {"name": "date_sk", "type": "INT NOT NULL", "key": "FK → dim_date.date_sk"},
            {"name": "platform_sk", "type": "INT NOT NULL", "key": "FK → dim_platform.platform_sk"},
            {"name": "price_usd", "type": "DECIMAL(10,2)", "key": ""},
            {"name": "discount_pct", "type": "INT", "key": ""},
            {"name": "peak_ccu", "type": "INT", "key": ""},
            {"name": "positive_reviews", "type": "INT", "key": ""},
            {"name": "negative_reviews", "type": "INT", "key": ""},
            {"name": "average_playtime_mins", "type": "INT", "key": ""},
            {"name": "", "type": "", "key": "UNIQUE (game_sk, date_sk, platform_sk)"},
        ],
    },
]


def get_schema_info(conn: sqlite3.Connection) -> list[dict]:
    """SCHEMA_INFO plus a live row count per table, for the schema browser UI."""
    result = []
    for table in SCHEMA_INFO:
        count = conn.execute(f"SELECT COUNT(*) FROM {table['name']}").fetchone()[0]
        result.append({**table, "row_count": count})
    return result


def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: the connection is opened on the request thread but the
    # generated ETL code runs it from a worker thread (etl_runner's timeout executor).
    # Access is still strictly sequential (never concurrent), so this is safe here.
    # timeout= (Python driver) and PRAGMA busy_timeout (SQLite itself) both needed:
    # without either, a second connection hitting the DB while another is mid-write -
    # a long-running ETL job, a migration, anything - gets "database is locked"
    # immediately instead of waiting a moment for the lock to clear. 30s covers even
    # a slow ETL write against a large dataset.
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


_FACT_GAME_DDL = next(s for s in DDL_STATEMENTS if "TABLE IF NOT EXISTS fact_game" in s)
_FACT_GAME_KEY_COLUMNS = ("game_sk", "date_sk", "platform_sk")


def _fact_game_needs_migration(table_sql: str) -> bool:
    """True if an existing fact_game predates the UNIQUE(game_sk, date_sk,
    platform_sk) constraint or the NOT NULLs on those three columns."""
    normalized = " ".join(table_sql.upper().split())
    if "UNIQUE" not in normalized:
        return True
    return any(f"{col.upper()} INT NOT NULL" not in normalized for col in _FACT_GAME_KEY_COLUMNS)


def get_readonly_connection() -> sqlite3.Connection:
    """A connection SQLite itself refuses to write through (PRAGMA query_only), for
    running SQL nobody reviewed - the chatbot's model-written queries and the SQL
    console. Checking the statement's first keyword isn't enough on its own: SQLite
    accepts `WITH x AS (SELECT 1) DELETE FROM fact_game`, which starts with WITH."""
    conn = get_connection()
    conn.execute("PRAGMA query_only = ON;")
    return conn


def _migrate_fact_game_constraints(conn: sqlite3.Connection) -> None:
    """fact_game gained UNIQUE(game_sk, date_sk, platform_sk) and then NOT NULL on
    those three columns after the table may already have existed without them -
    CREATE TABLE IF NOT EXISTS never retrofits an existing table, and clearing data
    (DELETE FROM) doesn't touch the schema either. Detect an old shape and migrate in
    place: rows with a NULL key column are dropped (they're exactly the ones the
    UNIQUE couldn't deduplicate, piling up one copy per re-upload), and the rest are
    deduplicated by keeping the most-recently-inserted one per (game_sk, date_sk,
    platform_sk) - the same "later snapshot wins" semantics INSERT OR REPLACE gives
    going forward.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='fact_game'"
    ).fetchone()
    if row is None or row[0] is None or not _fact_game_needs_migration(row[0]):
        return  # doesn't exist yet (fresh DB) or already migrated

    logger.info("Migrating fact_game to add UNIQUE + NOT NULL on (game_sk, date_sk, platform_sk)...")
    conn.execute("ALTER TABLE fact_game RENAME TO fact_game_old")
    conn.execute(_FACT_GAME_DDL)
    conn.execute("""
        INSERT OR REPLACE INTO fact_game
            (fact_sk, game_sk, date_sk, platform_sk, price_usd, discount_pct,
             peak_ccu, positive_reviews, negative_reviews, average_playtime_mins)
        SELECT fact_sk, game_sk, date_sk, platform_sk, price_usd, discount_pct,
               peak_ccu, positive_reviews, negative_reviews, average_playtime_mins
        FROM fact_game_old
        WHERE game_sk IS NOT NULL AND date_sk IS NOT NULL AND platform_sk IS NOT NULL
        ORDER BY fact_sk
    """)
    before = conn.execute("SELECT COUNT(*) FROM fact_game_old").fetchone()[0]
    after = conn.execute("SELECT COUNT(*) FROM fact_game").fetchone()[0]
    conn.execute("DROP TABLE fact_game_old")
    logger.info(
        "Migration done: %d rows -> %d rows (%d duplicate or NULL-key rows removed)",
        before, after, before - after,
    )


def init_db() -> None:
    conn = get_connection()
    try:
        with conn:
            _migrate_fact_game_constraints(conn)
            _merge_duplicate_platforms(conn)
            for statement in DDL_STATEMENTS:
                conn.execute(statement)
            _seed_dim_platform(conn)
            _seed_dim_date(conn)
    finally:
        conn.close()


def _platform_label(windows: int, mac: int, linux: int) -> str:
    return "+".join(
        name for name, flag in (("Windows", windows), ("Mac", mac), ("Linux", linux)) if flag
    ) or "None"


def _seed_dim_platform(conn: sqlite3.Connection) -> None:
    """Makes sure all 8 Windows/Mac/Linux combinations exist. Runs on every startup;
    the unique index makes it a no-op for combinations already there."""
    combos = [
        (windows, mac, linux, _platform_label(windows, mac, linux))
        for windows in (0, 1) for mac in (0, 1) for linux in (0, 1)
    ]
    conn.executemany(
        """
        INSERT OR IGNORE INTO dim_platform (supports_windows, supports_mac, supports_linux, platform_combo)
        VALUES (?, ?, ?, ?)
        """,
        combos,
    )


def _merge_duplicate_platforms(conn: sqlite3.Connection) -> None:
    """Repairs a warehouse where ETL code added its own copies of dim_platform rows
    (before the unique index existed). Each copy is merged into the original - the
    lowest platform_sk with the same flags, i.e. the seeded row: its fact rows are
    moved to the original, and where that leaves a game with two rows for the same
    day, the newer one wins (the same "later snapshot wins" rule INSERT OR REPLACE
    applies on re-import). Labels are reset to the canonical "Windows+Mac" form."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dim_platform'"
    ).fetchone()
    if not exists:
        return  # fresh database - the DDL creates it with the unique index

    copies = conn.execute("""
        SELECT p.platform_sk, original.platform_sk
        FROM dim_platform p
        JOIN (SELECT supports_windows AS w, supports_mac AS m, supports_linux AS l,
                     MIN(platform_sk) AS platform_sk
              FROM dim_platform GROUP BY 1, 2, 3) original
          ON original.w = p.supports_windows AND original.m = p.supports_mac
         AND original.l = p.supports_linux
        WHERE p.platform_sk <> original.platform_sk
    """).fetchall()

    facts_before = conn.execute("SELECT COUNT(*) FROM fact_game").fetchone()[0] if copies else 0
    for copy_sk, original_sk in copies:
        conn.execute("""
            DELETE FROM fact_game WHERE fact_sk IN (
                SELECT MIN(a.fact_sk, b.fact_sk)
                FROM fact_game a
                JOIN fact_game b ON b.game_sk = a.game_sk AND b.date_sk = a.date_sk
                WHERE a.platform_sk = ? AND b.platform_sk = ?
            )
        """, (original_sk, copy_sk))
        conn.execute("UPDATE fact_game SET platform_sk = ? WHERE platform_sk = ?", (original_sk, copy_sk))
        conn.execute("DELETE FROM dim_platform WHERE platform_sk = ?", (copy_sk,))

    for platform_sk, windows, mac, linux, label in conn.execute(
        "SELECT platform_sk, supports_windows, supports_mac, supports_linux, platform_combo FROM dim_platform"
    ).fetchall():
        if windows in (0, 1) and mac in (0, 1) and linux in (0, 1):
            canonical = _platform_label(windows, mac, linux)
            if label != canonical:
                conn.execute("UPDATE dim_platform SET platform_combo = ? WHERE platform_sk = ?",
                             (canonical, platform_sk))

    if copies:
        facts_after = conn.execute("SELECT COUNT(*) FROM fact_game").fetchone()[0]
        logger.info(
            "Merged %d duplicate dim_platform row(s); fact_game %d -> %d rows (%d duplicates removed)",
            len(copies), facts_before, facts_after, facts_before - facts_after,
        )


def clear_data() -> None:
    """Wipes everything the ETL writes (dim_game, dim_genre, bridge_game_genre,
    fact_game) but leaves the seeded reference dimensions (dim_date, dim_platform)
    in place - those aren't user data, they're static lookup tables."""
    conn = get_connection()
    try:
        with conn:
            conn.execute("DELETE FROM fact_game")
            conn.execute("DELETE FROM bridge_game_genre")
            conn.execute("DELETE FROM dim_genre")
            conn.execute("DELETE FROM dim_game")
            conn.execute(
                "DELETE FROM sqlite_sequence WHERE name IN "
                "('fact_game', 'dim_genre', 'dim_game')"
            )
    finally:
        conn.close()


_ISO_DATE_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


def normalize_release_dates(conn: sqlite3.Connection) -> dict:
    """Rewrites every dim_game.release_date that isn't ISO 'YYYY-MM-DD' (e.g. the raw
    'May 6, 2019' a games.json run stored) into ISO form. The analytics queries read
    the year with strftime('%Y', release_date), which returns NULL for anything else,
    so one import storing display text silently emptied the price-by-year chart for
    every game it touched. Like remove_incomplete_games, this is deterministic backend
    logic rather than something every generated script must remember to get right.
    Values that can't be parsed as a date are left as they are."""
    import pandas as pd  # local: db.py is otherwise pandas-free

    rows = conn.execute(
        "SELECT game_sk, release_date FROM dim_game "
        f"WHERE release_date IS NOT NULL AND release_date NOT GLOB '{_ISO_DATE_GLOB}'"
    ).fetchall()
    if not rows:
        return {"normalized": 0, "unparseable": 0}

    game_sks, raw = zip(*rows)
    parsed = pd.to_datetime(pd.Series(raw, dtype="object").astype(str), format="mixed", errors="coerce")
    updates = [
        (ts.strftime("%Y-%m-%d"), game_sk)
        for game_sk, ts in zip(game_sks, parsed)
        if not pd.isna(ts)
    ]
    with conn:
        conn.executemany("UPDATE dim_game SET release_date = ? WHERE game_sk = ?", updates)
    unparseable = len(rows) - len(updates)
    if unparseable:
        logger.warning("normalize_release_dates: %d value(s) could not be parsed, left as-is", unparseable)
    return {"normalized": len(updates), "unparseable": unparseable}


_INCOMPLETE_FACT_CHECK = """
    dg.game_name IS NULL OR dg.release_date IS NULL
    OR dg.required_age IS NULL OR dg.estimated_owners IS NULL
    OR dg.owners_min IS NULL OR dg.owners_max IS NULL
    OR f.platform_sk IS NULL OR f.price_usd IS NULL
    OR f.positive_reviews IS NULL OR f.negative_reviews IS NULL
    OR f.average_playtime_mins IS NULL
    OR NOT EXISTS (SELECT 1 FROM bridge_game_genre bg WHERE bg.game_sk = dg.game_sk)
"""
# discount_pct and peak_ccu are deliberately NOT in the check above: unlike the
# other fields, they're live-service data (current sale %, current concurrent
# players) that plenty of legitimate static Steam dataset exports never carry at
# all - a dataset without a "peak_ccu" column isn't incomplete, it's just a
# different kind of export. Requiring them here used to mean any such dataset had
# every single row deleted after import (100% of an otherwise-successful run).


def remove_incomplete_games(conn: sqlite3.Connection) -> dict:
    """Removes games where any mapped field is missing (NULL) - not simply zero,
    which is a legitimate value (no discount, zero reviews yet, free to play, etc.),
    just an absent one. Runs per fact_game row (one per game/date/platform snapshot):
    an incomplete snapshot is deleted; a game left with no snapshots, or with no
    genre at all, is removed too. Deliberately deterministic backend logic rather
    than an LLM-prompt instruction - this policy should apply the same way every
    time, not depend on the generated code remembering to implement it.
    """
    total_before = conn.execute("SELECT COUNT(*) FROM fact_game").fetchone()[0]
    would_delete = conn.execute(f"""
        SELECT COUNT(*)
        FROM fact_game f
        JOIN dim_game dg ON dg.game_sk = f.game_sk
        WHERE {_INCOMPLETE_FACT_CHECK}
    """).fetchone()[0]

    if total_before > 0 and would_delete == total_before:
        # Every row from this import would be deleted - virtually always a sign
        # that this source format structurally lacks some field the check requires
        # (see the discount_pct/peak_ccu case above), not that the import is
        # genuinely all bad data. Silently discarding an entire successful import
        # is worse than leaving it with some NULLs, so skip the cleanup instead.
        logger.warning(
            "remove_incomplete_games would delete ALL %d fact_game row(s) - "
            "skipping the cleanup instead of wiping the whole import. This usually "
            "means this source format doesn't populate a field _INCOMPLETE_FACT_CHECK "
            "requires, not that the data is actually bad.",
            total_before,
        )
        return {"fact_game": 0, "bridge_game_genre": 0, "dim_game": 0, "skipped_all_incomplete": True}

    with conn:
        deleted_facts = conn.execute(f"""
            DELETE FROM fact_game
            WHERE fact_sk IN (
                SELECT f.fact_sk
                FROM fact_game f
                JOIN dim_game dg ON dg.game_sk = f.game_sk
                WHERE {_INCOMPLETE_FACT_CHECK}
            )
        """).rowcount

        deleted_bridge = conn.execute("""
            DELETE FROM bridge_game_genre
            WHERE game_sk NOT IN (SELECT game_sk FROM fact_game)
        """).rowcount

        deleted_games = conn.execute("""
            DELETE FROM dim_game
            WHERE game_sk NOT IN (SELECT game_sk FROM fact_game)
        """).rowcount

    return {
        "fact_game": deleted_facts,
        "bridge_game_genre": deleted_bridge,
        "dim_game": deleted_games,
    }


def _seed_dim_date(conn: sqlite3.Connection, start_year: int = 2015, end_year: int = 2030) -> None:
    if conn.execute("SELECT COUNT(*) FROM dim_date").fetchone()[0] > 0:
        return
    rows = []
    current = date(start_year, 1, 1)
    end = date(end_year, 12, 31)
    while current <= end:
        date_sk = int(current.strftime("%Y%m%d"))
        quarter = (current.month - 1) // 3 + 1
        rows.append((date_sk, current.isoformat(), current.year, current.month, quarter))
        current += timedelta(days=1)
    conn.executemany(
        "INSERT INTO dim_date (date_sk, full_date, year, month, quarter) VALUES (?, ?, ?, ?, ?)",
        rows,
    )
