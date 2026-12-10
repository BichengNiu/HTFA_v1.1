from __future__ import annotations
from htfa.monitoring.uae.processing.oil.revenue import production_display_values
from typing import Any
import pandas as pd
import streamlit as st
from htfa.monitoring.uae.contracts.publication import PublishedUAEData

from htfa.monitoring.uae.ui.downloads import render_chart_download
from htfa.monitoring.uae.processing.periods import (
    common_latest_month,
    through_last_complete_month,
    within_month_window,
)
from htfa.monitoring.uae.contracts.oil.charts import (
    MARKET_PRODUCTION_LABEL,
    MARKET_RIG_COUNT_LABEL,
    DUBAI_PRICE_LABEL,
    REVENUE_LABEL,
    REVENUE_PRICE_LABEL,
)
from htfa.monitoring.uae.ui.oil.charts import (
    build_oil_price_figure,
    build_oil_production_figure,
    build_oil_revenue_only_figure,
    build_oil_rig_count_figure,
    build_hormuz_attacks_figure,
    build_war_pressure_raw_figure,
)
from htfa.monitoring.uae.contracts.oil.data import (
    DUBAI_PRICE_INDICATOR,
    DUBAI_WB_PRICE_INDICATOR,
    EIA_PRICE_INDICATORS,
    OilMarketData,
)
from htfa.monitoring.uae.processing.oil.data import load_oil_market_data
from htfa.monitoring.uae.contracts.oil.revenue import (
    DAYS_COLUMN,
    PRICE_BENCHMARK_COLUMN,
    PRICE_COLUMN,
    PRODUCTION_COLUMN,
    REVENUE_PRICE_BENCHMARK,
    REVENUE_COLUMN,
    YOY_COLUMN,
    YTD_COLUMN,
    YTD_YOY_COLUMN,
)
from htfa.monitoring.uae.processing.oil.revenue import estimate_monthly_oil_revenue
from htfa.monitoring.uae.contracts.oil.hormuz_attacks import (
    HORMUZ_ATTACKS_LABEL,
    HORMUZ_ATTACKS_SOURCE,
)
from htfa.monitoring.uae.contracts.oil.war_pressure import (
    BALLISTIC_LABEL,
    CRUISE_LABEL,
    RAW_LABELS,
    UAV_LABEL,
    WarPressureData,
)
from htfa.monitoring.uae.processing.oil.war_pressure import load_hormuz_attacks, load_war_pressure_data
from htfa.monitoring.uae.processing.sources import translate_source_text
from htfa.monitoring.uae.processing.metrics import format_count_value
from htfa.ui_shared.chart_legend import render_pyplot_figure
from htfa.monitoring.uae.processing.oil.renderer import _latest_change
from htfa.monitoring.uae.processing.oil.renderer import _complete_war_pressure_values
from htfa.monitoring.uae.processing.oil.renderer import _monthly_mean_series

OIL_FISCAL_EXPLANATION = "\n- **油价**：布伦特原油现货价日度数据由美国能源信息署（EIA）发布，迪拜原油价格月度数据由国际货币基金组织初级商品价格系统发布，原始数据单位均为美元/桶。\n- **原油产量**：由欧佩克月度石油市场报告（MOMR）发布，单位为桶/天，反映原油生产规模。\n- **活跃钻机数**：由贝克休斯发布；原始数据按月份、地区及陆上/海上拆分，汇总为阿联酋月度活跃钻机数（台），反映石油勘探开发活动。\n- **月度石油收入（估算）**：由布伦特原油现货价与欧佩克月度石油市场报告的阿联酋原油产量计算，价格按自然月取月均值后按`价格 × 产量 × 当月天数 ÷ 1亿` 计算（亿美元）。\n".strip()
WAR_PRESSURE_EXPLANATION = """
- **袭击手段**：弹道导弹、巡航导弹和无人机的日度数量按月汇总。
- **船舶遇袭数**：根据公开新闻和海事通报，统计在霍尔木兹海峡及进出航道遭到直接袭击、可核实身份的商用船舶。同一艘船在同一事发月份只计一次。图中数字为公开可核实的最低艘数，空白表示缺少可发布数据。
""".strip()


