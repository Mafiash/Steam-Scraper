import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

USAGE_FILE = Path(__file__).resolve().parent.parent / "data" / "gemini_usage.json"

# On the free tier, Google caps gemini-3.6-flash at 20 requests/day - that's what this
# was originally calibrated against. Once billing is enabled that cap goes away (paid
# tiers are limited by per-minute request/token throughput instead, e.g. ~150-300 RPM
# at Tier 1 - see https://aistudio.google.com/rate-limit for your account's actual
# numbers), so 18/day would now just be an artificial bottleneck. This default is a
# generous safety net against a runaway bug/loop, not a real reflection of your tier -
# lower it back down if you're still on the free tier, or raise it further as needed.
DAILY_BUDGET = int(os.getenv("GEMINI_DAILY_CALL_BUDGET", "200"))

# The chatbot gets its own, separate budget: one chat message can take several Gemini
# calls (one per tool round), so sharing the ETL budget - 18/day on the free tier -
# would let a few minutes of chatting block every upload for the rest of the day. It
# also runs on a -lite model, which Google gives a much larger free-tier quota.
CHAT_DAILY_BUDGET = int(os.getenv("GEMINI_CHAT_DAILY_CALL_BUDGET", "300"))

_lock = threading.Lock()


class BudgetExceededError(RuntimeError):
    """Raised when the local daily Gemini call budget is already used up. Distinct
    from QuotaExceededError (Google's own 429): this stops the call before it's even
    made, so a run that's doomed to fail doesn't also waste one of the real requests."""


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _fresh() -> dict:
    return {"date": _today(), "count": 0, "chat_count": 0}


def _load() -> dict:
    if not USAGE_FILE.exists():
        return _fresh()
    try:
        data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return _fresh()
    if data.get("date") != _today():
        return _fresh()
    data.setdefault("chat_count", 0)  # usage files written before the chat budget existed
    return data


def _save(data: dict) -> None:
    USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
    USAGE_FILE.write_text(json.dumps(data), encoding="utf-8")


def get_usage() -> dict:
    with _lock:
        data = _load()
        return {
            "date": data["date"],
            "count": data["count"],
            "budget": DAILY_BUDGET,
            "remaining": max(0, DAILY_BUDGET - data["count"]),
            "chat_count": data["chat_count"],
            "chat_budget": CHAT_DAILY_BUDGET,
            "chat_remaining": max(0, CHAT_DAILY_BUDGET - data["chat_count"]),
        }


def check_and_reserve() -> None:
    """Call immediately before making a Gemini API call. Raises BudgetExceededError
    if today's self-imposed budget is used up; otherwise reserves one call."""
    with _lock:
        data = _load()
        if data["count"] >= DAILY_BUDGET:
            raise BudgetExceededError(
                f"Local daily Gemini call budget ({DAILY_BUDGET} calls) is used up for "
                f"today ({data['date']} UTC). This is a self-imposed limit to avoid "
                "burning through Google's free-tier quota via repeated retries - raise "
                "GEMINI_DAILY_CALL_BUDGET or wait for tomorrow's reset."
            )
        data["count"] += 1
        _save(data)


def check_and_reserve_chat() -> None:
    """check_and_reserve() for the chatbot's separate budget (CHAT_DAILY_BUDGET)."""
    with _lock:
        data = _load()
        if data["chat_count"] >= CHAT_DAILY_BUDGET:
            raise BudgetExceededError(
                f"Local daily chatbot budget ({CHAT_DAILY_BUDGET} Gemini calls) is used up "
                f"for today ({data['date']} UTC) - raise GEMINI_CHAT_DAILY_CALL_BUDGET or "
                "wait for tomorrow's reset."
            )
        data["chat_count"] += 1
        _save(data)
