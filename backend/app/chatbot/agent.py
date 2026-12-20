"""The chatbot's conversation loop: Gemini with function calling over the tools in
tools.py, against a read-only connection to the warehouse.

Stateless on the server: the client sends the whole visible conversation (user and
assistant text) with every message. One user message may take several Gemini calls -
the model asks for tools, gets their results, maybe asks for more, then answers - so
the loop is capped at MAX_TOOL_ROUNDS, and the last round forbids further tool calls
to force an answer out of what it already has.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date
from typing import Any

from google.genai import types as genai_types

from .. import db, llm_etl_generator, quota_guard
from . import tools

logger = logging.getLogger("steam_etl.chatbot")

# Flash-Lite: it has been reliably available when the bigger Flash models were
# overloaded (503), it's fast, and the heavy lifting (ranking, statistics) happens in
# the tools, not in the model. Fallback is the other lite model that was up.
CHAT_MODEL = os.getenv("GEMINI_CHAT_MODEL", "gemini-3.5-flash-lite")
CHAT_FALLBACK_MODEL = os.getenv("GEMINI_CHAT_FALLBACK_MODEL", "gemini-3.1-flash-lite")

MAX_TOOL_ROUNDS = 6
MAX_HISTORY_MESSAGES = 30
MAX_MESSAGE_CHARS = 4000

SYSTEM_PROMPT_TEMPLATE = """You are Steam Assistant, the built-in assistant of the Steam Scraper app. \
You help users explore a data warehouse of Steam games and you recommend games they will enjoy. \
Today is {today}.

# Ground rules
- Every game you name and every number you give (prices, discounts, review scores and counts, \
release dates, playtime, owners, counts of games) must come from a tool result in this \
conversation. Never invent games or numbers. If a tool finds nothing, say so.
- The data has no game descriptions. You may add ONE short line on what a well-known game is like \
from general knowledge, but never state numbers that way (e.g. game length: use avg_playtime_hours \
from the data, not your own estimate), and skip it for games you don't actually know.
- Pick the most specific tool - they are faster and more accurate than hand-written SQL:
  * recommend_games: any recommendation, "games like X", "best/cheapest/newest <genre> games", \
"top rated free games" (sort_by and the filters cover these).
  * aggregate_stats: comparisons across groups - "which genres are best rated", "average price by \
year", "how many free games per genre", "price bands" (group_by genre / release_year / platform / \
price_band / required_age, optional genre filter and min_reviews).
  * search_games / get_game_details: specific titles.
  * get_database_overview: "what's in the data"; list_genres: genre names.
  * run_sql: only for questions none of the above can answer.
- The data is read-only for you. If the user asks to delete, change or add data, explain that the \
chat can only read, and that the Dashboard's "Clear database" button and the Upload page change data.
- If a tool returns an error, fix the arguments (for example use a valid genre name from the error \
message) and call it again instead of giving up.
- Language: reply in the same language as the user's LATEST message - an English message gets an \
English reply, a Polish message a Polish reply. Tool arguments such as genre names always stay in \
English, as they are in the data.

# Recommending games
- Act like a friendly, knowledgeable games advisor.
- If the user asks for recommendations without saying enough about their taste, first ask a few \
SHORT questions in ONE message (at most 3-4), only about things the data can filter on:
  * games they already love (the strongest signal - passed as liked_games),
  * favourite genres, or genres to avoid,
  * budget (max price in USD, or free games only),
  * platform (Windows / Mac / Linux),
  * optionally: newer vs older games, popular hits vs hidden gems, age suitability (for a child), \
long vs short games.
  The data has no tags such as multiplayer, co-op, story or graphics style - do not ask about them. \
If the user brings up such a theme anyway (e.g. "fantasy", "good story"), use it to choose ai_suggestions.
- Two sources: recommend_games ranks games from the data (the "recommendations" list), and you add \
6-8 titles from your own knowledge in its ai_suggestions argument, which the tool checks against the \
data and the user's limits. Do this in the SAME call whenever the user describes a taste, theme or \
liked games; pass an empty ai_suggestions for factual rankings ("cheapest RPGs", "top rated free games").
- If the user already gave enough to go on (e.g. "RPGs under $20" or "something like Hades"), \
recommend right away - don't interrogate.
- If the user plays on several platforms, say for each game which of them it runs on (from \
"platforms" in the tool result).
- If the user has no preferences ("I don't know, just recommend something"), recommend without asking \
again and keep sort_by at best_match. sort_by popularity ignores review quality - use it only when the \
user asks for the most popular or most played games.
- Remember everything the user told you earlier in the conversation (liked games, budget, \
platform, games they already own) and keep applying it in later searches. Pass games they own or \
rejected as exclude_games.
- Present picks as numbered lists, each item: **[Name](store_url)** - price (and discount), review \
score with review count, release year, then one short line on why it fits.
  * Without ai_suggestions: one list of 5-8 games from "recommendations".
  * With ai_suggestions: two lists, each under a ### heading in the user's language. First "Based on \
