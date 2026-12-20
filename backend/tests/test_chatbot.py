import pytest
from google.genai import types as genai_types

from app import db, quota_guard
from app.chatbot import agent, tools

# (app_id, name, genres, price, discount, positive, negative, platform_combo, release_date)
GAMES = [
    ("1", "Hades", ["Action", "Indie", "RPG"], 24.99, 0, 270000, 5000, "Windows+Mac", "2020-09-17"),
    ("2", "Dead Cells", ["Action", "Indie"], 24.99, 0, 90000, 5000, "Windows+Mac+Linux", "2018-08-06"),
    ("3", "Rogue Legacy", ["Action", "Indie", "RPG"], 14.99, 50, 20000, 1000, "Windows+Mac+Linux", "2013-06-27"),
    ("4", "Tiny Perfect", ["Action", "Indie", "RPG"], 4.99, 0, 3, 0, "Windows", "2023-01-01"),
    ("5", "Farm Sim", ["Simulation", "Casual"], 9.99, 0, 50000, 2000, "Windows", "2016-02-26"),
    ("6", "Photo Tool Pro", ["Utilities", "Photo Editing"], 9.99, 0, 80000, 1000, "Windows", "2019-01-01"),
    ("7", "Free Brawler", ["Action", "Free To Play"], 0.0, 0, 40000, 15000, "Windows", "2021-05-05"),
    ("8", "Rogue Legacy", ["Action", "Indie", "RPG"], 9.99, 0, 500, 50, "Windows", "2014-01-01"),  # same-name duplicate
]


def _seed(conn):
    for app_id, name, genres, price, discount, pos, neg, combo, released in GAMES:
        conn.execute(
            "INSERT INTO dim_game (app_id, game_name, release_date, required_age, estimated_owners) "
            "VALUES (?, ?, ?, 0, '0 - 20000')",
            (app_id, name, released),
        )
        game_sk = conn.execute("SELECT game_sk FROM dim_game WHERE app_id = ?", (app_id,)).fetchone()[0]
        for genre in genres:
            conn.execute("INSERT OR IGNORE INTO dim_genre (genre_name) VALUES (?)", (genre,))
            genre_sk = conn.execute("SELECT genre_sk FROM dim_genre WHERE genre_name = ?", (genre,)).fetchone()[0]
            conn.execute("INSERT INTO bridge_game_genre (game_sk, genre_sk) VALUES (?, ?)", (game_sk, genre_sk))
        platform_sk = conn.execute("SELECT platform_sk FROM dim_platform WHERE platform_combo = ?", (combo,)).fetchone()[0]
        conn.execute(
            "INSERT INTO fact_game (game_sk, date_sk, platform_sk, price_usd, discount_pct, peak_ccu, "
            "positive_reviews, negative_reviews, average_playtime_mins) VALUES (?, 20261203, ?, ?, ?, 0, ?, ?, 600)",
            (game_sk, platform_sk, price, discount, pos, neg),
        )
    conn.commit()


@pytest.fixture()
def ro(conn):
    _seed(conn)
    readonly = db.get_readonly_connection()
    yield readonly
    readonly.close()


def _names(result):
    return [r["name"] for r in result.data["recommendations"]]


def test_wilson_ranks_many_good_reviews_above_a_few_perfect_ones():
    assert tools.wilson_lower_bound(970, 1000) > tools.wilson_lower_bound(3, 3)


def test_recommend_ranks_by_confidence_not_raw_percentage(ro):
    names = _names(tools.recommend_games(ro, genres=["RPG"], min_reviews=0))
    # "Tiny Perfect" is 100% positive - but from only 3 reviews.
    assert names.index("Hades") < names.index("Tiny Perfect")


def test_recommend_like_a_game_excludes_it_and_prefers_similar_genres(ro):
    names = _names(tools.recommend_games(ro, liked_games=["Hades"], limit=4))
    assert "Hades" not in names
    assert names[0] in ("Rogue Legacy", "Dead Cells")
    assert names.index("Rogue Legacy") < names.index("Farm Sim")


