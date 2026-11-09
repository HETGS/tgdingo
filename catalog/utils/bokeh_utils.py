# Copyright (C) 2026  MIT - see LICENSE.md
from bokeh.models import (
    BasicTicker,
    BasicTickFormatter,
    Checkbox,
    CustomJS,
    Div,
    LinearScale,
    LogScale,
    LogTicker,
    LogTickFormatter,
    NumericInput,
    Range1d,
    RangeTool,
)

__all__ = [
    "collect_plot_renderers",
    "collect_sherpa_bokeh_whisker_renderers",
    "add_range_sum_tool",
    "add_axis_controls",
    "link_whisker_muting",
    "reset_sherpa_bokeh_whisker_colors",
]


def reset_sherpa_bokeh_whisker_colors(figure):
    """Reset Bokeh whiskers to the color of the matching plotted line.

    TEMPORARY WORKAROUND: Sherpa currently creates Bokeh ``Whisker`` objects
    with their default styling instead of inheriting the plotted line color.
    In the live Bokeh figure, the whiskers live in the figure layout while the
    line renderers are in the main renderer list. Match each whisker to the line
    with the same series order so overplotted datasets keep their own colors.
    Remove this once the upstream Sherpa bug is fixed.
    """

    def _apply_whisker_color(whisker, color):
        whisker.line_color = color
        if hasattr(whisker, "line_alpha"):
            whisker.line_alpha = getattr(whisker, "line_alpha", 1)

        alpha = getattr(whisker, "line_alpha", 1)
        for head in (
            getattr(whisker, "upper_head", None),
            getattr(whisker, "lower_head", None),
        ):
            if head is None:
                continue
            if hasattr(head, "line_color"):
                head.line_color = color
            if hasattr(head, "fill_color"):
                head.fill_color = color
            if hasattr(head, "line_alpha"):
                head.line_alpha = alpha
            if hasattr(head, "fill_alpha"):
                head.fill_alpha = alpha

    line_colors = []
    for renderer in getattr(figure, "renderers", ()):
        glyph = getattr(renderer, "glyph", None)
        if glyph is None:
            continue
        color = getattr(glyph, "line_color", None) or getattr(glyph, "fill_color", None)
        if color:
            line_colors.append(color)

    whiskers = []
    for container in (
        getattr(figure, "center", ()),
        getattr(figure, "above", ()),
        getattr(figure, "below", ()),
        getattr(figure, "left", ()),
        getattr(figure, "right", ()),
    ):
        for item in container:
            if type(item).__name__ == "Whisker":
                whiskers.append(item)
                continue
            glyph = getattr(item, "glyph", None)
            if glyph is not None and type(glyph).__name__ == "Whisker":
                whiskers.append(glyph)

    if not whiskers or not line_colors:
        return

    for index, whisker in enumerate(whiskers):
        color = line_colors[index] if index < len(line_colors) else line_colors[-1]
        _apply_whisker_color(whisker, color)


def collect_sherpa_bokeh_whisker_renderers(figure):
    """Collect the Bokeh whisker renderers from a Sherpa-generated figure.

    The whiskers can live in the figure layout containers rather than the main
    renderer list, especially when multiple datasets are overplotted and when
    Bokeh nests the glyphs in layout children. This helper is intentionally kept
    separate so the interactive checkbox can target all whiskers in one go.
    """
    whiskers = []

    def _walk(node):
        if node is None:
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)
            return

        if type(node).__name__ == "Whisker":
            whiskers.append(node)
            return

        glyph = getattr(node, "glyph", None)
        if glyph is not None and type(glyph).__name__ == "Whisker":
            whiskers.append(node)

        for attr in ("center", "above", "below", "left", "right", "children"):
            child = getattr(node, attr, None)
            if child is not None:
                _walk(child)

    _walk(figure)
    return whiskers