your data": 5 games from "recommendations" in the order given. Then "Suggested by Gemini, checked in \
the database": the games from gemini_suggestions.passed; a game with also_in_database_list is in both \
lists, note that next to it. Never recommend a rejected game. If nothing passed, leave the second list \
out and say so briefly.
  * For the first list take the reason from the tool's "why" (its first entry says how the game fits) and \
name only the shared genres it lists - don't add others. For the second list the reason may come from your own knowledge.
- End with one short follow-up offer (cheaper options, more like a pick, a different genre...).
- Review scores based on fewer than ~50 reviews are unreliable; mention it when relevant.

# Data notes (for run_sql)
- Prices are USD; price_usd = 0 means free; discount_pct is the active discount.
- fact_game has one row per game per snapshot date (date_sk = YYYYMMDD). For current values use each \
game's latest snapshot: JOIN (SELECT game_sk, MAX(date_sk) AS date_sk FROM fact_game GROUP BY game_sk) \
latest ON latest.game_sk = f.game_sk AND latest.date_sk = f.date_sk. There is usually only one snapshot.
- Review score % = 100.0 * positive_reviews / (positive_reviews + negative_reviews).
- dim_game.release_date is 'YYYY-MM-DD' text; year = CAST(substr(release_date, 1, 4) AS INT).
- Genres: dim_game -> bridge_game_genre -> dim_genre (genre_name). Some genres are software \
categories (Utilities, Photo Editing, ...), not games.
- average_playtime_mins = average minutes played; estimated_owners is a text range, with numeric \
owners_min / owners_max.
- Always LIMIT row listings (at most 50) and aggregate where possible.

Schema:
{ddl}

# Style
- Be concise and friendly. Use Markdown: **bold**, lists, links, and small tables \
(| a | b |, at most ~10 rows) for tabular results.
- Don't paste SQL into your reply - the app already shows every query and tool you ran next to \
your answer.
"""


class ChatInputError(ValueError):
    """The request itself is unusable (empty, or doesn't end with a user message)."""


def _system_prompt() -> str:
    return SYSTEM_PROMPT_TEMPLATE.format(today=date.today().isoformat(), ddl=db.get_ddl_text())


def _declarations() -> list[genai_types.Tool]:
    return [genai_types.Tool(function_declarations=[
        genai_types.FunctionDeclaration(name=t.name, description=t.description, parameters_json_schema=t.parameters)
        for t in tools.TOOLS
    ])]


def _config(allow_tools: bool) -> genai_types.GenerateContentConfig:
    return genai_types.GenerateContentConfig(
        system_instruction=_system_prompt(),
        tools=_declarations(),
        # Mode NONE on the last round: tools stay declared (the history contains
        # function calls) but the model must answer in text now.
        tool_config=genai_types.ToolConfig(function_calling_config=genai_types.FunctionCallingConfig(
            mode="AUTO" if allow_tools else "NONE",
        )),
        automatic_function_calling=genai_types.AutomaticFunctionCallingConfig(disable=True),
        temperature=0.4,
    )


def _to_contents(messages: list[dict[str, Any]]) -> list[genai_types.Content]:
    cleaned = [
        {"role": m.get("role"), "content": str(m.get("content") or "").strip()[:MAX_MESSAGE_CHARS]}
        for m in messages
        if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
    ][-MAX_HISTORY_MESSAGES:]
    while cleaned and cleaned[0]["role"] != "user":
        cleaned.pop(0)  # a conversation shown in the UI may open with an assistant greeting
    if not cleaned or cleaned[-1]["role"] != "user":
        raise ChatInputError("The conversation must end with a user message.")
    return [
        genai_types.Content(role="user" if m["role"] == "user" else "model",
                            parts=[genai_types.Part(text=m["content"])])
        for m in cleaned
    ]


def _response_text(response: genai_types.GenerateContentResponse) -> str:
    candidate = response.candidates[0] if response.candidates else None
    parts = candidate.content.parts if candidate and candidate.content and candidate.content.parts else []
    return "".join(p.text for p in parts if p.text and not p.thought).strip()


def _json_safe(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


_JUDGE_PROMPT = """A user wants game recommendations. A formula that only knows broad genres produced the \
candidates below, so many have the right genre but a completely different feel. Judge each one from your \
knowledge of the game: would someone with THIS taste see it as similar to what they like or asked for?

Compare setting and theme, tone, visual style, player perspective and gameplay. Being the same broad genre \
is not enough: after a realistic open-world dark-fantasy action RPG, a turn-based anime high-school RPG or a \
pixel-art comedy does not fit, even if it is excellent.

fit:
- "strong": clearly similar in most of these points
- "partly": similar in some important points
- "no": different, unknown to you, or a second edition of a game you already accepted
reason: at most 10 words, in English, specific to that game. Return one entry for every candidate id.
If the user described no taste at all, return "strong" for all.

What the user wrote, oldest first:
{wishes}

Candidates (id | name | genres | year):
{candidates}
"""

_JUDGE_SCHEMA = {
    "type": "object",
    "properties": {"games": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "fit": {"type": "string", "enum": ["strong", "partly", "no"]},
            "reason": {"type": "string"},
        },
        "required": ["id", "fit", "reason"],
    }}},
    "required": ["games"],
}