@st.cache_data(show_spinner=False, max_entries=4)
def _load_oil_market_cached(content: PublishedUAEData) -> OilMarketData:
    return load_oil_market_data(content)


def _metric_delta(label: str, change: float | None) -> str | None:
    return None if change is None else f"{label} {change:+.1f}%"


def _render_oil_metrics(st_obj: Any, data: OilMarketData) -> None:
    price_names = tuple((name for name, _ in EIA_PRICE_INDICATORS))
    for index, name in enumerate(price_names):
        price_series = through_last_complete_month(data.prices[name])
        value, as_of, change = _latest_change(price_series, days=30)
        metadata = data.metadata[name]
        with st_obj.container(key=f"uae-oil-price-{index}", width=300):
            st_obj.metric(
                name,
                f"{value:,.2f} 美元/桶",
                delta=_metric_delta("30日", change),
                delta_color="off",
                help=f"截至 {as_of:%Y-%m-%d}；{metadata.frequency}；来源：{translate_source_text(metadata.source)}；源表更新：{metadata.updated_at}",
                width="stretch",
            )
    value, as_of, change = _latest_change(data.production)
    metadata = data.metadata[data.production.name]
    st_obj.metric(
        "阿联酋原油产量",
        format_count_value(value, "桶/天"),
        delta=_metric_delta("环比", change),
        delta_color="off",
        help=f"截至 {as_of:%Y-%m}；月度；来源：{translate_source_text(metadata.source)}；源表更新：{metadata.updated_at}",
        width=220,
    )
    value, as_of, change = _latest_change(data.rig_count)
    metadata = data.metadata[data.rig_count.name]
    st_obj.metric(
        "阿联酋石油活跃钻机数",
        format_count_value(value, "台"),
        delta=_metric_delta("环比", change),
        delta_color="off",
        help=f"截至 {as_of:%Y-%m}；月度；来源：{translate_source_text(metadata.source)}；源表更新：{metadata.updated_at}",
        width=220,
    )


def _render_revenue_metrics(st_obj: Any, revenue: pd.DataFrame) -> None:
    latest = revenue.iloc[-1]
    latest_date = pd.Timestamp(revenue.index[-1])
    st_obj.metric(
        "最新月估算石油收入",
        f"{latest[REVENUE_COLUMN]:,.2f} 亿美元",
        help=f"截至 {latest_date:%Y-%m}；价格基准：{latest[PRICE_BENCHMARK_COLUMN]}",
        width=220,
    )
    st_obj.metric(
        f"{latest_date.year} 年石油累计收入",
        f"{latest[YTD_COLUMN]:,.2f} 亿美元",
        width=220,
    )
    value = latest[YOY_COLUMN]
    st_obj.metric(
        "石油收入月度同比", f"{value:+.1f}%" if pd.notna(value) else "—", width=220
    )
    value = latest[YTD_YOY_COLUMN]
    st_obj.metric(
        "石油收入年度累计同比", f"{value:+.1f}%" if pd.notna(value) else "—", width=220
    )


def _render_war_pressure_metrics(
    st_obj: Any, data: WarPressureData, attacks: pd.Series,
) -> None:
    with st_obj.container(horizontal=True, horizontal_alignment="left"):
        latest_values = _complete_war_pressure_values(data).dropna(subset=list(RAW_LABELS))
        if not latest_values.empty:
            latest = latest_values.iloc[-1]
            source = data.metadata.get(BALLISTIC_LABEL)
            source_text = translate_source_text(source.source) if source else "公开新闻"
            help_text = f"截至 {latest_values.index[-1]:%Y-%m}；月度_WAM；{source_text}"
            for label, column, unit in (
                ("最新月弹道导弹", BALLISTIC_LABEL, "枚"),
                ("最新月巡航导弹", CRUISE_LABEL, "枚"),
                ("最新月无人机", UAV_LABEL, "架"),
            ):
                st_obj.metric(
                    label, format_count_value(float(latest[column]), unit),
                    help=help_text, width=220,
                )
        observed = attacks.dropna()
        if not observed.empty:
            st_obj.metric(
                f"最新月{HORMUZ_ATTACKS_LABEL}", f"{observed.iloc[-1]:,} 艘",
                help=f"截至 {observed.index[-1]:%Y-%m}；{HORMUZ_ATTACKS_SOURCE}", width=220,
            )