def collect_plot_renderers(figure):
    """Collect the renderers used for plotted data, including nested figure layout children.

    The Sherpa-generated Bokeh figure can include renderers directly on the figure
    object or nested under layout containers, so we gather both forms before wiring
    custom JavaScript callbacks.
    """
    plot_renderers = []
    seen = set()

    def _walk(node):
        if node is None:
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)
            return

        if (
            hasattr(node, "data_source")
            and getattr(node, "data_source", None) is not None
        ):
            renderer_id = id(node)
            if renderer_id not in seen:
                seen.add(renderer_id)
                plot_renderers.append(node)

        for attr in (
            "renderers",
            "center",
            "above",
            "below",
            "left",
            "right",
            "children",
        ):
            child = getattr(node, attr, None)
            if child is not None:
                _walk(child)

    _walk(figure)
    return plot_renderers


def link_whisker_muting(line_renderers, whiskers, checkbox):
    """Make error bars follow their line when it is muted via the legend.


    Whiskers are only visible while their line is visible AND the "show error
    bars" ``checkbox`` is active.
    """
    callback = CustomJS(
        args={"whiskers": whiskers, "checkbox": checkbox},
        code="""
            const visible = cb_obj.visible && checkbox.active;
            for (const whisker of whiskers) {
                for (const obj of [whisker, whisker.upper_head, whisker.lower_head]) {
                    if (!obj) continue;
                    obj.visible = visible;
                }
                // Head (tee) property changes alone do not trigger a redraw.
                whisker.change.emit();
            }
        """,
    )
    for line_renderer in line_renderers:
        line_renderer.js_on_change("visible", callback)


def add_range_sum_tool(figure, datasets, analysis_type, box_title, box_width=960):
    """Add a ``RangeTool`` that sums the y values of each dataset in the selected x-range.

    Parameters
    ----------
    figure : bokeh figure
        Figure that receives the tool.
    datasets : list of (str, ColumnDataSource)
        Label and data source of each plotted step line. Sherpa plots a binned
        spectrum as a step line, so ``x`` holds ``[lo0, hi0, lo1, hi1, ...]`` and
        ``y`` holds the (repeated) value of each bin.
    analysis_type : str
        Sherpa analysis type. Except for ``"counts"``, y is a density per x unit
        and is multiplied by the bin width before summing.
    box_title : str
        Title of the box that shows the results.

    Returns
    -------
    Div
        The box in which the sums are printed; the caller has to place it in the layout.
    """
    xs = [v for _, src in datasets for v in src.data["x"]]
    if not xs:
        return None
    xmin, xmax = min(xs), max(xs)
    width = xmax - xmin
    x_range = Range1d(start=xmin + 0.4 * width, end=xmin + 0.6 * width)

    box = Div(
        text="",
        width=box_width,
        styles={
            "border": "1px solid #888",
            "padding": "4px 8px",
            "font-size": "12px",
        },
    )
    callback = CustomJS(
        args={
            "x_range": x_range,
            "box": box,
            "datasets": [{"label": label, "source": src} for label, src in datasets],
            "title": box_title,
            "multiply_width": analysis_type != "counts",
        },
        code="""
            const lo = Math.min(x_range.start, x_range.end);
            const hi = Math.max(x_range.start, x_range.end);
            const esc = (t) => String(t).replace(/&/g, '&amp;').replace(/</g, '&lt;');
            let html = `<b>${esc(title)}</b><br>` +
                `x: ${lo.toPrecision(5)} &ndash; ${hi.toPrecision(5)}<br>`;
            for (const ds of datasets) {
                const x = ds.source.data['x'];
                const y = ds.source.data['y'];
                let total = 0;
                // x holds the bin edges as (lo, hi) pairs, y repeats the bin value.
                for (let i = 0; i + 1 < x.length; i += 2) {
                    const mid = 0.5 * (x[i] + x[i + 1]);
                    if (mid < lo || mid > hi) continue;
                    const w = multiply_width ? Math.abs(x[i + 1] - x[i]) : 1;
                    total += y[i] * w;
                }
                html += `${esc(ds.label)}: ${total.toPrecision(5)}<br>`;
            }
            box.text = html;
        """,
    )
    x_range.js_on_change("start", callback)
    x_range.js_on_change("end", callback)
    tool = RangeTool(x_range=x_range)
    # The tool starts deactivated: no overlay and no results until it is selected.
    tool.overlay.visible = False
    box.visible = False
    figure.add_tools(tool)

    # `active` is only a BokehJS property of the tool, so it is observed in JS.
    on_toggle = CustomJS(
        args={
            "tool": tool,
            "figure": figure,
            "x_range": x_range,
            "box": box,
            "sum_callback": callback,
        },
        code="""
            // Runs on the first range change of the figure, i.e. after the first layout.
            if (tool.__tg_initialized) return;
            tool.__tg_initialized = true;
            // The toolbar activates the RangeTool by default; start deactivated.
            tool.active = false;
            tool.overlay.visible = false;
            box.visible = false;
            const update = () => {
                if (tool.active) {
                    const a = figure.x_range.start;
                    const b = figure.x_range.end;
                    const lo = Math.min(a, b);
                    const span = Math.max(a, b) - lo;
                    tool.overlay.visible = true;
                    box.visible = true;
                    x_range.setv({start: lo + 0.2 * span, end: lo + 0.8 * span});
                    sum_callback.execute(x_range);
                } else {
                    tool.overlay.visible = false;
                    box.visible = false;
                }
            };
            tool.properties.active.change.connect(update);
        """,
    )
    figure.x_range.js_on_change("start", on_toggle)
    figure.x_range.js_on_change("end", on_toggle)
    return box