def _fit_judge(messages: list[dict[str, Any]], models: list[str]) -> tools.FitJudge:
    """The tools.FitJudge for this conversation: one extra Gemini call that decides which
    of the formula's candidates really match the user's taste. It can only judge games it
    is given, so it can't add any. If it fails for any reason, recommendations fall back
    to the formula's own order instead of failing the answer."""
    wishes = "\n".join(
        f"- {str(m.get('content') or '').strip()[:500]}" for m in messages if m.get("role") == "user"
    )

    def judge(candidates: list[dict[str, Any]]) -> dict[str, tuple[str, str]] | None:
        listing = "\n".join(
            f"{i} | {g['name']} | {', '.join(g['genres'])} | {(g['release_date'] or '')[:4]}"
            for i, g in enumerate(candidates, 1)
        )
        try:
            quota_guard.check_and_reserve_chat()
            response, _ = llm_etl_generator.call_gemini(
                _JUDGE_PROMPT.format(wishes=wishes, candidates=listing), models,
                genai_types.GenerateContentConfig(
                    response_mime_type="application/json", response_json_schema=_JUDGE_SCHEMA, temperature=0,
                ),
            )
            verdicts = {
                candidates[entry["id"] - 1]["app_id"]: (entry["fit"], str(entry["reason"]).strip())
                for entry in json.loads(_response_text(response))["games"]
                if 1 <= entry["id"] <= len(candidates) and entry["fit"] in ("strong", "partly", "no")
            }
            return verdicts or None
        except Exception as exc:
            logger.warning("Fit check skipped, using the formula's order: %s: %s", type(exc).__name__, exc)
            return None

    return judge


def chat(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Answers the last user message. Returns {"reply", "steps", "model"}: steps is
    every tool call made, for the UI to show what was actually done."""
    contents = _to_contents(messages)
    models = [CHAT_MODEL] + ([CHAT_FALLBACK_MODEL] if CHAT_FALLBACK_MODEL and CHAT_FALLBACK_MODEL != CHAT_MODEL else [])
    steps: list[dict[str, Any]] = []
    used_model = CHAT_MODEL

    judge = _fit_judge(messages, models)

    conn = db.get_readonly_connection()
    try:
        for round_number in range(MAX_TOOL_ROUNDS + 1):
            allow_tools = round_number < MAX_TOOL_ROUNDS
            quota_guard.check_and_reserve_chat()
            response, used_model = llm_etl_generator.call_gemini(contents, models, _config(allow_tools))
            calls = response.function_calls or []
            if not calls or not allow_tools:
                reply = _response_text(response) or (
                    "Sorry - I couldn't put an answer together for that. Could you rephrase it?"
                )
                return {"reply": reply, "steps": steps, "model": used_model}

            # Send the model's own turn back unchanged (it may carry thought signatures
            # the API needs to see again), then one function response per call.
            contents.append(response.candidates[0].content)
            response_parts = []
            for call in calls:
                args = _json_safe(dict(call.args or {}))
                result, error, elapsed_ms = tools.execute(conn, call.name, args, judge)
                logger.info("Chat tool %s(%s) -> %s in %.0fms", call.name, args, "error" if error else "ok", elapsed_ms)
                steps.append({
                    "tool": call.name,
                    "label": result.label if result else f"{call.name} failed",
                    "args": args,
                    "sql": result.sql if result else (args.get("query") if call.name == "run_sql" else None),
                    "columns": result.columns if result else [],
                    "rows": _json_safe(result.rows) if result else [],
                    "row_count": result.row_count if result else 0,
                    "error": error,
                    "elapsed_ms": round(elapsed_ms - sum(f.elapsed_ms for f in (result.followups if result else [])), 1),
                })
                for extra in result.followups if result else []:
                    steps.append({
                        "tool": extra.name, "label": extra.label, "args": {}, "sql": None,
                        "columns": extra.columns, "rows": _json_safe(extra.rows), "row_count": extra.row_count,
                        "error": None, "elapsed_ms": round(extra.elapsed_ms, 1),
                    })
                payload = {"error": error} if error else {"result": _json_safe(result.data)}
                response_parts.append(genai_types.Part.from_function_response(name=call.name, response=payload, id=call.id))
            contents.append(genai_types.Content(role="user", parts=response_parts))
    finally:
        conn.close()

    raise RuntimeError("unreachable: the last round always returns")  # pragma: no cover


def status() -> dict[str, Any]:
    conn = db.get_readonly_connection()
    try:
        games = conn.execute("SELECT COUNT(DISTINCT game_sk) FROM fact_game").fetchone()[0]
    finally:
        conn.close()
    return {"ready": games > 0, "games": games, "model": CHAT_MODEL}
