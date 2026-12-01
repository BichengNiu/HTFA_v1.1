from __future__ import annotations
import pandas as pd
from htfa.monitoring.uae.contracts.publication import PublishedUAEData

from htfa.monitoring.uae.contracts.oil.war_pressure import OBSERVATION_DAYS_LABEL
from htfa.monitoring.uae.contracts.oil.war_pressure import WAM_INDICATORS
from htfa.monitoring.uae.contracts.oil.war_pressure import WarPressureData
from htfa.monitoring.uae.data.oil.war_pressure import read_war_pressure_data
from htfa.monitoring.uae.data.oil.hormuz_attacks import read_hormuz_attacks


def load_hormuz_attacks(source: PublishedUAEData) -> pd.Series:
    """Load the reviewed monthly vessel counts for the oil panel."""
    return read_hormuz_attacks(source)


def load_war_pressure_data(source: PublishedUAEData) -> WarPressureData:
    """读取 WAM 军事打击及观测天数序列。"""
    frame, metadata = read_war_pressure_data(source)
    values = frame[[label for label, _, _ in WAM_INDICATORS]].dropna(how="all")
    return WarPressureData(
        values=values,
        metadata=metadata,
        observation_days=frame[OBSERVATION_DAYS_LABEL].dropna(),
    )