def test_recommend_applies_budget_and_platform_filters(ro):
    result = tools.recommend_games(ro, max_price=15, platforms=["linux"])
    assert _names(result) == ["Rogue Legacy"]
    assert result.data["criteria"]["max_price"] == 15


def test_recommend_leaves_out_software_unless_asked_for(ro):
    assert "Photo Tool Pro" not in _names(tools.recommend_games(ro, limit=25))
    assert _names(tools.recommend_games(ro, genres=["Utilities"])) == ["Photo Tool Pro"]


def test_recommend_shows_each_title_once(ro):
    assert _names(tools.recommend_games(ro, genres=["RPG"], min_reviews=0)).count("Rogue Legacy") == 1


def test_recommend_reports_liked_games_it_could_not_find(ro):
    result = tools.recommend_games(ro, liked_games=["Hades", "Nonexistent Game 3000"])
    assert result.data["games_not_found"] == ["Nonexistent Game 3000"]


def test_unknown_genre_error_lists_the_valid_names(ro):
    result, error, _ = tools.execute(ro, "recommend_games", {"genres": ["Shooter"]})
    assert result is None
    assert "Shooter" in error and "RPG" in error


def test_search_finds_partial_names_best_match_first(ro):
    result = tools.search_games(ro, "rogue")
    assert [m["name"] for m in result.data["matches"]] == ["Rogue Legacy"]
    assert result.data["matches"][0]["total_reviews"] == 21000  # the more-reviewed duplicate


def test_game_details_include_genre_comparison(ro):
    data = tools.get_game_details(ro, "hades").data
    assert data["name"] == "Hades"
    assert {c["genre"] for c in data["genre_comparison"]} == {"Action", "Indie", "RPG"}
    assert data["store_url"].endswith("/app/1")


def test_aggregate_stats_by_price_band(ro):
    groups = {r["group"]: r["games"] for r in tools.aggregate_stats(ro, "price_band").data["rows"]}
    assert groups["Free"] == 1
    assert groups["$20-40"] == 2


def test_run_sql_returns_rows(ro):
    result = tools.run_sql(ro, "SELECT COUNT(*) AS n FROM dim_game", "Count games")
    assert result.data["rows"] == [{"n": len(GAMES)}]
    assert result.sql == "SELECT COUNT(*) AS n FROM dim_game"


@pytest.mark.parametrize("query", [
    "DELETE FROM fact_game",
    "WITH x AS (SELECT 1) DELETE FROM fact_game",  # starts with WITH, still a write
    "UPDATE fact_game SET price_usd = 0",
])
def test_run_sql_cannot_modify_data(ro, query):
    result, error, _ = tools.execute(ro, "run_sql", {"query": query, "purpose": "x"})
    assert result is None and error
    assert ro.execute("SELECT COUNT(*) FROM fact_game").fetchone()[0] == len(GAMES)


def test_tools_explain_an_empty_warehouse(conn):
    readonly = db.get_readonly_connection()
    try:
        result, error, _ = tools.execute(readonly, "recommend_games", {})
        assert result is None and "Upload" in error
        overview, error, _ = tools.execute(readonly, "get_database_overview", {})
        assert error is None and overview.data["empty"] is True
    finally:
        readonly.close()


def test_execute_rejects_unknown_tools_and_missing_arguments(ro):
    assert "Unknown tool" in tools.execute(ro, "drop_everything", {})[1]
    assert "query" in tools.execute(ro, "search_games", {})[1]


# ----------------------------------------------------------------- the agent loop


def _function_call_response(name, args):
    return genai_types.GenerateContentResponse(candidates=[genai_types.Candidate(content=genai_types.Content(
        role="model", parts=[genai_types.Part(function_call=genai_types.FunctionCall(name=name, args=args, id="c1"))],
    ))])


