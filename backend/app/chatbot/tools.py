"""The data tools the chatbot's model can call.

Each tool is a plain function over a (read-only) sqlite3 connection that returns a
ToolResult: `data` is the JSON handed back to the model, the rest (label, table, SQL)
is what the chat UI shows under the answer so the user can see what was actually done.

The specialised tools (recommend_games, aggregate_stats, ...) do the heavy lifting in
deterministic code rather than leaving it to model-written SQL: a lite model writes
plausible-looking SQL that is subtly wrong often enough (forgetting the latest-snapshot
join, ranking a 1-review game as "100% positive"), and these are the questions users
ask most. run_sql stays available for everything else.
"""
from __future__ import annotations

import math
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable

from .. import sql_console

MODEL_ROW_LIMIT = 40   # rows of any one result handed back to the model
UI_ROW_LIMIT = 200     # rows of any one result shown in the chat UI
MAX_RECOMMENDATIONS = 25
DEFAULT_MIN_REVIEWS = 20
MAX_AI_SUGGESTIONS = 10
# Games the model proposes from its own knowledge skip the ranking formula, so they need
# a quality bar of their own: 70% positive is where Steam's "Mostly Positive" starts.
AI_SUGGESTION_MIN_SCORE = 70
# How many of the formula's best games the model judges for real similarity, and how many
# the database list shows when the answer has two lists.
JUDGED_CANDIDATES = 30
LIST_SIZE = 5
# Games that only partly fit are added just to reach this many - a short list of good
# matches beats a full one with fillers.
MIN_JUDGED_LIST = 3

# Judges how well games fit the user's taste: gets the candidates, returns
# {app_id: (fit, reason)} with fit one of "strong" / "partly" / "no" - or None if it
# couldn't, in which case the formula's order is used as it is.
FitJudge = Callable[[list[dict[str, Any]]], "dict[str, tuple[str, str]] | None"]

# Steam files non-game software under "genres" too. Left out of recommendations unless
# the user explicitly asks for one of them.
SOFTWARE_GENRES = frozenset({
    "Utilities", "Design & Illustration", "Animation & Modeling", "Video Production",
    "Audio Production", "Photo Editing", "Web Publishing", "Software Training",
    "Accounting", "Game Development", "Movie", "Documentary", "360 Video", "Tutorial",
})

STORE_URL = "https://store.steampowered.com/app/{app_id}"

# Every per-game query reads each game's LATEST snapshot only: fact_game holds one row
# per game per import date, so a plain join would count a game once per day it was
# imported.
_LATEST_FACTS = """
    FROM (SELECT game_sk, MAX(date_sk) AS date_sk FROM fact_game GROUP BY game_sk) latest
    JOIN fact_game f ON f.game_sk = latest.game_sk AND f.date_sk = latest.date_sk
    JOIN dim_game dg ON dg.game_sk = f.game_sk
    JOIN dim_platform p ON p.platform_sk = f.platform_sk
"""

_GAME_COLUMNS = """
    dg.game_sk, dg.app_id, dg.game_name, dg.release_date, dg.required_age,
    dg.estimated_owners, f.price_usd, f.discount_pct, f.peak_ccu,
    f.positive_reviews, f.negative_reviews, f.average_playtime_mins,
    p.platform_combo, p.supports_windows, p.supports_mac, p.supports_linux
"""

_TOTAL_REVIEWS = "(COALESCE(f.positive_reviews, 0) + COALESCE(f.negative_reviews, 0))"


class ToolError(ValueError):
    """A tool was called with arguments it can't use. The message goes back to the
    model, so it should say how to fix the call (e.g. list the valid genre names)."""


@dataclass
class ToolResult:
    data: dict[str, Any]
    label: str
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    row_count: int = 0
    sql: str | None = None
    # Further things the same call did, each shown as its own entry in the UI.
    followups: list[ToolResult] = field(default_factory=list)
    name: str = ""
    elapsed_ms: float = 0


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    run: Callable[..., ToolResult]


# --------------------------------------------------------------------------- helpers


