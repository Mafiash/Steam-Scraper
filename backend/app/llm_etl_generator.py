import json
import logging
import os
import re
import time

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from . import api_key_store, quota_guard

logger = logging.getLogger("steam_etl.llm_etl_generator")

MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
# Optional second model to switch to when MODEL_NAME stays overloaded (503) through
# every retry below. Empty = no fallback, fail with ModelUnavailableError instead.
FALLBACK_MODEL_NAME = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite").strip() or None

# Waits between retries of the same request when Gemini answers 503 "high demand".
OVERLOAD_RETRY_DELAYS_SECONDS = (5, 15, 30)

# The execution side (etl_runner._execute_once) is bounded and genuinely enforced
# (subprocess kill) - but the Gemini API call itself had no timeout at all: a hung
# request would block a job indefinitely with no recovery, unlike everything else in
# this pipeline. HttpOptions.timeout is in milliseconds; generous enough that a
# normal (if slow) generation isn't cut off, but not unbounded.
GEMINI_HTTP_TIMEOUT_SECONDS = 120

# Google's 429 responses can include a RetryInfo.retryDelay hint (a few seconds to
# ~1min for a short-window rate limit). If it's under this, wait it out and retry the
# SAME call once automatically - a rate limit isn't a code bug, so unlike the normal
# attempt loop, retrying with "corrected" code would be pointless; just retrying the
# identical request after the suggested delay is the correct move. A longer delay
# (e.g. a daily quota reset reported in hours) isn't worth blocking the request for.
MAX_AUTO_RETRY_DELAY_SECONDS = 90


class QuotaExceededError(RuntimeError):
    """Raised when the Gemini API rejects a call for exceeding a rate/quota limit.
    Distinct from other failures because retrying with corrected code can't fix it."""


class ModelUnavailableError(RuntimeError):
    """Raised when Gemini keeps answering 503 "model is currently experiencing high
    demand" through every retry (and the fallback model, if one is set). A temporary
    capacity problem on Google's side - not a code bug, so not worth a corrected
    attempt either."""


class MissingApiKeyError(RuntimeError):
    """Raised when no API key is available from either the Settings UI override or
    .env's GEMINI_API_KEY."""


class GenerationTimeoutError(RuntimeError):
    """Raised when the Gemini API call itself doesn't respond within
    GEMINI_HTTP_TIMEOUT_SECONDS. Distinct from etl_runner's EXEC_TIMEOUT_SECONDS,
    which bounds running the GENERATED code - this bounds the network call that
    asks Gemini to write it in the first place, which previously had no timeout at
    all (a hung request could block a job indefinitely with no recovery)."""


def _get_client() -> genai.Client:
    api_key = api_key_store.get_api_key()
    if not api_key:
        raise MissingApiKeyError(
            "No API key configured - set one in the app (Settings, top-right) or as "
            "GEMINI_API_KEY in .env."
        )
    return genai.Client(
        api_key=api_key,
        http_options=genai_types.HttpOptions(timeout=GEMINI_HTTP_TIMEOUT_SECONDS * 1000),
    )