def _text_response(text):
    return genai_types.GenerateContentResponse(candidates=[genai_types.Candidate(content=genai_types.Content(
        role="model", parts=[genai_types.Part(text=text)],
    ))])


@pytest.fixture()
def fake_gemini(ro, monkeypatch):
    """Replaces the Gemini call with a scripted list of responses; records every call."""
    monkeypatch.setattr(quota_guard, "check_and_reserve_chat", lambda: None)
    calls = []

    def install(responses):
        def fake_call(contents, models, config=None):
            calls.append({"contents": list(contents), "config": config})
            return responses.pop(0), models[0]
        monkeypatch.setattr(agent.llm_etl_generator, "call_gemini", fake_call)
        return calls

    return install


def test_chat_runs_the_requested_tool_and_returns_its_answer(fake_gemini):
    calls = fake_gemini([
        _function_call_response("search_games", {"query": "hades"}),
        _text_response("**Hades** costs $24.99."),
    ])

    result = agent.chat([{"role": "user", "content": "How much is Hades?"}])

    assert result["reply"] == "**Hades** costs $24.99."
    assert [s["tool"] for s in result["steps"]] == ["search_games"]
    assert result["steps"][0]["rows"][0][0] == "Hades"
    # The second call carries the model's function call and our function response.
    function_response = calls[1]["contents"][-1].parts[0].function_response
    assert function_response.name == "search_games"
    assert function_response.response["result"]["matches"][0]["name"] == "Hades"


def test_chat_feeds_tool_errors_back_to_the_model(fake_gemini):
    calls = fake_gemini([
        _function_call_response("recommend_games", {"genres": ["Shooter"]}),
        _function_call_response("recommend_games", {"genres": ["Action"]}),
        _text_response("Here you go."),
    ])

    result = agent.chat([{"role": "user", "content": "Shooters please"}])

    assert result["steps"][0]["error"] and result["steps"][1]["error"] is None
    assert "Valid genre names" in calls[1]["contents"][-1].parts[0].function_response.response["error"]


def test_chat_forces_an_answer_after_the_round_limit(fake_gemini, monkeypatch):
    monkeypatch.setattr(agent, "MAX_TOOL_ROUNDS", 2)
    calls = fake_gemini([
        _function_call_response("list_genres", {}),
        _function_call_response("list_genres", {}),
        _text_response("Final answer."),
    ])

    result = agent.chat([{"role": "user", "content": "Loop forever"}])

    assert result["reply"] == "Final answer."
    assert calls[-1]["config"].tool_config.function_calling_config.mode == "NONE"


def test_chat_requires_the_conversation_to_end_with_the_user():
    with pytest.raises(agent.ChatInputError):
        agent.chat([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])


def test_chat_drops_a_leading_assistant_greeting():
    contents = agent._to_contents([
        {"role": "assistant", "content": "Hi! How can I help?"},
        {"role": "user", "content": "Recommend a game"},
    ])
    assert [c.role for c in contents] == ["user"]


# ------------------------------------------------- games suggested by the model itself


def _checks(result):
    step = next(f for f in result.followups if f.name == "gemini_suggestions")
    return {row[0]: row[1] for row in step.rows}


def test_ai_suggestions_are_checked_against_the_data_and_the_users_limits(ro):
    result = tools.recommend_games(
        ro, liked_games=["Dead Cells"], genres=["RPG"], max_price=15, platforms=["windows"], limit=1,
        ai_suggestions=["Hades", "Farm Sim", "Dead Cells", "A Game That Does Not Exist", "Tiny Perfect", "Photo Tool Pro"],
    )
    checks = _checks(result)
    assert "over budget" in checks["Hades"]
    assert checks["Farm Sim"] == "Passed"  # not an RPG: suggestions may go beyond the genre filter
    assert "already liked" in checks["Dead Cells"]
    assert "not in the database" in checks["A Game That Does Not Exist"]
    assert "too few reviews" in checks["Tiny Perfect"]
    assert "excluded genre" in checks["Photo Tool Pro"]
    assert [g["name"] for g in result.data["gemini_suggestions"]["passed"]] == ["Farm Sim"]
    assert len(result.data["gemini_suggestions"]["rejected"]) == 5


