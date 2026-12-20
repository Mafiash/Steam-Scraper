# Steam Scraper — Usage Guide

A mini data warehouse for Steam game price/trend analysis, built around one idea: instead
of hand-writing ETL code for each source file format, an LLM (Google Gemini) generates the
mapping code on the fly, from the source format and the target star-schema DDL. The app
lets you upload the same Steam dataset as CSV, JSON, or XLSX, watch the LLM generate and
run the ETL for each, and compare how it does across formats — then explore the resulting
warehouse and get simple decision-support signals out of it.

This guide is about *using* the running app. For architecture/internals, see the (Polish)
[README.md](README.md) — most of it (code, comments, API paths) is in English regardless.

## Requirements

Either of these works - pick whichever you have:

- **Without Docker:** [Python 3.10+](https://www.python.org/downloads/) (tick *"Add
  python.exe to PATH"* in the installer) and [Node.js LTS](https://nodejs.org/). Node is
  only used to build the web interface on the first run and after frontend changes.
- **With Docker:** [Docker Desktop](https://www.docker.com/products/docker-desktop/) and
  nothing else.

You also need a Gemini API key, free at [aistudio.google.com](https://aistudio.google.com/apikey).

## Starting the app

1. Put your key in a `.env` file: copy `.env.example` to `.env` (next to
   `docker-compose.yml` - this location works for both ways of running) and paste your key
   into `GEMINI_API_KEY`. Without Docker, `backend\.env` works too.
2. Run it:
   - **Windows:** double-click [start.bat](start.bat). It uses Docker if it is installed,
     and otherwise runs [start-local.bat](start-local.bat), which needs no Docker. You can
     also double-click `start-local.bat` directly.
   - **Mac/Linux (Docker):** `./start.sh`, or `docker compose up --build`.
3. The first run takes a few minutes (installing packages, building the interface); later
   starts take seconds. The browser opens **http://localhost:8000** by itself.
4. **Without Docker**, the app runs in the console window: closing it (or pressing Ctrl+C)
   stops the app. Everything it installs stays inside the project folder (`.venv`,
   `frontend
ode_modules`).

Don't have a key yet, or want to change it later without editing `.env` and restarting?
Click the **Settings** button in the top navbar once the app is open — see [Settings](#settings-api-key)
below.

## The pages

### 1. Upload

Drag a file onto the dropzone, or click it to browse. Any file is accepted; only CSV,
JSON, and XLSX are actually processable — anything else (a PDF, a screenshot, ...) is
detected honestly and the app tells you it can't be mapped, rather than pretending it can.

Once a file is accepted, click **Generate & run ETL**. This kicks off:

1. The file's format and a small representative sample of its rows are sent to Gemini
   along with the warehouse's schema (DDL).
2. Gemini writes a Python function that maps the source columns onto the warehouse's
   dimension/fact tables.
3. That code runs in an isolated subprocess against your *actual* uploaded file (not just
   the sample) — sandboxed (no filesystem/network access, only a fixed allowlist of
   data-munging libraries) and time-bounded (killed outright if it hangs).
4. If it errors, the error is fed back to Gemini for a corrected attempt (up to 3 tries
   total) before giving up.

You'll be redirected to a **Pipeline run** page to watch this happen live.

Below the upload box, a **"How the LLM has done, by format"** table shows aggregate stats
from every past run (success rate, average attempts, most common failure types) — the
actual research question this project is about.

### 2. Pipeline run

Shows the live status of one ETL run: which attempt it's on, a step-by-step status line,
and (once finished) the rows written per table, the generated Python code itself, a
**field mapping table** (Gemini's own explanation of which source column maps to which
warehouse column and why), and the full attempt log if there were retries.

### 3. Dashboard

The warehouse's contents, once something has been loaded:

- **KPI tiles** — games in warehouse, average price, % free-to-play, positive review
  rate, average playtime, most common genre.
- **Decision support** — two rule-based lists: games priced above average with no active
  discount and strong reviews (*discount candidates* — a sale is likely to convert), and
  the same price/discount situation but with weak reviews (*reprice candidates* — the
  price itself looks like the problem). Click a row to see that game's price history.
- **Price & discount by release-year cohort** — a bar chart, since a single-snapshot
  import can't show a real time series (see the note on that page).
- **The full table** — every game, filterable (name, prefix match) and sortable by any
  column. Click a row for its price history chart. A **Clear database** button wipes
  the loaded data (not the seeded reference tables) if you want to start over.

### 4. Warehouse

Two things:

- **Table relationships** — a diagram of the star schema (`fact_game` in the middle,
  its dimensions and the genre bridge table around it), with live row counts per table.
- **SQL console** — a **read-only** query box (`SELECT` / `WITH` / `EXPLAIN` only; capped
  at 500 rows and 20 seconds) for exploring the data directly. A few example queries are
  one click away, your last 10 queries are remembered (locally, in your browser), and
  results can be exported to CSV.

### 5. Assistant

A chatbot (**Steam Assistant**) that works on the loaded data, so you don't have to write
SQL yourself. Ask in plain English or Polish, for example:

- *"Recommend me a game"* - it asks a few short questions first (games you like, genres,
  budget, platform), then recommends.
- *"I loved Hades and Dead Cells, budget $15, Windows"* - recommends right away, ranked by
  similarity to those games and by review score (adjusted for how many reviews a game has,
  so 95% of 10,000 reviews beats 100% of 3).
- *"Which genres have the best reviews?"*, *"How has the average price changed by year?"*,
  *"Tell me about Terraria"*, or any custom question, answered with SQL.

When you describe your taste, the answer has two lists:

- **Based on your data** - the app's own formula ranks the database and keeps the best 30;
  Gemini then judges which of them really feel like what you asked for (setting, style,
  gameplay), because the data only knows broad genres: The Witcher 3 and Persona 5 are
  both just "RPG". The verdict and reason for each game are shown under the actions.
- **Suggested by Gemini, checked in the database** - games Gemini proposes from its own
  knowledge, which covers things the data has no field for ("fantasy", "good story",
  "relaxing"). Each one must exist in the database, fit your budget, platform and other
  limits, and have at least 70% positive reviews (unless you ask for a different minimum).
  The check, including rejected games and the reason, is shown under the actions.

**Save as PNG** saves the whole conversation as an image, in the current light or dark
mode. Open the actions you want included before saving.

It remembers what you said earlier in the conversation ("same budget, but racing games").
Under each answer, **N actions on the database** expands to show every tool it ran, with
the SQL and result tables, so you can check where each number came from. It can only
**read** the data: its database connection is read-only, so it can't change or delete
anything. It needs data loaded first (Upload page).

It uses its own Gemini model (`GEMINI_CHAT_MODEL`, default `gemini-3.5-flash-lite`, with
`GEMINI_CHAT_FALLBACK_MODEL` if that one is overloaded) and its own daily call budget
(`GEMINI_CHAT_DAILY_CALL_BUDGET`, default 300). One message can take a few calls when
it runs several tools, and chatting never uses up the ETL budget.

### Settings (API key)

Click **Settings** in the navbar. You can paste an API key here instead of (or in addition to)
the one in `.env` — a key set this way takes priority immediately, no restart needed.
Useful for trying a different key without touching the `.env` file, or for a shared/demo
deployment where editing `.env` isn't convenient. Clearing it reverts to `.env`. The key
is never shown back to you in full once saved — only a masked preview (e.g. `••••1234`)
and whether it's currently coming from your override or from `.env`.

## Getting a dataset to try

The project is built around the Kaggle
["Steam Games Dataset"](https://www.kaggle.com/datasets/fronkongames/steam-games-dataset):
download it, and upload the CSV and JSON versions separately through the Upload page to
compare how the LLM handles each. Any XLSX with similar tabular game data works too, to
cover all three formats.

**Large files:** the full dataset is large (hundreds of MB, 100k+ games) and the
LLM-generated code usually processes rows in a plain Python loop — at that scale a single
attempt can hit the execution time limit before finishing. For trying the pipeline out,
cut a smaller sample first (e.g. the first few hundred rows) and upload that instead.

## Troubleshooting

- **"Warehouse contents" / Dashboard looks empty right after a successful run.** Check the
  result on the Pipeline run page: if it shows `removed_incomplete`, the ETL wrote rows
  but a data-quality cleanup step then removed games missing a required field (this is
  usually a data issue, not a bug — one column your source doesn't actually have). If it
  shows `incomplete_cleanup_skipped: true`, the app detected that cleanup would have
  removed *everything* and skipped it instead, on purpose — refresh the Dashboard, your
  data should be there.
- **A run fails immediately with a quota/budget message.** Either Google's own free-tier
  rate limit was hit (wait for it to reset, shown in the error), or the app's own
  self-imposed daily call budget (`GEMINI_DAILY_CALL_BUDGET` in `.env`, default 200) is
  used up for the day — this is a safety net against a runaway loop burning your real
  quota, not Google's own limit. Check current usage via the badge in the navbar.
- **"No API key configured."** Set one in `.env` (`GEMINI_API_KEY`) or via Settings.
- **The app won't start / port 8000 already in use.** Something else is using that port,
  or a previous container is still running — check with `docker compose logs` and
  `docker compose down` if needed, then start again.

## Running the tests

Double-click [run-tests.bat](run-tests.bat) (after `start-local.bat` has run once), or run
`cd backend && pytest` in the project's Python environment. The suite needs no API key or
network - Gemini is mocked. For development with live reload (backend and frontend as two
separate processes), see the "Uruchomienie — bez Dockera" section of the (Polish)
[README.md](README.md).

## Trying it out - a quick walkthrough

1. **Upload** - drop `games.csv` (or `games.json`) and click **Generate & run ETL**. Wait
   for the pipeline page to show *success* (a minute or two for the full dataset).
2. **Upload the same file again** - the game counts on the Dashboard / Warehouse page must
   stay the same (re-imports on the same day update rows, they don't duplicate them).
3. **Dashboard** - browse the games, charts and decision-support lists.
4. **Warehouse** - check the row counts, try the example SQL queries.
5. **Assistant** - click a suggestion, or ask e.g. *"I loved Hades, what should I play
   under $15?"* and then *"tell me more about the first one"*.
6. **Clear database** (Dashboard) - everything empties; while an import is still running
   this is refused on purpose.
