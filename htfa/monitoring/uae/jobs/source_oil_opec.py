"""Independent OPEC crude production refresh."""

from functools import partial

from .source_oil import merge_series, update_series

update = partial(update_series, components=("opec",))
merge = partial(merge_series, components=("opec",))