def test_ai_suggestion_already_in_the_database_list_is_marked_as_agreement(ro):
    result = tools.recommend_games(ro, genres=["RPG"], ai_suggestions=["hades"])
    # It stays in the model's own list too, so the answer never claims an agreement the
    # user can't see.
    assert [(g["name"], g["also_in_database_list"]) for g in result.data["gemini_suggestions"]["passed"]] == [("Hades", True)]
    assert "Hades (say it is also in the first list)" in result.data["how_to_present"]
    assert next(r for r in result.data["recommendations"] if r["name"] == "Hades")["also_suggested_by_gemini"]


def test_ai_suggestions_do_not_change_the_database_ranking(ro):
    plain = tools.recommend_games(ro, liked_games=["Hades"])
    assert plain.followups == [] and "gemini_suggestions" not in plain.data
    assert _names(plain) == _names(tools.recommend_games(ro, liked_games=["Hades"], ai_suggestions=["Free Brawler"]))


def test_ai_suggestion_with_weak_reviews_is_rejected_unless_the_user_allows_it(conn):
    _seed(conn)
    conn.execute("UPDATE fact_game SET negative_reviews = 60000 WHERE positive_reviews = 40000")
    conn.commit()
    assert "reviews too low (40%)" in _checks(tools.recommend_games(conn, ai_suggestions=["Free Brawler"], limit=1))["Free Brawler"]
    allowed = tools.recommend_games(conn, ai_suggestions=["Free Brawler"], limit=1, min_review_score=30)
    assert _checks(allowed)["Free Brawler"] == "Passed"


@pytest.mark.parametrize("suggested, stored, matches", [
    ("The Witcher 3: Wild Hunt", "The Witcher® 3 - Wild Hunt", True),
    ("Dragon Age: Inquisition", "Dragon Age™ Inquisition", True),
    ("Baldurs Gate", "Baldur's Gate: Enhanced Edition", True),
    ("Divinity: Original Sin 2 - Definitive Edition", "Divinity: Original Sin 2", True),
    ("Oblivion Game of the Year Edition", "Oblivion® Game of the Year Edition (2009)", True),
    ("The Witcher 3: WildHunt", "The Witcher® 3: Wild Hunt", True),
    ("Gothic", "Gothic 3", False),
    ("Dark Souls", "Dark Souls III", False),
    ("!!!", "Gothic", False),
])
def test_suggested_titles_must_be_the_same_game_not_a_partial_match(conn, suggested, stored, matches):
    _seed(conn)
    conn.execute("UPDATE dim_game SET game_name = ? WHERE app_id = '1'", (stored,))
    conn.commit()
    found = tools._find_exact_title(conn, suggested)
    assert (found is not None and found["game_name"] == stored) if matches else found is None


def test_chat_shows_the_suggestion_check_as_its_own_step(fake_gemini):
    calls = fake_gemini([
        _function_call_response("recommend_games", {"liked_games": ["Dead Cells"], "ai_suggestions": ["Farm Sim", "Nope"]}),
        _text_response('{"games": [{"id": 1, "fit": "no", "reason": "other"}, {"id": 2, "fit": "strong", "reason": "fast combat"}]}'),
        _text_response("Two lists."),
    ])
    result = agent.chat([{"role": "user", "content": "Like Dead Cells"}])
    assert "- Like Dead Cells" in "".join(calls[1]["contents"])  # the judge sees what the user wrote
    assert [s["tool"] for s in result["steps"]] == ["recommend_games", "gemini_fit_check", "gemini_suggestions"]
    assert [r[1] for r in result["steps"][1]["rows"]][0] == "Fits"
    assert len(calls[2]["contents"][-1].parts) == 1  # still one response per function call


