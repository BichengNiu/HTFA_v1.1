"""Read the monthly indicator from the published UAE report."""

import pandas as pd

from htfa.monitoring.uae.contracts.oil.hormuz_attacks import (
    HORMUZ_ATTACKS_LABEL,
    HORMUZ_ATTACKS_SHEET,
    HORMUZ_ATTACKS_UNIT,
)
from htfa.monitoring.uae.contracts.publication import PublishedUAEData
from htfa.monitoring.uae.data.database import open_published_tables
from htfa.preview.data.economic_workbook.target_reader import parse_target_sheet


def read_hormuz_attacks(source: PublishedUAEData) -> pd.Series:
    """Old report snapshots can omit the newly introduced sheet."""
    with open_published_tables(source) as tables:
        if HORMUZ_ATTACKS_SHEET not in tables.sheet_names:
            return pd.Series(name=HORMUZ_ATTACKS_LABEL, dtype="Int64")
        values, _ = parse_target_sheet(
            tables,
            sheet_name=HORMUZ_ATTACKS_SHEET,
            targets=((HORMUZ_ATTACKS_LABEL, HORMUZ_ATTACKS_LABEL),),
            allowed_frequencies={"月"},
            expected_unit=HORMUZ_ATTACKS_UNIT,
            zero_is_missing=False,
        )
    return values[HORMUZ_ATTACKS_LABEL].astype("Int64").sort_index()