SYSTEM_PROMPT = """You are a data engineer writing a Python ETL transformation.

You will be given:
1. The format of a source file (csv, json, or xlsx).
2. The DDL of a target SQLite star-schema warehouse.
3. A sample of the source data (a few rows), already loaded into a pandas DataFrame `df`.

Write ONE Python function with this exact signature:

    def run_etl(df, conn):
        ...

Rules:
- `df` is a pandas.DataFrame containing the FULL source dataset (not just the sample shown).
- `conn` is an open sqlite3.Connection to the warehouse. The schema already exists; do NOT
  create, drop, or alter tables.
- Map the source columns onto the target schema, handling missing/malformed values sensibly
  (e.g. skip rows without a usable app id, coerce types, split delimited genre lists).
- Use INSERT OR IGNORE for dim_game, dim_genre and bridge_game_genre, then look the surrogate
  key up with a SELECT. NEVER use INSERT OR REPLACE on dim_game or dim_genre: REPLACE deletes
  and re-inserts the row with a NEW game_sk/genre_sk, which breaks the fact rows pointing at
  the old key. To refresh a game's attributes, follow the INSERT OR IGNORE with an UPDATE.
- dim_game.app_id is the store's numeric app id stored as plain text, e.g. '2539430' -
  never '2539430.0', never an int, and never the game's name.
- fact_game has a UNIQUE constraint on (game_sk, date_sk, platform_sk), and all three are
  NOT NULL. Use INSERT OR REPLACE INTO fact_game (not plain INSERT) so re-running the same
  file on the same day updates that snapshot instead of accumulating duplicate rows.
- dim_platform and dim_date are READ-ONLY reference tables. The backend has already filled
  them with every possible value - dim_platform with all 8 Windows/Mac/Linux combinations,
  dim_date with every day from 2015 to 2030 - so every lookup succeeds, even on the very
  first import into an empty warehouse. NEVER insert, update or delete rows in them: the run
  is rejected and rolled back if you do.
- date_sk is the snapshot/import date (today), NOT the game's release date: date_sk =
  int(today as YYYYMMDD), the same for every fact row. The release date belongs in
  dim_game.release_date only.
- platform_sk: read dim_platform once into a dict keyed by (supports_windows, supports_mac,
  supports_linux) as 0/1 ints, e.g.
  {(w, m, l): sk for sk, w, m, l in conn.execute("SELECT platform_sk, supports_windows,
  supports_mac, supports_linux FROM dim_platform")}, and look each game up by its three
  flags converted to 0/1.
- dim_game.release_date must be an ISO 'YYYY-MM-DD' string (e.g. 'Aug 1, 2023' ->
  '2023-08-01'), whatever format the source uses - parse it, e.g. with
  pd.to_datetime(..., format='mixed', errors='coerce').dt.strftime('%Y-%m-%d'). Never
  store the source's display text as-is.
- Do NOT call conn.commit() or conn.close() — the caller manages the transaction.
- A cell's value may itself be a list/array or dict, not just a scalar (e.g. a JSON
  source's "genres" column holds actual Python lists, not strings to parse). NEVER
  write `pd.isna(x)` or `x is None or pd.isna(x)` as your first check on a value that
  might be list/array-like - calling pd.isna() on an array raises "the truth value of
  an array is ambiguous". Always check `isinstance(x, (list, tuple, np.ndarray, dict))`
  BEFORE any pd.isna() call, not after, so the array/list/dict branch is reached first.
- Return a dict mapping table name to number of rows inserted, e.g.
  {"dim_game": 100, "fact_game": 100}.
- Output ONLY the Python code for this one function (plus any needed imports at the top).
  No markdown fences, no explanation text.
"""


def _build_prompt(
    file_format: str,
    ddl: str,
    sample: str,
    previous_code: str | None = None,
    previous_error: str | None = None,
    previous_error_was_timeout: bool = False,
) -> str:
    parts = [
        SYSTEM_PROMPT,
        f"\nSource file format: {file_format}\n",
        f"\nTarget schema DDL:\n{ddl}\n",
        f"\nSample of the source data (CSV-rendered, first rows):\n{sample}\n",
    ]
    if previous_code and previous_error and previous_error_was_timeout:
        # A timeout isn't a logic bug the "fix the bug" framing below applies to -
        # observed in practice (see backend/tests, and a real 927MB run that timed
        # out 3 times in a row on 3 DIFFERENT but all row-by-row-loop attempts):
        # without this, "fix the bug" reliably produces another similarly-shaped
        # per-row Python loop that also times out, burning retries for nothing.
        parts.append(
            "\nThe previous attempt did NOT raise a logic error - it simply did not "
            "finish within the execution time limit. This means the approach itself "
            "is too slow at scale, most likely because it iterates over rows one at "
            "a time in a pure Python loop (e.g. `for _, row in df.iterrows()` or "
            "similar), including for the SQL writes. Rewrite the function to avoid "
            "a per-row Python loop wherever possible:\n"
            "- Prefer vectorized pandas/numpy operations (column-wise transforms) "
            "over iterating rows to compute values.\n"
            "- Batch every database write: build lists of tuples first, then use a "
            "SINGLE executemany() call per table, not one execute() per row.\n"
            "- If a lookup (e.g. mapping platform flags to platform_sk) is needed "
            "per row, precompute it as a dict/Series lookup instead of a query per "
            "row.\n"
            "Do not just resubmit a similarly-structured attempt - the algorithmic "
            "complexity of the previous approach is the actual problem, not a typo "
            "or an edge case.\n\nPrevious code:\n"
            f"{previous_code}\n\nError raised:\n{previous_error}\n"
        )
    elif previous_code and previous_error:
        parts.append(
            "\nA previous attempt raised an error. Fix the bug and return the corrected "
            "full function.\n\nPrevious code:\n"
            f"{previous_code}\n\nError raised:\n{previous_error}\n"
        )
    return "\n".join(parts)