def _rows(conn: sqlite3.Connection, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
    previous = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.row_factory = previous


def _opt_float(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ToolError(f"'{name}' must be a number, got {value!r}.")


def _opt_int(value: Any, name: str) -> int | None:
    number = _opt_float(value, name)
    return None if number is None else int(number)


def _str_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = value.split(",")
    return [str(v).strip() for v in value if str(v).strip()]


def _clamp_limit(value: Any, default: int, maximum: int) -> int:
    limit = _opt_int(value, "limit") or default
    return max(1, min(limit, maximum))


def _round(value: Any, digits: int = 2) -> Any:
    return round(value, digits) if isinstance(value, float) else value


def _review_score(positive: int | None, negative: int | None) -> float | None:
    total = (positive or 0) + (negative or 0)
    return round(100.0 * (positive or 0) / total, 1) if total else None


def wilson_lower_bound(positive: int, total: int, z: float = 1.96) -> float:
    """Lower bound of the 95% confidence interval for the true positive-review rate.
    Ranks "97% of 40,000 reviews" above "100% of 3 reviews", which a plain ratio gets
    backwards - the standard fix for ranking by ratings with very uneven sample sizes."""
    if total <= 0:
        return 0.0
    p = positive / total
    denominator = 1 + z * z / total
    centre = p + z * z / (2 * total)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total)
    return (centre - margin) / denominator


def _popularity(total_reviews: int) -> float:
    """0..1 on a log scale: 10 reviews ~0.2, 1,000 ~0.6, 100,000+ = 1."""
    return min(1.0, math.log10(total_reviews + 1) / 5)


def _genres_by_game(conn: sqlite3.Connection, game_sks: list[int]) -> dict[int, list[str]]:
    result: dict[int, list[str]] = {}
    for start in range(0, len(game_sks), 900):  # stay under SQLite's bound-parameter cap
        chunk = game_sks[start:start + 900]
        placeholders = ",".join("?" * len(chunk))
        for game_sk, genre in conn.execute(
            f"""SELECT bg.game_sk, g.genre_name FROM bridge_game_genre bg
                JOIN dim_genre g ON g.genre_sk = bg.genre_sk
                WHERE bg.game_sk IN ({placeholders}) ORDER BY g.genre_name""",
            chunk,
        ):
            result.setdefault(game_sk, []).append(genre)
    return result


def _genre_lookup(conn: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    """lower-cased genre name -> (genre_sk, canonical name)."""
    return {name.lower(): (sk, name) for sk, name in conn.execute("SELECT genre_sk, genre_name FROM dim_genre")}


def _resolve_genres(conn: sqlite3.Connection, names: list[str]) -> list[tuple[int, str]]:
    lookup = _genre_lookup(conn)
    resolved, unknown = [], []
    for name in names:
        key = name.lower()
        if key in ("f2p", "free to play", "free-to-play", "free"):
            key = "free to play"
        if key in ("rpgs", "role-playing", "role playing", "roleplaying"):
            key = "rpg"
        if key in lookup:
            resolved.append(lookup[key])
        else:
            unknown.append(name)
    if unknown:
        valid = ", ".join(sorted(name for _, name in lookup.values()))
        raise ToolError(f"Unknown genre(s): {', '.join(unknown)}. Valid genre names are: {valid}.")
    return resolved


def _game_summary(row: sqlite3.Row, genres: list[str] | None = None) -> dict[str, Any]:
    positive, negative = row["positive_reviews"] or 0, row["negative_reviews"] or 0
    playtime = row["average_playtime_mins"]
    return {
        "app_id": row["app_id"],
        "name": row["game_name"],
        "genres": genres or [],
        "price_usd": _round(row["price_usd"]),
        "discount_pct": row["discount_pct"],
        "review_score_pct": _review_score(positive, negative),
        "total_reviews": positive + negative,
        "release_date": row["release_date"],
        "platforms": row["platform_combo"],
        "required_age": row["required_age"],
        "estimated_owners": row["estimated_owners"],
        "avg_playtime_hours": round(playtime / 60, 1) if playtime else 0,
        "peak_concurrent_players": row["peak_ccu"],
        "store_url": STORE_URL.format(app_id=row["app_id"]),
    }


def _price_text(price: float | None, discount: int | None) -> str:
    if price is None:
        return "unknown price"
    if price == 0:
        return "Free"
    return f"${price:.2f}" + (f" (-{discount}% sale)" if discount else "")


_GAME_TABLE_COLUMNS = ["Game", "Genres", "Price", "Reviews", "Released"]


def _game_table_row(summary: dict[str, Any]) -> list[Any]:
    score = summary["review_score_pct"]
    reviews = f"{score:.0f}% of {summary['total_reviews']:,}" if score is not None else "no reviews"
    return [
        summary["name"],
        ", ".join(summary["genres"]),
        _price_text(summary["price_usd"], summary["discount_pct"]),
        reviews,
        summary["release_date"],
    ]


def _unique_by_name(rows: list, limit: int, skip_names: set[str] | None = None) -> list:
    """The catalogue has some separate store entries with the same title (e.g. two
    "Portal 2"s). Rows arrive best-first, so keep the first per name."""
    seen = set(skip_names or ())
    unique = []
    for row in rows:
        game_row = row[-1] if isinstance(row, tuple) else row
        key = (game_row["game_name"] or "").strip().lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
        if len(unique) == limit:
            break
    return unique


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _find_games(conn: sqlite3.Connection, ref: str, limit: int) -> list[sqlite3.Row]:
    """Best matches for a game reference: an exact app id, else name matches ranked
    exact > prefix > contains, then by review count (the famous one first when
    several games share a name)."""
    ref = ref.strip()
    if not ref:
        return []
    if ref.isdigit():
        rows = _rows(conn, f"SELECT {_GAME_COLUMNS} {_LATEST_FACTS} WHERE dg.app_id = ?", (ref,))
        if rows:
            return rows
    pattern = _escape_like(ref)
    return _rows(
        conn,
        f"""SELECT {_GAME_COLUMNS} {_LATEST_FACTS}
            WHERE dg.game_name LIKE ? ESCAPE '\\'
            ORDER BY CASE
                         WHEN dg.game_name = ? COLLATE NOCASE THEN 0
                         WHEN dg.game_name LIKE ? ESCAPE '\\' THEN 1
                         ELSE 2
                     END,
                     {_TOTAL_REVIEWS} DESC
            LIMIT ?""",
        (f"%{pattern}%", ref, f"{pattern}%", limit),
    )


_EDITION_WORDS = re.compile(
    r"\b(?:game of the year|goty|definitive|complete|enhanced|ultimate|special|remastered|deluxe|gold|"
    r"legendary|anniversary|final cut|directors cut|edition|the)\b"
)


def _normalize_title(title: str) -> str:
    """'The Witcher® 3: Wild Hunt' -> 'the witcher 3 wild hunt'."""
    text = re.sub(r"[™®©'’`]", "", title)
    text = re.sub(r"\((?:19|20)\d\d\)", " ", text)
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return " ".join(re.sub(r"[\W_]+", " ", text.lower()).split())


def _title_core(title: str) -> str:
    """The normalized title without edition words, so 'Skyrim' editions compare equal."""
    normalized = _normalize_title(title)
    return " ".join(_EDITION_WORDS.sub(" ", normalized).split()) or normalized


def _find_exact_title(conn: sqlite3.Connection, title: str) -> sqlite3.Row | None:
    """The catalogue entry for a title the model wrote from memory. Punctuation, trademark
    signs and edition suffixes may differ, but it must be the same game: unlike
    _find_games, a partial match ('Gothic' -> 'Gothic 3') is not good enough to vouch
    for a suggestion."""
    # Compared without spaces: the model sometimes glues words ("Witcher 3: WildHunt").
    core, normalized = _title_core(title).replace(" ", ""), _normalize_title(title)
    # Narrow down by the longest word before normalizing names in Python.
    words = [w for w in re.findall(r"[^\W_]+", title) if not _EDITION_WORDS.fullmatch(w.lower())]
    words = [w for w in words if w.isascii()] or words or re.findall(r"[^\W_]+", title)
    if not words:
        return None
    names: dict[int, str] = {}
    for word in sorted(set(words), key=len, reverse=True)[:4]:  # the longest may be misspelled
        if len(word) > 3:
            word = word.removesuffix("s")  # "Baldurs" must still find "Baldur's"
        names = {
            game_sk: name for game_sk, name in conn.execute(
                "SELECT game_sk, game_name FROM dim_game WHERE REPLACE(game_name, ' ', '') LIKE ?", (f"%{word}%",)
            ) if _title_core(name or "").replace(" ", "") == core
        }
        if names:
            break
    if not names:
        return None
    exact = [sk for sk, name in names.items() if _normalize_title(name) == normalized]
    sks = (exact or list(names))[:900]
    # Same "latest snapshot" rule as _LATEST_FACTS, but looked up per game: that one
    # aggregates the whole fact table, which is slow to repeat for every suggestion.
    rows = _rows(conn, f"""SELECT {_GAME_COLUMNS}
        FROM dim_game dg JOIN fact_game f ON f.game_sk = dg.game_sk
        JOIN dim_platform p ON p.platform_sk = f.platform_sk
        WHERE dg.game_sk IN ({','.join('?' * len(sks))})
          AND f.date_sk = (SELECT MAX(x.date_sk) FROM fact_game x WHERE x.game_sk = dg.game_sk)
        ORDER BY {_TOTAL_REVIEWS} DESC LIMIT 1""", sks)
    return rows[0] if rows else None


def _find_named_game(conn: sqlite3.Connection, ref: str) -> sqlite3.Row | None:
    """The single game a user (or the model on their behalf) refers to by name."""
    found = _find_games(conn, ref, 1)
    return found[0] if found else _find_exact_title(conn, ref)


def _require_data(conn: sqlite3.Connection) -> None:
    if conn.execute("SELECT EXISTS (SELECT 1 FROM fact_game)").fetchone()[0] == 0:
        raise ToolError(
            "The warehouse is empty - no data has been imported yet. Tell the user to "
            "upload games.csv or games.json on the Upload page and run the ETL first."
        )


# ----------------------------------------------------------------------------- tools


def get_database_overview(conn: sqlite3.Connection) -> ToolResult:
    games = conn.execute("SELECT COUNT(DISTINCT game_sk) FROM fact_game").fetchone()[0]
    if games == 0:
        return ToolResult(
            data={"empty": True, "message": "The warehouse is empty. Upload games.csv or "
                  "games.json on the Upload page and run the ETL to load data."},
            label="Checked the warehouse: it's empty",
        )
    stats = _rows(conn, f"""
        SELECT AVG(f.price_usd) AS avg_price, MAX(f.price_usd) AS max_price,
               100.0 * SUM(f.price_usd = 0) / COUNT(*) AS pct_free,
               100.0 * SUM(f.discount_pct > 0) / COUNT(*) AS pct_on_sale,
               MIN(substr(dg.release_date, 1, 4)) AS first_year,
               MAX(substr(dg.release_date, 1, 4)) AS last_year,
               100.0 * SUM(f.positive_reviews) / NULLIF(SUM({_TOTAL_REVIEWS}), 0) AS overall_review_score,
               SUM({_TOTAL_REVIEWS}) AS total_reviews
        {_LATEST_FACTS}
    """)[0]
    snapshots = [r[0] for r in conn.execute(
        "SELECT DISTINCT d.full_date FROM fact_game f JOIN dim_date d ON d.date_sk = f.date_sk ORDER BY 1"
    )]
    top_genres = conn.execute("""
        SELECT g.genre_name, COUNT(*) FROM bridge_game_genre bg
        JOIN dim_genre g ON g.genre_sk = bg.genre_sk
        GROUP BY g.genre_name ORDER BY 2 DESC LIMIT 10
    """).fetchall()
    most_reviewed = conn.execute(f"""
        SELECT dg.game_name, {_TOTAL_REVIEWS} {_LATEST_FACTS}
        ORDER BY {_TOTAL_REVIEWS} DESC LIMIT 5
    """).fetchall()
    platforms = conn.execute(f"""
        SELECT SUM(p.supports_windows), SUM(p.supports_mac), SUM(p.supports_linux) {_LATEST_FACTS}
    """).fetchone()

    data = {
        "total_games": games,
        "snapshot_dates": snapshots,
        "release_years": f"{stats['first_year']}-{stats['last_year']}",
        "avg_price_usd": _round(stats["avg_price"]),
        "max_price_usd": _round(stats["max_price"]),
        "pct_free": _round(stats["pct_free"], 1),
        "pct_on_sale": _round(stats["pct_on_sale"], 1),
        "overall_review_score_pct": _round(stats["overall_review_score"], 1),
        "total_reviews": stats["total_reviews"],
        "games_supporting": {"windows": platforms[0], "mac": platforms[1], "linux": platforms[2]},
        "top_genres": [{"genre": g, "games": n} for g, n in top_genres],
        "most_reviewed_games": [{"name": n, "reviews": r} for n, r in most_reviewed],
    }
    rows = [
        ["Games", f"{games:,}"],
        ["Snapshot dates", ", ".join(snapshots)],
        ["Release years", data["release_years"]],
        ["Average price", f"${data['avg_price_usd']:.2f}"],
        ["Free games", f"{data['pct_free']}%"],
        ["Overall review score", f"{data['overall_review_score_pct']}%"],
        ["Top genres", ", ".join(g for g, _ in top_genres[:5])],
    ]
    return ToolResult(data=data, label="Looked at a summary of the warehouse",
                      columns=["Metric", "Value"], rows=rows, row_count=len(rows))


def list_genres(conn: sqlite3.Connection) -> ToolResult:
    _require_data(conn)
    rows = conn.execute("""
        SELECT g.genre_name, COUNT(bg.game_sk) FROM dim_genre g
        LEFT JOIN bridge_game_genre bg ON bg.genre_sk = g.genre_sk
        GROUP BY g.genre_name ORDER BY 2 DESC
    """).fetchall()
    data = {"genres": [
        {"genre": name, "games": n, "is_software_category": name in SOFTWARE_GENRES} for name, n in rows
    ]}
    return ToolResult(data=data, label=f"Listed all {len(rows)} genres",
                      columns=["Genre", "Games"], rows=[[g, n] for g, n in rows], row_count=len(rows))


def search_games(conn: sqlite3.Connection, query: str, limit: Any = 10) -> ToolResult:
    _require_data(conn)
    limit = _clamp_limit(limit, 10, 25)
    matches = _unique_by_name(_find_games(conn, str(query or ""), limit * 3), limit)
    genres = _genres_by_game(conn, [r["game_sk"] for r in matches])
    summaries = [_game_summary(r, genres.get(r["game_sk"])) for r in matches]
    return ToolResult(
        data={"query": query, "matches": summaries,
              "note": None if summaries else "No game name contains that text."},
        label=f"Searched games for “{query}” ({len(summaries)} found)",
        columns=_GAME_TABLE_COLUMNS, rows=[_game_table_row(s) for s in summaries], row_count=len(summaries),
    )


def get_game_details(conn: sqlite3.Connection, game: str) -> ToolResult:
    _require_data(conn)
    matches = _find_games(conn, str(game or ""), 6)
    if not matches:
        raise ToolError(f"No game matches {game!r}. Try search_games with a shorter part of the name.")
    row = matches[0]
    genres = _genres_by_game(conn, [row["game_sk"]]).get(row["game_sk"], [])
    summary = _game_summary(row, genres)

    history = conn.execute("""
        SELECT d.full_date, f.price_usd, f.discount_pct, f.positive_reviews, f.negative_reviews
        FROM fact_game f JOIN dim_date d ON d.date_sk = f.date_sk
        WHERE f.game_sk = ? ORDER BY d.full_date
    """, (row["game_sk"],)).fetchall()
    summary["snapshots"] = [
        {"date": d, "price_usd": _round(p), "discount_pct": disc, "review_score_pct": _review_score(pos, neg)}
        for d, p, disc, pos, neg in history
    ]

    # How it compares with the rest of its genres (games with enough reviews to count).
    comparisons = []
    for genre in genres:
        avg = conn.execute(f"""
            SELECT AVG(f.price_usd), 100.0 * SUM(f.positive_reviews) / NULLIF(SUM({_TOTAL_REVIEWS}), 0), COUNT(*)
            {_LATEST_FACTS}
            JOIN bridge_game_genre bg ON bg.game_sk = dg.game_sk
            JOIN dim_genre g ON g.genre_sk = bg.genre_sk
            WHERE g.genre_name = ? AND {_TOTAL_REVIEWS} >= {DEFAULT_MIN_REVIEWS}
        """, (genre,)).fetchone()
        comparisons.append({"genre": genre, "genre_avg_price_usd": _round(avg[0]),
                            "genre_review_score_pct": _round(avg[1], 1), "genre_games": avg[2]})
    summary["genre_comparison"] = comparisons
    if len(matches) > 1:
        summary["other_matches"] = [{"app_id": m["app_id"], "name": m["game_name"]} for m in matches[1:]]

    rows = [
        ["Name", summary["name"]],
        ["App ID", summary["app_id"]],
        ["Genres", ", ".join(genres)],
        ["Price", _price_text(summary["price_usd"], summary["discount_pct"])],
        ["Reviews", _game_table_row(summary)[3]],
        ["Released", summary["release_date"]],
        ["Platforms", summary["platforms"]],
        ["Avg playtime", f"{summary['avg_playtime_hours']} h"],
        ["Owners", summary["estimated_owners"]],
    ]
    return ToolResult(data=summary, label=f"Looked up {summary['name']}",
                      columns=["Field", "Value"], rows=rows, row_count=len(rows))


_SORTS = ("best_match", "review_score", "popularity", "hidden_gems", "price_low",
          "price_high", "newest", "biggest_discount", "longest_playtime")


def recommend_games(
    conn: sqlite3.Connection,
    genres: Any = None,
    match_all_genres: Any = False,
    exclude_genres: Any = None,
    liked_games: Any = None,
    exclude_games: Any = None,
    max_price: Any = None,
    min_price: Any = None,
    on_sale_only: Any = False,
    platforms: Any = None,
    require_all_platforms: Any = False,
    min_review_score: Any = None,
    min_reviews: Any = None,
    release_year_from: Any = None,
    release_year_to: Any = None,
    max_required_age: Any = None,
    sort_by: Any = "best_match",
    limit: Any = 8,
    ai_suggestions: Any = None,
    judge: FitJudge | None = None,
) -> ToolResult:
    _require_data(conn)
    sort_by = str(sort_by or "best_match")
    if sort_by not in _SORTS:
        raise ToolError(f"sort_by must be one of: {', '.join(_SORTS)}.")
    limit = _clamp_limit(limit, 8, MAX_RECOMMENDATIONS)

    wanted = _resolve_genres(conn, _str_list(genres))
    unwanted = _resolve_genres(conn, _str_list(exclude_genres))
    wanted_names = {name for _, name in wanted}
    lookup = _genre_lookup(conn)
    # Software is left out unless the user asked for a software category - then all of
    # it is allowed, since software is usually filed under several such categories.
    exclude_software = not (wanted_names & SOFTWARE_GENRES)
    unwanted_sks = {sk for sk, _ in unwanted} | (
        {lookup[g.lower()][0] for g in SOFTWARE_GENRES if g.lower() in lookup} if exclude_software else set()
    )

    # Games the user likes (taste profile) and games to leave out (already played).
    liked_rows, not_found = [], []
    for ref in _str_list(liked_games):
        found = _find_named_game(conn, ref)
        if found:
            liked_rows.append(found)
        else:
            not_found.append(ref)
    excluded_sks = {r["game_sk"] for r in liked_rows}
    excluded_names = {(r["game_name"] or "").strip().lower() for r in liked_rows}
    for ref in _str_list(exclude_games):
        found = _find_named_game(conn, ref)
        if found:
            excluded_sks.add(found["game_sk"])
            excluded_names.add((found["game_name"] or "").strip().lower())
        else:
            not_found.append(ref)

    where, params = [], []
    if wanted:
        sks = [sk for sk, _ in wanted]
        if match_all_genres and len(sks) > 1:
            for sk in sks:
                where.append("EXISTS (SELECT 1 FROM bridge_game_genre b WHERE b.game_sk = dg.game_sk AND b.genre_sk = ?)")
                params.append(sk)
        else:
            where.append(f"EXISTS (SELECT 1 FROM bridge_game_genre b WHERE b.game_sk = dg.game_sk "
                         f"AND b.genre_sk IN ({','.join('?' * len(sks))}))")
            params.extend(sks)
    if unwanted_sks:
        where.append(f"NOT EXISTS (SELECT 1 FROM bridge_game_genre b WHERE b.game_sk = dg.game_sk "
                     f"AND b.genre_sk IN ({','.join('?' * len(unwanted_sks))}))")
        params.extend(unwanted_sks)
    if excluded_sks:
        where.append(f"dg.game_sk NOT IN ({','.join('?' * len(excluded_sks))})")
        params.extend(excluded_sks)

    max_price_value = _opt_float(max_price, "max_price")
    min_price_value = _opt_float(min_price, "min_price")
    if max_price_value is not None:
        where.append("f.price_usd <= ?")
        params.append(max_price_value)
    if min_price_value is not None:
        where.append("f.price_usd >= ?")
        params.append(min_price_value)
    if on_sale_only:
        where.append("f.discount_pct > 0")

    required_platforms = []
    platform_columns = {"windows": "p.supports_windows", "mac": "p.supports_mac", "macos": "p.supports_mac",
                        "linux": "p.supports_linux", "steamos": "p.supports_linux"}
    for platform in _str_list(platforms):
        column = platform_columns.get(platform.lower())
        if column is None:
            raise ToolError("platforms may only contain: windows, mac, linux.")
        required_platforms.append((platform, column.removeprefix("p.")))
    # "I play on Windows and Mac" means the user owns both, so a game for either one is
    # fine. Requiring both silently threw out every Windows-only game.
    all_platforms = bool(require_all_platforms) and len(required_platforms) > 1
    if required_platforms:
        where.append("(" + (" AND " if all_platforms else " OR ").join(f"p.{c} = 1" for _, c in required_platforms) + ")")

    min_score = _opt_float(min_review_score, "min_review_score")
    if min_score is not None:
        where.append(f"100.0 * f.positive_reviews >= ? * NULLIF({_TOTAL_REVIEWS}, 0)")
        params.append(min_score)
    review_floor = _opt_int(min_reviews, "min_reviews")
    if review_floor is None:
        review_floor = DEFAULT_MIN_REVIEWS
    where.append(f"{_TOTAL_REVIEWS} >= ?")
    params.append(review_floor)
    if sort_by == "hidden_gems":
        where.append(f"{_TOTAL_REVIEWS} <= 2000")

    year_from = _opt_int(release_year_from, "release_year_from")
    year_to = _opt_int(release_year_to, "release_year_to")
    if year_from is not None:
        where.append("CAST(substr(dg.release_date, 1, 4) AS INT) >= ?")
        params.append(year_from)
    if year_to is not None:
        where.append("CAST(substr(dg.release_date, 1, 4) AS INT) <= ?")
        params.append(year_to)
    max_age = _opt_int(max_required_age, "max_required_age")
    if max_age is not None:
        where.append("COALESCE(dg.required_age, 0) <= ?")
        params.append(max_age)

    candidates = _rows(conn, f"SELECT {_GAME_COLUMNS} {_LATEST_FACTS} WHERE {' AND '.join(where)}", params)

    # Taste profile from the liked games: how strongly each genre features, weighted by
    # how distinctive it is (IDF) - sharing "Indie" with 70% of the catalogue says much
    # less about taste than sharing "Racing".
    profile: dict[int, float] = {}
    idf: dict[int, float] = {}
    candidate_genres: dict[int, set[int]] = {}
    sk_to_name = {sk: name for sk, name in lookup.values()}
    if liked_rows:
        genre_counts = dict(conn.execute("SELECT genre_sk, COUNT(*) FROM bridge_game_genre GROUP BY genre_sk"))
        catalogue = max(1, conn.execute("SELECT COUNT(*) FROM dim_game").fetchone()[0])
        idf = {sk: math.log(catalogue / n) for sk, n in genre_counts.items() if n}
        for row in liked_rows:
            for (sk,) in conn.execute("SELECT genre_sk FROM bridge_game_genre WHERE game_sk = ?", (row["game_sk"],)):
                profile[sk] = profile.get(sk, 0.0) + idf.get(sk, 0.0) / len(liked_rows)
        for game_sk, genre_sk in conn.execute("SELECT game_sk, genre_sk FROM bridge_game_genre"):
            candidate_genres.setdefault(game_sk, set()).add(genre_sk)
    profile_weight = sum(profile.values())

    def similarity(game_sk: int) -> float:
        if not profile_weight:
            return 0.0
        own = candidate_genres.get(game_sk, set())
        coverage = sum(profile.get(sk, 0.0) for sk in own) / profile_weight
        # Precision: penalise games whose genres mostly fall outside the profile.
        own_weight = sum(idf.get(sk, 0.0) for sk in own) or 1.0
        precision = sum(idf.get(sk, 0.0) for sk in own if sk in profile) / own_weight
        return 0.7 * coverage + 0.3 * precision

    scored = []
    for row in candidates:
        positive = row["positive_reviews"] or 0
        total = positive + (row["negative_reviews"] or 0)
        quality = wilson_lower_bound(positive, total)
        popularity = _popularity(total)
        sim = similarity(row["game_sk"])
        if liked_rows:
            match = 0.5 * sim + 0.35 * quality + 0.15 * popularity
        else:
            match = 0.65 * quality + 0.35 * popularity
        sort_key = {
            "best_match": match,
            "review_score": quality,
            "popularity": total,
            "hidden_gems": quality,
            "price_low": (-(row["price_usd"] or 0), quality),
            "price_high": ((row["price_usd"] or 0), quality),
            "newest": (row["release_date"] or "", quality),
            "biggest_discount": ((row["discount_pct"] or 0), quality),
            "longest_playtime": (row["average_playtime_mins"] or 0),
        }[sort_by]
        scored.append((sort_key, match, sim, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    suggested = _str_list(ai_suggestions)[:MAX_AI_SUGGESTIONS]
    # Broad genres make very different games look identical (The Witcher 3 and Persona 5
    # are both just "RPG"), so for a taste the formula only shortlists and the model judges.
    judging = judge is not None and sort_by == "best_match" and bool(liked_rows or suggested)
    top = _unique_by_name(scored, max(limit, JUDGED_CANDIDATES) if judging else limit, skip_names=excluded_names)

    genres_by_game = _genres_by_game(conn, [row["game_sk"] for *_, row in top])
    liked_names = [r["game_name"] for r in liked_rows]
    recommendations = []
    for _, match, sim, row in top:
        summary = _game_summary(row, genres_by_game.get(row["game_sk"]))
        why = []
        if liked_rows:
            shared = sorted(
                (sk_to_name[sk] for sk in candidate_genres.get(row["game_sk"], set()) if sk in profile),
                key=lambda name: -profile[lookup[name.lower()][0]],
            )
            if shared:
                why.append(f"shares {', '.join(shared[:3])} with {', '.join(liked_names)}")
        matched = [g for g in summary["genres"] if g in wanted_names]
        if matched:
            why.append(f"genre: {', '.join(matched)}")
        if summary["review_score_pct"] is not None:
            why.append(f"{summary['review_score_pct']:.0f}% positive of {summary['total_reviews']:,} reviews")
        why.append(_price_text(summary["price_usd"], summary["discount_pct"]))
        summary["match_score"] = round(match * 100)
        summary["why"] = why
        recommendations.append(summary)

    shortlist, followups = recommendations, []
    if judging and shortlist:
        started = time.monotonic()
        verdicts = judge(shortlist)
        if verdicts:
            by_fit: dict[str, list[dict[str, Any]]] = {"strong": [], "partly": [], "no": []}
            rows = []
            for game in shortlist:
                fit, reason = verdicts.get(game["app_id"], ("no", "not judged"))
                by_fit[fit].append(game)
                if reason and fit != "no":
                    game["why"].insert(0, reason)
                rows.append([game["name"], {"strong": "Fits", "partly": "Partly fits", "no": "Does not fit"}[fit],
                             reason, ", ".join(game["genres"])])
            # Partial fits only fill up a short list.
            missing = max(0, min(MIN_JUDGED_LIST, limit) - len(by_fit["strong"]))
            recommendations = by_fit["strong"] + by_fit["partly"][:missing]
            rows.sort(key=lambda r: ("Fits", "Partly fits", "Does not fit").index(r[1]))
            followups.append(ToolResult(
                data={}, name="gemini_fit_check",
                label=f"Gemini judged the top {len(shortlist)}: {len(by_fit['strong'])} fit, "
                      f"{len(by_fit['partly'])} partly, {len(by_fit['no'])} do not",
                columns=["Game", "Verdict", "Reason", "Genres"], rows=rows, row_count=len(rows),
                elapsed_ms=(time.monotonic() - started) * 1000,
            ))
        if not recommendations or not verdicts:
            recommendations = shortlist
    recommendations = recommendations[:limit]

    criteria = {
        "genres": sorted(wanted_names) or None,
        "match_all_genres": bool(match_all_genres) if wanted else None,
        "excluded_genres": sorted({name for _, name in unwanted}) or None,
        "liked_games_used": liked_names or None,
        "max_price": max_price_value, "min_price": min_price_value,
        "on_sale_only": bool(on_sale_only) or None,
        "platforms": _str_list(platforms) or None,
        "must_run_on_all_platforms": True if all_platforms else None,
        "min_review_score": min_score, "min_reviews": review_floor,
        "release_years": [year_from, year_to] if (year_from or year_to) else None,
        "max_required_age": max_age, "sort_by": sort_by,
        "software_categories_excluded": exclude_software,
    }
    data = {
        "criteria": {k: v for k, v in criteria.items() if v is not None},
        "candidates_matching_filters": len(candidates),
        "recommendations": recommendations,
    }
    if not_found:
        data["games_not_found"] = not_found

    # Games the model proposed from its own knowledge: same limits as above, checked one
    # by one. Only the genre filter is left out - suggestions exist to cover themes
    # ("fantasy", "story-driven") that the data's broad genres can't express.
    if suggested:
        started = time.monotonic()
        score_floor = AI_SUGGESTION_MIN_SCORE if min_score is None else min_score
        unwanted_names = {sk_to_name[sk] for sk in unwanted_sks}
        by_app_id = {r["app_id"]: r for r in recommendations[:LIST_SIZE]}

        def rejection(row: sqlite3.Row, summary: dict[str, Any]) -> str | None:
            price, year = summary["price_usd"] or 0, int((summary["release_date"] or "0")[:4])
            if row["game_sk"] in excluded_sks or (summary["name"] or "").strip().lower() in excluded_names:
                return "already liked, owned or ruled out"
            if max_price_value is not None and price > max_price_value:
                return f"over budget (${price:.2f})"
            if min_price_value is not None and price < min_price_value:
                return f"below the minimum price (${price:.2f})"
            if on_sale_only and not summary["discount_pct"]:
                return "not on sale"
            lacking = [name for name, column in required_platforms if not row[column]]
            if lacking and (all_platforms or len(lacking) == len(required_platforms)):
                return f"does not run on {' or '.join(lacking)}"
            if blocked := unwanted_names & set(summary["genres"]):
                return f"excluded genre: {', '.join(sorted(blocked))}"
            if summary["total_reviews"] < review_floor:
                return f"too few reviews ({summary['total_reviews']})"
            if sort_by == "hidden_gems" and summary["total_reviews"] > 2000:
                return "too well known for a hidden gem"
            if (summary["review_score_pct"] or 0) < score_floor:
                return f"reviews too low ({summary['review_score_pct']:.0f}%)"
            if (year_from is not None and year < year_from) or (year_to is not None and year > year_to):
                return f"released in {year}"
            if max_age is not None and (summary["required_age"] or 0) > max_age:
                return f"age rating {summary['required_age']}+"
            return None

        passed, rejected, rows, seen = [], [], [], set()
        for title in suggested:
            row = _find_exact_title(conn, title)
            if row is None:
                rejected.append({"name": title, "reason": "not in the database"})
                rows.append([title, "Rejected: not in the database", "", "", "", ""])
                continue
            if row["game_sk"] in seen:
                continue
            seen.add(row["game_sk"])
            summary = _game_summary(row, _genres_by_game(conn, [row["game_sk"]]).get(row["game_sk"]))
            if row["app_id"] in by_app_id:
                by_app_id[row["app_id"]]["also_suggested_by_gemini"] = True
                summary["also_in_database_list"] = True
                passed.append(summary)
                verdict = "Passed: also in the database list"
            elif reason := rejection(row, summary):
                rejected.append({"name": summary["name"], "reason": reason})
                verdict = f"Rejected: {reason}"
            else:
                passed.append(summary)
                verdict = "Passed"
            table_row = _game_table_row(summary)
            rows.append([table_row[0], verdict, *table_row[1:]])
        data["gemini_suggestions"] = {
            "passed": passed, "rejected": rejected,
        }
        # Said here, next to the data, because the lite model sometimes dropped the first
        # list when only the system prompt asked for both.
        if passed:
            data["recommendations"] = recommendations = recommendations[:LIST_SIZE]
            shown = [g["name"] + (" (say it is also in the first list)" if g.get("also_in_database_list") else "")
                     for g in passed[:LIST_SIZE + 1]]
            data["how_to_present"] = (
                "Your answer MUST contain BOTH lists, in this order, each under its own ### heading "
                "translated into the user's language, with exactly these games and a one-line reason for "
                "every game. (1) 'Based on your data': "
                f"{'; '.join(r['name'] for r in recommendations) or 'nothing matched'}. "
                "(2) 'Suggested by Gemini, checked in the database': "
                f"{'; '.join(shown)}."
            )
        else:
            data["how_to_present"] = (
                "None of your own suggestions is left to show. Present only 'recommendations' as one list, "
                "and do NOT write a heading for suggestions by Gemini."
            )
        followups.append(ToolResult(
            data={}, name="gemini_suggestions",
            label=f"Checked {len(rows)} games suggested by Gemini: {len(passed)} passed, {len(rejected)} rejected",
            columns=["Suggested game", "Check", *_GAME_TABLE_COLUMNS[1:]], rows=rows, row_count=len(rows),
            elapsed_ms=(time.monotonic() - started) * 1000,
        ))

    if not recommendations:
        data["note"] = "No game matches all these filters - suggest relaxing one (budget, genres, review floor, years)."

    # When the model judged a shortlist, this entry shows what the formula alone ranked.
    ranked = shortlist if any(f.name == "gemini_fit_check" for f in followups) else recommendations
    label = (f"Recommended {len(ranked)} of {len(candidates):,} matching games" if ranked is recommendations
             else f"Ranked {len(candidates):,} matching games, kept the top {len(ranked)}")
    if liked_names:
        label += f" (like {', '.join(liked_names)})"
    return ToolResult(
        data=data, label=label,
        columns=["Game", "Match", *_GAME_TABLE_COLUMNS[1:]],
        rows=[[r["name"], f"{r['match_score']}", *_game_table_row(r)[1:]] for r in ranked],
        row_count=len(ranked), followups=followups,
    )


_GROUPINGS = {
    "genre": ("g.genre_name",
              "JOIN bridge_game_genre bg ON bg.game_sk = dg.game_sk JOIN dim_genre g ON g.genre_sk = bg.genre_sk",
              "games DESC"),
    "release_year": ("CAST(substr(dg.release_date, 1, 4) AS INT)", "", "grp"),
    "platform": ("p.platform_combo", "", "games DESC"),
    "price_band": ("""CASE WHEN f.price_usd = 0 THEN '1. Free'
                           WHEN f.price_usd < 5 THEN '2. Under $5'
                           WHEN f.price_usd < 10 THEN '3. $5-10'
                           WHEN f.price_usd < 20 THEN '4. $10-20'
                           WHEN f.price_usd < 40 THEN '5. $20-40'
                           ELSE '6. $40+' END""", "", "grp"),
    "required_age": ("COALESCE(dg.required_age, 0)", "", "grp"),
}


def aggregate_stats(conn: sqlite3.Connection, group_by: str, genre: Any = None,
                    min_reviews: Any = None, limit: Any = 40) -> ToolResult:
    _require_data(conn)
    if group_by not in _GROUPINGS:
        raise ToolError(f"group_by must be one of: {', '.join(_GROUPINGS)}.")
    expression, join, order = _GROUPINGS[group_by]
    limit = _clamp_limit(limit, 40, 60)

    where, params = ["1 = 1"], []
    genre_names = _str_list(genre)
    if genre_names:
        (genre_sk, genre_name), = _resolve_genres(conn, genre_names[:1])
        where.append("EXISTS (SELECT 1 FROM bridge_game_genre b2 WHERE b2.game_sk = dg.game_sk AND b2.genre_sk = ?)")
        params.append(genre_sk)
    review_floor = _opt_int(min_reviews, "min_reviews")
    if review_floor:
        where.append(f"{_TOTAL_REVIEWS} >= ?")
        params.append(review_floor)

    sql = f"""
        SELECT {expression} AS grp,
               COUNT(DISTINCT dg.game_sk) AS games,
               ROUND(AVG(f.price_usd), 2) AS avg_price_usd,
               ROUND(100.0 * SUM(f.price_usd = 0) / COUNT(*), 1) AS pct_free,
               ROUND(AVG(f.discount_pct), 1) AS avg_discount_pct,
               ROUND(100.0 * SUM(f.positive_reviews) / NULLIF(SUM({_TOTAL_REVIEWS}), 0), 1) AS review_score_pct,
               SUM({_TOTAL_REVIEWS}) AS total_reviews,
               ROUND(AVG(f.average_playtime_mins) / 60.0, 1) AS avg_playtime_hours
        {_LATEST_FACTS} {join}
        WHERE {' AND '.join(where)}
        GROUP BY grp HAVING grp IS NOT NULL
        ORDER BY {order}
        LIMIT ?
    """
    result = _rows(conn, sql, [*params, limit])
    columns = ["group", "games", "avg_price_usd", "pct_free", "avg_discount_pct",
               "review_score_pct", "total_reviews", "avg_playtime_hours"]
    records = []
    for r in result:
        record = dict(zip(columns, tuple(r)))
        if group_by == "price_band":
            record["group"] = record["group"].split(". ", 1)[1]
        records.append(record)
    label = f"Computed statistics by {group_by.replace('_', ' ')}" + (f" for {genre_names[0]}" if genre_names else "")
    return ToolResult(
        data={"group_by": group_by, "genre_filter": genre_names[:1] or None,
              "note": "review_score_pct is weighted by review count; prices are USD", "rows": records},
        label=label,
        columns=["Group", "Games", "Avg price", "% free", "Avg discount", "Review score %", "Reviews", "Avg playtime (h)"],
        rows=[[r[c] for c in columns] for r in records], row_count=len(records),
    )


def run_sql(conn: sqlite3.Connection, query: str, purpose: Any = None) -> ToolResult:
    try:
        result = sql_console.run_readonly_query(conn, str(query or ""))
    except (sql_console.QueryError, sqlite3.Error) as exc:
        raise ToolError(f"SQL error: {str(exc).rstrip('.')}. Fix the query and try again.") from exc
    columns, rows = result["columns"], result["rows"]
    data = {
        "columns": columns,
        "rows": [dict(zip(columns, (_round(v) for v in row))) for row in rows[:MODEL_ROW_LIMIT]],
        "row_count": result["row_count"],
        "truncated": result["truncated"] or result["row_count"] > MODEL_ROW_LIMIT,
    }
    if data["truncated"]:
        data["note"] = f"Only the first {MODEL_ROW_LIMIT} rows are shown to you; aggregate or add a LIMIT."
    return ToolResult(
        data=data, label=str(purpose or "Ran a SQL query"), columns=columns,
        rows=[[_round(v) for v in row] for row in rows[:UI_ROW_LIMIT]],
        row_count=result["row_count"], sql=str(query).strip(),
    )


# ------------------------------------------------------------------------ registry

_GAME_REF = {"type": "string", "description": "Game name (or part of it) or Steam app id."}

TOOLS: list[Tool] = [
    Tool(
        name="get_database_overview",
        description="Summary of what is in the warehouse: number of games, snapshot dates, release years, "
                    "average price, share of free games, overall review score, top genres, most-reviewed games. "
                    "Use for 'what data do we have' questions and to check the warehouse isn't empty.",
        parameters={"type": "object", "properties": {}},
        run=get_database_overview,
    ),
    Tool(
        name="list_genres",
        description="All genre names with how many games have each. Use to find exact genre names.",
        parameters={"type": "object", "properties": {}},
        run=list_genres,
    ),
    Tool(
        name="search_games",
        description="Find games whose name contains the given text (exact and prefix matches first, then by "
                    "number of reviews). Returns price, review score, genres, release date, platforms.",
        parameters={"type": "object", "properties": {
            "query": {"type": "string", "description": "Text to look for in game names."},
            "limit": {"type": "integer", "description": "Max results, 1-25 (default 10)."},
        }, "required": ["query"]},
        run=search_games,
    ),
    Tool(
        name="get_game_details",
        description="Everything known about one game: genres, price/discount, review score, owners, playtime, "
                    "platforms, price history across snapshots, and how its price and reviews compare to the "
                    "average of each of its genres.",
        parameters={"type": "object", "properties": {"game": _GAME_REF}, "required": ["game"]},
        run=get_game_details,
    ),
    Tool(
        name="recommend_games",
        description="The recommendation engine. Filters the catalogue by the user's preferences and ranks the "
                    "rest: by a review-confidence score that accounts for review count (so 95% of 10,000 "
                    "reviews beats 100% of 3) plus popularity, and - when liked_games is given - by genre "
                    "similarity to the games the user likes. Each result has a 'why' list. Non-game software "
                    "categories are excluded automatically. Use this for any recommendation or 'games like X'. "
                    "Titles you add in ai_suggestions are checked against the same limits and returned "
                    "separately under gemini_suggestions.",
        parameters={"type": "object", "properties": {
            "genres": {"type": "array", "items": {"type": "string"},
                       "description": "Genres to include, e.g. ['RPG', 'Strategy']. Exact names from list_genres."},
            "match_all_genres": {"type": "boolean",
                                 "description": "true = game must have ALL listed genres; false (default) = ANY."},
            "exclude_genres": {"type": "array", "items": {"type": "string"},
                               "description": "Genres to leave out, e.g. ['Early Access', 'Free To Play']."},
            "liked_games": {"type": "array", "items": {"type": "string"},
                            "description": "EVERY game the user said they like, anywhere in the conversation, by "
                                           "official English title ('Wiedzmin 3' -> 'The Witcher 3: Wild "
                                           "Hunt'). Results are ranked by similarity to them; without this "
                                           "they are just generally popular games. Pass [] only if the user "
                                           "named none. They are excluded from the results."},
            "exclude_games": {"type": "array", "items": {"type": "string"},
                              "description": "Games the user already owns/played or rejected."},
            "max_price": {"type": "number", "description": "Budget in USD (0 = free games only)."},
            "min_price": {"type": "number", "description": "Minimum price in USD."},
            "on_sale_only": {"type": "boolean", "description": "Only games with an active discount."},
            "platforms": {"type": "array", "items": {"type": "string", "enum": ["windows", "mac", "linux"]},
                          "description": "Platforms the user plays on. With several, a game that runs on ANY of "
                                         "them matches: 'I play on Windows and Mac' -> ['windows', 'mac']."},
            "require_all_platforms": {"type": "boolean",
                                      "description": "true ONLY if the user says the game itself must run on every "
                                                     "listed platform, e.g. to play it on both computers."},
            "min_review_score": {"type": "number", "description": "Minimum % positive reviews, e.g. 85."},
            "min_reviews": {"type": "integer",
                            "description": f"Minimum number of reviews (default {DEFAULT_MIN_REVIEWS})."},
            "release_year_from": {"type": "integer"},
            "release_year_to": {"type": "integer"},
            "max_required_age": {"type": "integer",
                                 "description": "Age rating ceiling, e.g. 12 for a child (0 = no rating)."},
            "sort_by": {"type": "string", "enum": list(_SORTS),
                        "description": "Leave at best_match (default) unless the user asks for a specific "
                                       "order - also when they have no preferences ('just recommend "
                                       "something'): it balances reviews and popularity. popularity ignores "
                                       "review quality, so use it ONLY when they ask for the most popular / "
                                       "most played games. Others: review_score, hidden_gems "
                                       "(great reviews, under 2,000 reviews), price_low, price_high, newest, "
                                       "biggest_discount, longest_playtime."},
            "limit": {"type": "integer", "description": f"How many games, 1-{MAX_RECOMMENDATIONS} (default 8)."},
            "ai_suggestions": {"type": "array", "items": {"type": "string"},
                               "description": "6-8 real games YOU recommend from your own knowledge for this "
                                              "user's taste (theme, story, gameplay, mood), as exact titles. Fill "
                                              "this in whenever the user describes a taste, mood ('something "
                                              "relaxing'), theme or liked games. Pass [] only for factual "
                                              "rankings (cheapest, newest, top rated). Don't repeat games the "
                                              "user named."},
        }, "required": ["liked_games", "ai_suggestions"]},
        run=recommend_games,
    ),
    Tool(
        name="aggregate_stats",
        description="Grouped statistics over the catalogue: number of games, average price, % free, average "
                    "discount, review score, total reviews and average playtime per group. Optionally limited "
                    "to one genre. Use for comparisons like 'which genres are best rated' or 'price by year'.",
        parameters={"type": "object", "properties": {
            "group_by": {"type": "string", "enum": list(_GROUPINGS)},
            "genre": {"type": "string", "description": "Optional: only games of this genre."},
            "min_reviews": {"type": "integer", "description": "Optional: only games with at least this many reviews."},
            "limit": {"type": "integer", "description": "Max groups (default 40)."},
        }, "required": ["group_by"]},
        run=aggregate_stats,
    ),
    Tool(
        name="run_sql",
        description="Run ONE read-only SQLite query (SELECT or WITH ... SELECT) against the warehouse and get "
                    f"the rows back (at most {MODEL_ROW_LIMIT} shown to you). Use only when the other tools "
                    "can't answer. Always include a LIMIT for row listings. The connection is read-only: "
                    "writes are rejected.",
        parameters={"type": "object", "properties": {
            "query": {"type": "string", "description": "A single SQLite SELECT statement."},
            "purpose": {"type": "string", "description": "Short description shown to the user, "
                                                         "e.g. 'Top 10 most expensive RPGs'."},
        }, "required": ["query", "purpose"]},
        run=run_sql,
    ),
]

TOOLS_BY_NAME = {tool.name: tool for tool in TOOLS}


def execute(
    conn: sqlite3.Connection, name: str, args: dict[str, Any] | None, judge: FitJudge | None = None,
) -> tuple[ToolResult | None, str | None, float]:
    """Runs one tool call. Returns (result, error message, elapsed ms). Unknown
    arguments are dropped rather than failing the call - the model occasionally adds
    a harmless extra key."""
    started = time.monotonic()
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        return None, f"Unknown tool '{name}'. Available: {', '.join(TOOLS_BY_NAME)}.", 0.0
    allowed = tool.parameters.get("properties", {})
    kwargs = {k: v for k, v in (args or {}).items() if k in allowed}
    # These are declared required only so the model decides about them every time (it
    # sometimes forgot the liked game); a call without them is still perfectly usable.
    optional = {"liked_games", "ai_suggestions"}
    missing = [k for k in tool.parameters.get("required", []) if k not in kwargs and k not in optional]
    try:
        if missing:
            raise ToolError(f"Missing required argument(s): {', '.join(missing)}.")
        if tool.run is recommend_games:
            kwargs["judge"] = judge
        result = tool.run(conn, **kwargs)
        return result, None, (time.monotonic() - started) * 1000
    except ToolError as exc:
        return None, str(exc), (time.monotonic() - started) * 1000
