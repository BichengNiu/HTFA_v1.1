"""Regression tests for per-source publication months, independent of chart rendering."""
import ast
from pathlib import Path
import pandas as pd
from htfa.monitoring.uae.processing.foreign_labor import display_foreign_labor_values
from htfa.monitoring.uae.contracts.foreign_labor import (
    NEPAL_APPROVALS, BANGLADESH_CLEARANCES, NEPAL_LABEL, BANGLADESH_LABEL,
)


def test_foreign_labor_display_keeps_latest_independent_observation():
    values = pd.DataFrame({NEPAL_APPROVALS: [20, None], BANGLADESH_CLEARANCES: [30, 40]},
                          index=pd.to_datetime(["2026-10-31", "2026-11-30"]))
    frame = display_foreign_labor_values(values)
    assert frame.index[-1] == pd.Timestamp("2026-11-30")
    assert pd.isna(frame.iloc[-1][NEPAL_LABEL])
    assert frame.iloc[-1][BANGLADESH_LABEL] == 40


def test_requested_finance_titles():
    path = Path(__file__).resolve().parents[1] / "htfa/monitoring/uae/ui/government_finance/renderer.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    expected = {"_render_rates_chart": "利率水平", "_render_foreign_inflow_chart": "外资流入",
                "_render_charts": "国有企业信贷", "_render_private_credit_chart": "企业和居民信贷"}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in expected:
            titles = [n.value.value for n in node.body if isinstance(n, ast.Assign)
                      and isinstance(n.value, ast.Constant)
                      and any(isinstance(t, ast.Name) and t.id == "title" for t in n.targets)]
            assert titles == [expected[node.name]]