def _extract_code(text: str) -> str:
    match = re.search(r"```(?:python)?\s*(.*?)```", text, re.DOTALL)
    return match.group(1).strip() if match else text.strip()


def _extract_json_block(text: str) -> str:
    # Deliberately separate from _extract_code: Gemini may fence a JSON response as
    # ```json rather than ```python, which _extract_code's python-or-bare pattern
    # would not strip (leaving a literal "json" token in front of the array).
    match = re.search(r"```(?:\w+)?\s*(.*?)```", text, re.DOTALL)
    return match.group(1).strip() if match else text.strip()


MAPPING_PROMPT_TEMPLATE = """You just wrote the following Python ETL function, mapping a
source dataset onto this SQLite star-schema warehouse:

Target schema DDL:
{ddl}

Your function:
{code}

List every source-column-to-warehouse-column mapping this function actually performs, as
a JSON array of objects with exactly these keys:
- "source": the source column/field name, as it appears in the source data
- "target": "table.column" in the warehouse this maps to
- "note": one short sentence on any transformation/decision involved, or "" if it's a
  direct copy

Output ONLY the JSON array - no markdown fences, no explanation text outside the array.
"""


def explain_mapping(code: str, ddl: str) -> list[dict]:
    """A second, cheap Gemini call asking the model to summarize, in structured form,
    the column-mapping decisions the ETL code it just wrote actually makes - purely
    for surfacing that reasoning in the UI (which column went where, and why), not
    part of the code-generation/retry loop itself. Raises on any failure (quota,
    network, malformed JSON); callers treat this as optional and catch accordingly."""
    quota_guard.check_and_reserve()

    prompt = MAPPING_PROMPT_TEMPLATE.format(ddl=ddl, code=code)
    data = json.loads(_extract_json_block(_generate_text(prompt)))
    if not isinstance(data, list):
        raise ValueError("Expected a JSON array from the mapping-summary prompt")
    return data


def _extract_retry_delay_seconds(exc: genai_errors.APIError) -> float | None:
    """Pulls the RetryInfo.retryDelay hint (e.g. "30.6s") out of a 429's error
    body, if present. Defensive: the exact shape isn't a stable contract, so any
    parsing failure just means "no hint found" rather than raising."""
    try:
        details = exc.details.get("error", {}).get("details", [])
        for item in details:
            if str(item.get("@type", "")).endswith("RetryInfo"):
                delay = item.get("retryDelay", "")
                if isinstance(delay, str) and delay.endswith("s"):
                    return float(delay[:-1])
    except Exception:
        pass
    return None


def _is_rate_limited(exc: genai_errors.APIError) -> bool:
    return exc.code == 429 or exc.status == "RESOURCE_EXHAUSTED"


def _is_overloaded(exc: genai_errors.APIError) -> bool:
    """Google's "This model is currently experiencing high demand" - a temporary,
    server-side capacity problem. Observed lasting minutes at a time across every
    Flash model at once, so it's worth waiting out (and, failing that, switching
    model) rather than failing the whole job on the first one."""
    return exc.code == 503 or exc.status == "UNAVAILABLE"


def _generate_text(prompt: str) -> str:
    """Text-in/text-out call on the ETL model (MODEL_NAME, then FALLBACK_MODEL_NAME)."""
    models = [MODEL_NAME]
    if FALLBACK_MODEL_NAME and FALLBACK_MODEL_NAME != MODEL_NAME:
        models.append(FALLBACK_MODEL_NAME)
    response, _ = call_gemini(prompt, models)
    return response.text


