import json

import pandas as pd
import pytest

from app.data_loader import load_dataframe

# Same header defect as the real games.csv: "Discount" and "DLC count" fused into one
# name, so every data row has one more value than the header has names.
MERGED_HEADER_CSV = (
    "AppID,Name,Price,DiscountDLC count,Windows\n"
    '2539430,"Black Dragon Mage Playtest",0.0,0,0,True\n'
    '496350,"Supipara",5.24,65,0,True\n'
)


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_csv_with_merged_header_keeps_columns_aligned(tmp_path):
    df = load_dataframe(_write(tmp_path, "games.csv", MERGED_HEADER_CSV), "csv")

    # Without the repair, pandas moved AppID into the index and "AppID" held the
    # name, "Price" held the discount, and so on.
    assert isinstance(df.index, pd.RangeIndex)
    assert list(df.columns) == ["AppID", "Name", "Price", "Discount", "DLC count", "Windows"]
    row = df.iloc[1]
    assert (row["AppID"], row["Name"], row["Price"], row["Discount"]) == ("496350", "Supipara", 5.24, 65)


def test_csv_with_trailing_delimiter_keeps_columns_aligned(tmp_path):
    df = load_dataframe(_write(tmp_path, "t.csv", "AppID,Name\n10,Foo,\n20,Bar,\n"), "csv")
    assert isinstance(df.index, pd.RangeIndex)
    assert df["Name"].tolist() == ["Foo", "Bar"]


def test_csv_with_unexplained_extra_column_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="column names"):
        load_dataframe(_write(tmp_path, "bad.csv", "AppID,Name\n10,Foo,oops\n"), "csv")


def test_well_formed_csv_is_loaded_unchanged(tmp_path):
    df = load_dataframe(_write(tmp_path, "ok.csv", "AppID,Name\n10,Foo\n"), "csv")
    assert df.to_dict("records") == [{"AppID": "10", "Name": "Foo"}]


def test_csv_and_json_produce_the_same_app_id(tmp_path):
    # The dedup key must come out identical whichever format the same dataset is
    # uploaded in - otherwise each format import adds its own copy of every game.
    csv_df = load_dataframe(_write(tmp_path, "games.csv", MERGED_HEADER_CSV), "csv")
    json_df = load_dataframe(
        _write(tmp_path, "games.json", json.dumps({"2539430": {"name": "A"}, "496350": {"name": "B"}})),
        "json",
    )
    assert csv_df["AppID"].tolist() == json_df["app_id"].tolist() == ["2539430", "496350"]


def test_app_id_with_gaps_does_not_become_float_text(tmp_path):
    df = load_dataframe(_write(tmp_path, "gap.csv", "app_id,Name\n10,Foo\n,Bar\n"), "csv")
    assert df["app_id"].iloc[0] == "10"
    assert pd.isna(df["app_id"].iloc[1])