def _render_war_pressure_section(
    st_obj: Any, data: WarPressureData, attacks: pd.Series,
) -> None:
    source_text = "?".join(dict.fromkeys(
        data.metadata[label].source for label in RAW_LABELS
        if label in data.metadata and data.metadata[label].source
    ))
    values = _complete_war_pressure_values(data)
    columns = st_obj.columns(2, gap="small")
    with columns[0]:
        if values.empty:
            st_obj.info("袭击手段暂无完整月份数据。")
        else:
            render_pyplot_figure(
                st_obj, build_war_pressure_raw_figure(values, source_text),
                bbox_inches=None, place_legend_bottom=False,
            )
    with columns[1]:
        if attacks.dropna().empty:
            st_obj.info(f"{HORMUZ_ATTACKS_LABEL}暂无数据。")
        else:
            render_pyplot_figure(
                st_obj, build_hormuz_attacks_figure(attacks),
                bbox_inches=None, place_legend_bottom=False,
            )
    download = pd.concat([values, attacks], axis=1).sort_index()
    if not download.empty:
        render_chart_download(
            st_obj, download, title="袭击手段与霍尔木兹海峡船舶遇袭数（月度）",
            key="analysis.uae.oil.war_pressure.download",
        )
    with st_obj.expander(
        "指标算法与解读", expanded=True, key="uae-indicator-explanation-war"
    ):
        st_obj.markdown(WAR_PRESSURE_EXPLANATION)
    st_obj.divider()