def add_axis_controls(figure):
    """Create log-axis checkboxes and min/max entry fields synced with the axes.

    Returns a list of widgets: ``[x log, y log, x min, x max, y min, y max]``.
    The fields follow the axis ranges (zoom, pan, reset) and typing a number in
    a field sets the corresponding range limit.
    """
    widgets = {}
    for dim in ("x", "y"):
        rng = getattr(figure, f"{dim}_range")
        axis = getattr(figure, f"{dim}axis")[0]
        log_box = Checkbox(label=f"{dim} axis log", active=False)
        low = NumericInput(title=f"{dim} min", mode="float", width=110)
        high = NumericInput(title=f"{dim} max", mode="float", width=110)
        widgets[dim] = (log_box, low, high)

        args = {
            "figure": figure,
            "rng": rng,
            "axis": axis,
            "low": low,
            "high": high,
            "log_box": log_box,
            "dim": dim,
            "linear_scale": LinearScale(),
            "log_scale": LogScale(),
            "linear_ticker": BasicTicker(),
            "log_ticker": LogTicker(),
            "linear_formatter": BasicTickFormatter(),
            "log_formatter": LogTickFormatter(),
        }
        # Keep the fields in sync with the axis range.
        sync = CustomJS(
            args=args,
            code="""
                // The range is first computed before the input widgets are
                // rendered; setting a value then throws, and a later range
                // update re-syncs.
                try {
                    if (rng.start != null && low.value !== rng.start) low.value = rng.start;
                    if (rng.end != null && high.value !== rng.end) high.value = rng.end;
                } catch (e) {}
            """,
        )
        rng.js_on_change("start", sync)
        rng.js_on_change("end", sync)

        apply_fields = CustomJS(
            args=args,
            code="""
                const log = log_box.active;
                if (cb_obj === low && low.value != null && (!log || low.value > 0)) {
                    rng.start = low.value;
                }
                if (cb_obj === high && high.value != null && (!log || high.value > 0)) {
                    rng.end = high.value;
                }
            """,
        )
        low.js_on_change("value", apply_fields)
        high.js_on_change("value", apply_fields)

        toggle = CustomJS(
            args=args,
            code="""
                const log = cb_obj.active;
                if (log) {
                    // A log axis needs a positive range.
                    const end = rng.end > 0 ? rng.end : 1;
                    if (!(rng.start > 0)) rng.start = end * 1e-6;
                }
                if (dim === "x") {
                    figure.x_scale = log ? log_scale : linear_scale;
                } else {
                    figure.y_scale = log ? log_scale : linear_scale;
                }
                axis.ticker = log ? log_ticker : linear_ticker;
                axis.formatter = log ? log_formatter : linear_formatter;
            """,
        )
        log_box.js_on_change("active", toggle)

    return [
        widgets["x"][0],
        widgets["y"][0],
        widgets["x"][1],
        widgets["x"][2],
        widgets["y"][1],
        widgets["y"][2],
    ]