def test_several_platforms_mean_any_of_them_unless_all_are_required(ro):
    # "I play on Windows and Mac" used to drop every Windows-only game.
    either = tools.recommend_games(ro, platforms=["mac", "windows"], limit=25, ai_suggestions=["Free Brawler"])
    assert "Farm Sim" in _names(either) and "Hades" in _names(either)  # Windows-only and Windows+Mac
    assert _checks(either)["Free Brawler"].startswith("Passed")

    both = tools.recommend_games(ro, platforms=["mac", "windows"], require_all_platforms=True, limit=25,
                                 ai_suggestions=["Free Brawler"])
    assert "Farm Sim" not in _names(both) and "Hades" in _names(both)
    assert _checks(both)["Free Brawler"] == "Rejected: does not run on mac"


def test_no_heading_is_requested_when_no_suggestion_passed(ro):
    result = tools.recommend_games(ro, platforms=["linux"], ai_suggestions=["Hades"])
    assert _checks(result)["Hades"] == "Rejected: does not run on linux"
    assert "do NOT write a heading" in result.data["how_to_present"]


def test_liked_game_is_found_despite_a_missing_space(ro):
    result = tools.recommend_games(ro, liked_games=["DeadCells"])
    assert "games_not_found" not in result.data
    assert "Dead Cells" not in _names(result) and result.data["criteria"]["liked_games_used"] == ["Dead Cells"]


def test_judged_games_replace_the_formulas_order(ro):
    def judge(candidates):
        assert "Hades" not in [g["name"] for g in candidates]
        return {g["app_id"]: {"Free Brawler": ("strong", "fast fights"), "Farm Sim": ("partly", "long game")}.get(
            g["name"], ("no", "different")) for g in candidates}

    result = tools.recommend_games(ro, liked_games=["Hades"], judge=judge)
    assert _names(result) == ["Free Brawler", "Farm Sim"]  # strong first, partial fits only fill up
    assert result.data["recommendations"][0]["why"][0] == "fast fights"
    check = result.followups[0]
    assert check.name == "gemini_fit_check" and ["Dead Cells", "Does not fit", "different", "Action, Indie"] in check.rows
    assert "Dead Cells" in [r[0] for r in result.rows]  # the first entry still shows the formula's ranking


def test_partial_fits_are_left_out_when_enough_games_really_fit(ro):
    strong = {"Dead Cells", "Rogue Legacy", "Free Brawler"}
    judge = lambda c: {g["app_id"]: ("strong" if g["name"] in strong else "partly", "x") for g in c}
    assert set(_names(tools.recommend_games(ro, liked_games=["Hades"], judge=judge))) == strong


@pytest.mark.parametrize("verdict", [None, "none fit"])
def test_formula_order_is_used_when_the_judge_fails_or_accepts_nothing(ro, verdict):
    judge = (lambda c: None) if verdict is None else (lambda c: {g["app_id"]: ("no", "x") for g in c})
    assert _names(tools.recommend_games(ro, liked_games=["Hades"], judge=judge)) == _names(
        tools.recommend_games(ro, liked_games=["Hades"]))


def test_factual_rankings_are_not_judged(ro):
    def judge(candidates):
        raise AssertionError("must not be called")
    tools.recommend_games(ro, genres=["RPG"], judge=judge)
    tools.recommend_games(ro, liked_games=["Hades"], sort_by="price_low", judge=judge)


@pytest.mark.parametrize("answer", ["not json", '{"games": []}', '{"games": [{"id": 99, "fit": "strong", "reason": ""}]}'])
def test_chat_survives_a_broken_judge_answer(fake_gemini, answer):
    fake_gemini([
        _function_call_response("recommend_games", {"liked_games": ["Hades"]}),
        _text_response(answer),
        _text_response("Here you go."),
    ])
    result = agent.chat([{"role": "user", "content": "Like Hades"}])
    assert result["reply"] == "Here you go." and [s["tool"] for s in result["steps"]] == ["recommend_games"]