def _render_charts(st_obj: Any, data: OilMarketData, revenue: pd.DataFrame) -> None:
    """Render the oil charts in the requested two-by-two layout."""
    production_source = data.metadata[data.production.name].source
    rig_count_source = data.metadata[data.rig_count.name].source
    price_source = data.metadata[REVENUE_PRICE_BENCHMARK].source
    dubai_metadata = data.metadata[DUBAI_PRICE_INDICATOR[0]]
    dubai_price = _monthly_mean_series(data.prices[DUBAI_PRICE_INDICATOR[0]]).rename(
        DUBAI_PRICE_LABEL
    )
    brent_price = _monthly_mean_series(data.prices[REVENUE_PRICE_BENCHMARK]).rename(
        PRICE_COLUMN
    )
    if brent_price.empty:
        raise ValueError("Brent 原油月均价格没有完整有效观测")
    if dubai_price.empty:
        raise ValueError("Dubai 原油月均价格没有完整有效观测")
    price_source_text = "、".join(dict.fromkeys((price_source, dubai_metadata.source)))
    revenue_sources = "、".join(dict.fromkeys((price_source, production_source)))
    production_last_month = common_latest_month(
        [(data.production.name, data.production)]
    )
    production = production_display_values(
        data.production, production_last_month, MARKET_PRODUCTION_LABEL
    )
    rig_last_month = common_latest_month([(data.rig_count.name, data.rig_count)])
    rigs = within_month_window(
        data.rig_count, first_month=rig_last_month - 36, last_month=rig_last_month
    ).rename(MARKET_RIG_COUNT_LABEL)
    revenue_last_month = common_latest_month(
        [(REVENUE_COLUMN, revenue[REVENUE_COLUMN])]
    )
    revenue_window = within_month_window(
        revenue, first_month=revenue_last_month - 36, last_month=revenue_last_month
    )
    reference_name = DUBAI_WB_PRICE_INDICATOR[0]
    reference = None
    if reference_name in data.prices:
        reference = _monthly_mean_series(data.prices[reference_name]).rename(reference_name)
        # Only show WB reference points after the last valid IMF month, as a
        # distinct series; when IMF catches up, the temporary points disappear.
        reference = reference.loc[reference.index > dubai_price.index.max()]
        if not reference.empty:
            price_source_text += "、" + data.metadata[reference_name].source
    last_dates = [brent_price.index.max(), dubai_price.index.max()]
    if reference is not None and not reference.empty:
        last_dates.append(reference.index.max())
    price_last_month = max(last_dates).to_period("M")
    price_window = within_month_window(
        brent_price.to_frame(),
        first_month=price_last_month - 36,
        last_month=price_last_month,
    )
    dubai_window = within_month_window(
        dubai_price, first_month=price_last_month - 36, last_month=price_last_month
    )
    price_download = (
        price_window[[PRICE_COLUMN]]
        .rename(columns={PRICE_COLUMN: REVENUE_PRICE_LABEL})
        .join(dubai_window, how="outer")
        .sort_index()
    )
    if reference is not None and not reference.empty:
        reference = within_month_window(reference, first_month=price_last_month - 36, last_month=price_last_month)
        price_download = price_download.join(reference, how="outer").sort_index()
    revenue_download = revenue_window[
        [
            REVENUE_COLUMN,
            PRICE_COLUMN,
            PRODUCTION_COLUMN,
            DAYS_COLUMN,
            PRICE_BENCHMARK_COLUMN,
        ]
    ].rename(columns={REVENUE_COLUMN: REVENUE_LABEL, PRICE_COLUMN: REVENUE_PRICE_LABEL})
    first_row = st_obj.columns(2, gap="small")
    second_row = st_obj.columns(2, gap="small")
    with first_row[0]:
        render_pyplot_figure(
            st_obj,
            build_oil_production_figure(
                production,
                production_source,
                units={MARKET_PRODUCTION_LABEL: "万桶/天"},
            ),
            bbox_inches=None,
            place_legend_bottom=False,
        )
        render_chart_download(
            st_obj,
            production,
            title="原油产量",
            key="analysis.uae.oil.production.download",
        )
    with first_row[1]:
        render_pyplot_figure(
            st_obj,
            build_oil_rig_count_figure(
                rigs,
                rig_count_source,
                units={MARKET_RIG_COUNT_LABEL: data.metadata[data.rig_count.name].unit},
            ),
            bbox_inches=None,
            place_legend_bottom=False,
        )
        render_chart_download(
            st_obj,
            rigs,
            title="活动钻井机数",
            key="analysis.uae.oil.rig_count.download",
        )
    with second_row[0]:
        render_pyplot_figure(
            st_obj,
            build_oil_price_figure(
                price_window, price_source_text, dubai_price=dubai_window,
                reference_price=reference,
            ),
            bbox_inches=None,
            place_legend_bottom=False,
        )
        render_chart_download(
            st_obj,
            price_download,
            title="石油价格",
            key="analysis.uae.oil.price.download",
        )
    with second_row[1]:
        render_pyplot_figure(
            st_obj,
            build_oil_revenue_only_figure(
                revenue_window, revenue_sources, units={REVENUE_LABEL: "亿美元"}
            ),
            bbox_inches=None,
            place_legend_bottom=False,
        )
        render_chart_download(
            st_obj,
            revenue_download,
            title="石油收入",
            key="analysis.uae.oil.revenue.download",
        )


def render_oil_fiscal_panel(st_obj: Any, content: PublishedUAEData) -> dict[str, Any]:
    """用正式油价、产量和 WAM 数据渲染监测面板。"""
    try:
        with st_obj.spinner("正在读取日度油价与月度原油产量..."):
            data = _load_oil_market_cached(content)
        war_pressure = load_war_pressure_data(content)
        attacks = load_hormuz_attacks(content)
        st_obj.subheader("战争压力")
        _render_war_pressure_metrics(st_obj, war_pressure, attacks)
        _render_war_pressure_section(st_obj, war_pressure, attacks)
        st_obj.subheader("石油生产与收入")
        revenue = estimate_monthly_oil_revenue(data.prices, data.production)
        with st_obj.container(horizontal=True, horizontal_alignment="left"):
            _render_oil_metrics(st_obj, data)
            _render_revenue_metrics(st_obj, revenue)
        _render_charts(st_obj, data, revenue)
        with st_obj.expander(
            "指标算法与解读", expanded=True, key="uae-indicator-explanation-oil"
        ):
            st_obj.markdown(OIL_FISCAL_EXPLANATION)
    except (KeyError, TypeError, ValueError) as exc:
        st_obj.error(f"油价、产量或战争压力数据加载失败：{exc}")
        return {"status": "error", "message": str(exc)}
    return {"status": "success", "source": content.name, "war_pressure": True}
