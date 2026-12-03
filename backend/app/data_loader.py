"""Loading an uploaded source file into a pandas DataFrame, kept separate from the
API module so it can be tested without the web/LLM dependencies."""
import csv
import logging
from pathlib import Path

import pandas as pd

logger = logging.getLogger("steam_etl.data_loader")


def _load_json_dataframe(path: Path) -> pd.DataFrame:
    with open(path, "r", encoding="utf-8") as f:
        peek = f.read(256).lstrip()

    if peek[:1] == "{":
        # Top-level JSON object keyed by id, e.g. {"<app_id>": {...fields...}, ...}.
        # pandas' default read_json orientation treats each top-level key as a COLUMN
        # (games as columns, fields as rows) instead of a row - for a file with tens
        # of thousands of games that turns a "10 row sample" into a 60M-character
        # prompt (10 attribute-rows x every game as its own column). orient="index"
        # makes each top-level key a row instead, which is what we actually want.
        df = pd.read_json(path, orient="index")
        df.index.name = "app_id"
        return df.reset_index()

    return pd.read_json(path)


# Header cells known to be two column names fused together by a missing comma in
# some exports, mapped to the names they should have been. games.csv's header reads
# "...,Price,DiscountDLC count,..." while every data row carries separate Discount
# and DLC count values.
_KNOWN_MERGED_CSV_HEADERS = {"DiscountDLC count": ["Discount", "DLC count"]}


def _load_csv_dataframe(path: Path) -> pd.DataFrame:
    """read_csv, but refusing to silently misalign columns. When the data rows have
    one more field than the header, pandas quietly turns the FIRST column into the
    index and shifts every header name one column to the left of its data. For
    games.csv that meant the real AppID vanished into the index (which the LLM sample
    drops), "AppID" held the game name, "Price" held the discount, and so on, so CSV
    imports keyed dim_game by name and never matched the same games imported from
    JSON. Here the header is repaired when the cause is known, a trailing delimiter
    is handled, and anything else fails with a clear message instead of loading
    shifted data."""
    csv.field_size_limit(2**31 - 1)  # long description cells exceed the 128KiB default
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f)
        header = next(reader, [])
        first_row = next(reader, None)

    if first_row is None or len(first_row) <= len(header):
        return pd.read_csv(path)

    if len(first_row) == len(header) + 1:
        for i, name in enumerate(header):
            if name in _KNOWN_MERGED_CSV_HEADERS:
                names = header[:i] + _KNOWN_MERGED_CSV_HEADERS[name] + header[i + 1:]
                logger.info("Repaired merged CSV header column %r -> %s", name, _KNOWN_MERGED_CSV_HEADERS[name])
                return pd.read_csv(path, header=0, names=names)
        if first_row[-1] == "":
            # Trailing delimiter on every row: the extra field is empty, not data.
            return pd.read_csv(path, index_col=False)

    raise ValueError(
        f"The CSV header has {len(header)} column names but the first data row has "
        f"{len(first_row)} values, so the columns can't be matched to their names "
        "reliably (a missing comma in the header is the usual cause). Fix the header "
        "row and upload again."
    )


def _normalize_app_id_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Turns a numeric app id column (AppID, app_id, ...) into plain integer text
    ('2539430'). Without this the CSV path and the JSON path disagreed on the type
    (and a column with any gap became float, '2539430.0'), and since dim_game.app_id
    is the dedup key, the same game imported twice could land as two different rows."""
    for col in df.columns:
        if str(col).lower().replace("_", "").replace(" ", "") != "appid":
            continue
        if pd.api.types.is_numeric_dtype(df[col]):
            df[col] = df[col].map(lambda v: None if pd.isna(v) else str(int(v)))
    return df


def load_dataframe(path: Path, fmt: str) -> pd.DataFrame:
    if fmt == "csv":
        return _normalize_app_id_columns(_load_csv_dataframe(path))
    if fmt == "json":
        return _normalize_app_id_columns(_load_json_dataframe(path))
    if fmt == "xlsx":
        return _normalize_app_id_columns(pd.read_excel(path))
    # Reached only from _run_etl_job (a background thread, not a request handler) -
    # HTTPException has no HTTP response to attach to there, so a plain exception
    # with a clear message is what actually surfaces to the job's error field.
    raise ValueError(
        f"'{fmt}' isn't a supported tabular format - the ETL pipeline loads data into "
        "a pandas DataFrame (rows/columns), which csv, json, and xlsx have and this "
        "doesn't. Upload one of those instead."
    )