def call_gemini(
    contents,
    models: list[str],
    config: genai_types.GenerateContentConfig | None = None,
) -> tuple[genai_types.GenerateContentResponse, str]:
    """One Gemini generate_content call with the retry policy shared by every Gemini
    call in the app (ETL generation here, and the chatbot). Returns the response and
    the model that actually produced it.
    - 429 rate limit: wait out a short RetryInfo hint once, else QuotaExceededError
      (a plan/billing limit - retrying can't fix it).
    - 503 overloaded: retry the same model after each OVERLOAD_RETRY_DELAYS_SECONDS
      wait, then move on to the next model in `models`, else ModelUnavailableError.
    - Network timeout: GenerationTimeoutError.
    Callers reserve quota (quota_guard) once per logical call; these transparent
    retries of the identical request don't count against it again."""
    client = _get_client()

    last_overload: genai_errors.APIError | None = None
    for model in models:
        rate_limit_retried = False
        overload_retries = 0
        while True:
            logger.info("Calling Gemini model=%s...", model)
            started = time.monotonic()
            try:
                response = client.models.generate_content(model=model, contents=contents, config=config)
                logger.info("Gemini model=%s responded in %.1fs", model, time.monotonic() - started)
                return response, model
            except httpx.TimeoutException as exc:
                logger.warning("Gemini API call timed out after %ds", GEMINI_HTTP_TIMEOUT_SECONDS)
                raise GenerationTimeoutError(
                    f"Gemini did not respond within {GEMINI_HTTP_TIMEOUT_SECONDS}s - likely a "
                    "network/connectivity issue talking to Google's API, not a problem with "
                    "the prompt or the data. Try again."
                ) from exc
            except genai_errors.APIError as exc:
                if _is_rate_limited(exc):
                    retry_delay = _extract_retry_delay_seconds(exc)
                    if (
                        not rate_limit_retried
                        and retry_delay is not None
                        and retry_delay <= MAX_AUTO_RETRY_DELAY_SECONDS
                    ):
                        logger.warning(
                            "Gemini rate limit hit, waiting %.0fs and retrying once: %s",
                            retry_delay, exc.message,
                        )
                        rate_limit_retried = True
                        time.sleep(retry_delay + 1)
                        continue
                    logger.warning("Gemini quota/rate limit hit: %s", exc.message)
                    raise QuotaExceededError(
                        f"Gemini API quota exceeded for model '{model}': {exc.message} "
                        "This is a plan/billing limit, not a code bug - retrying with "
                        "corrected code won't help. Wait for the quota to reset or upgrade "
                        "your Google AI Studio plan, then try again."
                    ) from exc
                if _is_overloaded(exc):
                    last_overload = exc
                    if overload_retries < len(OVERLOAD_RETRY_DELAYS_SECONDS):
                        delay = OVERLOAD_RETRY_DELAYS_SECONDS[overload_retries]
                        overload_retries += 1
                        logger.warning(
                            "Gemini model=%s overloaded (503), retry %d/%d in %ds",
                            model, overload_retries, len(OVERLOAD_RETRY_DELAYS_SECONDS), delay,
                        )
                        time.sleep(delay)
                        continue
                    logger.warning("Gemini model=%s still overloaded after retries", model)
                    break  # next model, if any
                raise

    raise ModelUnavailableError(
        f"Gemini model(s) {', '.join(models)} are overloaded right now (503 "
        "'high demand') and stayed that way through every retry. This is a temporary "
        "problem on Google's side, not a bug in the code or the data - try again in a "
        "few minutes, or set GEMINI_MODEL / GEMINI_FALLBACK_MODEL in .env to a less "
        "busy model (e.g. a -lite one)."
    ) from last_overload


def generate_etl_code(
    file_format: str,
    ddl: str,
    sample: str,
    previous_code: str | None = None,
    previous_error: str | None = None,
    previous_error_was_timeout: bool = False,
) -> str:
    quota_guard.check_and_reserve()
    prompt = _build_prompt(
        file_format, ddl, sample, previous_code, previous_error, previous_error_was_timeout
    )
    return _extract_code(_generate_text(prompt))
