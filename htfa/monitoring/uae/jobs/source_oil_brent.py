"""Independent EIA Brent spot price refresh."""

from functools import partial

from .source_oil import merge_series, update_series

update = partial(update_series, components=("brent",))
merge = partial(merge_series, components=("brent",))
