# Copyright (C) 2026  MIT - see LICENSE.md
import copy
import functools
from typing import Literal

import numpy as np
from astropy.table import Table
from bokeh.embed import components
from bokeh.layouts import column, row
from bokeh.models import Checkbox, CustomJS, Legend, LegendItem
from bokeh.resources import CDN
from sherpa import plot as sherpa_plot
from sherpa.astro.io import DataPHA, read_arf, read_pha
from sherpa.astro.plot import DataPHAPlot
from sherpa.stats import Chi2Gehrels

from ..forms import GROUPING_PARAMETER, validate_grouping
from ..models import FileRecord, Observation, Source
from .bokeh_utils import (
    add_axis_controls,
    add_range_sum_tool,
    collect_plot_renderers,
    collect_sherpa_bokeh_whisker_renderers,
    link_whisker_muting,
    reset_sherpa_bokeh_whisker_colors,
)
from .utils import file_record_path, format_observation_label, obsid_has_multiple_obi

__all__ = ["TG_PART", "render_spectral_plot_html"]


TG_PART = {1: "HEG", 2: "MEG", 3: "LEG"}

# Placeholder titles for the box with the summed values in the selected range.
RANGE_SUM_TITLES = {
    "rate": "counts / s",
    "counts": "counts",
    "photon": "photons / cm² / s (estimate only, not suitable for analysis)",
    "erg": "erg / cm² / s (estimate only, not suitable for analysis)",
}


@functools.lru_cache(maxsize=16)
def load_spectra(tgcat_id):
    """Load the PHA files and ARF files.

    It does not load the RMF files and it does not return higher-order spectra,
    only orders +/-1.
    """
    spectra = {}

    files = (
        FileRecord.objects.filter(id=tgcat_id)
        .filter(name="file")
        .filter(type="pha2")
        .exclude(value__isnull=True)
        .exclude(value="")
        .exclude(value__icontains="bg")
        .order_by("arc", "value")
        .first()
    )
    if files is None:
        raise ValueError(f"No valid PHA2 file found for observation {tgcat_id}.")
    value = str(getattr(files, "value", "") or "").strip()
    arc_name = str(getattr(files, "arc", "") or "").strip()
    path = file_record_path(tgcat_id, "pha2", value, arc_name)
    if path is None:
        raise ValueError(f"PHA2 file is missing for observation {tgcat_id}.")

    phalist = read_pha(str(path))
    # We load a pha2 files, so the output is a list.
    assert type(phalist) is list

    for pha in phalist:
        tg_m = int(pha.header["TG_M"])
        tg_part = int(pha.header["TG_PART"])
        if abs(tg_m) > 1:
            continue
        if str(pha.header.get("INSTRUME", "")).upper().startswith("HRC"):
            response_orders = range(-1, -9, -1) if tg_m < 0 else range(1, 9)
        else:
            response_orders = (tg_m,)
        part_name = TG_PART[tg_part]

        for response_index, order in enumerate(response_orders, start=1):
            # For plotting alone, the RMF is not needed.
            # On the other hand, those are big files and we save a lot
            # of time by not loading them, so we only load the ARF here.
            arf_path = file_record_path(
                tgcat_id,
                "arf",
                f"{part_name.lower()}_{order}.arf.gz",
                arc_name,
            )
            if arf_path is None:
                raise ValueError(
                    f"ARF response is missing for {part_name} order {order} "
                    f"in TGCat row {tgcat_id}."
                )
            arf = read_arf(str(arf_path))
            pha.set_response(arf, None, id=response_index)

        spectra[(tg_part, tg_m)] = pha
    return spectra


def coadd(phas: list[DataPHA]) -> DataPHA:
    """Coadd multiple DataPHA objects into a single DataPHA object.

    Parameters
    ----------
    phas : list[DataPHA]
        List of DataPHA objects to coadd.

    Returns
    -------
    DataPHA
        Coadded DataPHA object.

    Notes
    -----
    This function assumes that the input DataPHA objects have standard CIAO binning.

    We don't need a general solution, only the following scenarios
    LEG-1 / LEG + 1
    HEG-1 / HEG + 1
    MEG-1 / MEG + 1
    HEG-1 / HEG + 1 / MEG-1 / MEG + 1
    In all except the last scenario, the energy grid all the inputs matches.

    """
    if not phas:
        raise ValueError("No DataPHA objects provided for coaddition.")

    tg_parts = [pha.header.get("TG_PART") for pha in phas]
    if not set(tg_parts) in [{1}, {2}, {3}, {1, 2}]:
        raise ValueError(f"Unsupported combination of TG_PART values: {tg_parts}")

    # Ensure all DataPHA objects have the same exposure time
    exposure = phas[0].exposure
    if not all(pha.exposure == exposure for pha in phas):
        raise ValueError("All DataPHA objects must have the same exposure time.")

    # Create a new DataPHA object for the coadded result
    if set(tg_parts) == {1, 2}:
        # HEG/MEG
        # We will use the wider energy grid from the MEG (TG_PART=2).
        # and bin the HEG data to match the MEG energy grid.
        base_index = tg_parts.index(2)
    else:
        base_index = 0

    coadded_pha = copy.deepcopy(phas[base_index])
    combined_arf = copy.deepcopy(phas[base_index].get_arf(1))

    # Check some of the simplifying assumptions
    assert coadded_pha.counts is not None, "We assume all spectra contain data"
    assert combined_arf is not None, "We assume the ARF is set"
    assert combined_arf.dep is not None, "We assume the ARF has a valid data"

    # Sum counts and combine ARFs
    coadded_pha.counts[:] = 0
    combined_arf.dep[:] = 0

    for pha in phas:
        # Check some of the simplifying assumptions
        assert pha._response_ids == phas[base_index]._response_ids
        assert pha.counts is not None, "We assume all spectra contain data"

        # This could be unified, but for readability,
        # we write out "bin HEG on MEG grid" separately.
        # We also assume that HEG and MEG have standard CIAO binning,
        # i.e. same number of bins and MEG is exactly twice the HEG bins.
        if pha.header.get("TG_PART") == 1 and set(tg_parts) == {1, 2}:
            binned_counts = pha.counts.reshape(-1, 2).sum(axis=1)
            coadded_pha.counts[len(binned_counts) :] += binned_counts

            for i in pha._response_ids:
                binned_arf = pha.get_arf(i).dep.reshape(-1, 2).mean(axis=1)
                combined_arf.dep[len(binned_arf) :] += binned_arf
        else:
            coadded_pha.counts += pha.counts
            # All PHA are HRC or ACIS, so they all have either
            # just one or multiple ARFs.
            # Otherwise, assigning to an ARF that doesn't exist would be problematic.
            for i in pha._response_ids:
                combined_arf.dep += pha.get_arf(i).dep

    coadded_pha.set_response(combined_arf, None)

    return coadded_pha


from sherpa.utils.err import DataErr
from typing import Literal
from sherpa import plot as shplot
from sherpa.astro import plot as aplot

kev2erg = 1.602176634e-09


class NaiveUnfoldedPHAPlot(aplot.DataPHAPlot):
    """Plot a naively unfolded PHA dataset."""

    histo_prefs = shplot.get_data_hist_prefs()
    "The preferences for the plot."

    def prepare(self, data, stat=None, unit: Literal["photon", "erg"] = "photon"):

        # Some checks I might want ot porting this to Sherpa.
        # For the data here, I know that the ARF is always set.
        # if data.get_specresp() is None:
        #    raise DataErr("noarf", data.name)

        super().prepare(data, stat=stat)
        analysis_setting = data.units, data.rate, data.plot_fac
        try:
            data.set_analysis(quantity="energy", type="rate", factor=0)

            lo, hi = data._get_ebins(group=True)
        finally:
            data.units, data.rate, data.plot_fac = analysis_setting

        emid = 0.5 * (lo + hi)
        arf_value = np.zeros_like(emid)
        for arf, rmf in data._responses.values():
            if arf is None:
                raise DataErr("noarf", data.name)
            specresp = arf.get_dep()
            elo, ehi = arf.get_indep()
            arfmid = 0.5 * (elo + ehi)

            # What arf value is representative for a given bin?
            # One might be tempted to interpolate to the bin width or take the mean.
            # But for a flat (or slowly varying) spectrum, most photons would come in the region
            # of the highest effective area, so we use the maximum value
            # of the arf in the bin.
            # However, some photons might come from regions with lower arf, so this choice is
            # systematically underestimating the flux.
            for i in range(len(emid)):
                mask = (arfmid >= lo[i]) & (arfmid < hi[i])
                arf_value[i] += specresp[mask].max() if np.any(mask) else 0.0

        self.y = self.y / arf_value
        self.yerr = self.yerr / arf_value
        self.ylabel = self.ylabel.replace("Counts", "Photons/cm²")

        if unit.startswith("erg"):
            self.y = self.y * emid * kev2erg
            self.ylabel = self.ylabel.replace("Photons/cm²", "erg/cm²")
            self.yerr = self.yerr * emid * kev2erg


def render_spectral_plot_html(
    observation_ids,
    analysis="wavelength",
    grouping_method=None,
    grouping_value=None,
    add_plus_minus_orders=False,
    add_heg_meg=False,
    analysis_type: Literal["rate", "counts", "photon", "erg"] = "rate",
    return_data_out: bool = False,
):
    """Render a Bokeh plot for selected TGCat observation rows.

    Notes
    -----
    We are still exploring if this approach is fast enough. Here is a thought
    for significant speed-up:
    Currently, the pha is read first, and then looping over it, the arf is added
    as needed for some of the spectra (e.g. not HETG order -3).
    """
    sherpa_plot.set_backend("BokehBackend")
    chi2 = Chi2Gehrels()
    extra_dataplot_arg = {}
    plot_analysis_type = analysis_type
    if analysis_type in ("photon", "erg"):
        dataplot = NaiveUnfoldedPHAPlot()
        extra_dataplot_arg["unit"] = analysis_type
        analysis_type = "rate"
    else:
        dataplot = DataPHAPlot()
    grouping_method, grouping_value = validate_grouping(grouping_method, grouping_value)
    if isinstance(observation_ids, int):
        observation_ids = [observation_ids]
    observations = Observation.objects.filter(id__in=observation_ids).filter(reject="N")
    unique_source = len({obs.srcid for obs in observations}) == 1
    multi_observation_plot = len(observations) > 1

    rendered_count = 0
    first_plot = True
    legend_items = []
    whisker_checkbox = Checkbox(label="Show error bars", active=True)
    whisker_groups = []
    linked_whisker_ids = set()
    y_source_exposure = {}
    range_sum_datasets = []

    data_out = {}

    for obs in observations:
        source = Source.objects.filter(srcid=obs.srcid).first()
        phas = load_spectra(obs.id)
        if add_heg_meg:
            assert add_plus_minus_orders
            spec = {"combined": coadd([v for k, v in phas.items()])}
        elif add_plus_minus_orders:
            spec = {}
            for part in (1, 2, 3):
                speclist = [v for k, v in phas.items() if k[0] == part]
                if speclist:
                    # Check if there are any spectra for this part
                    spec[TG_PART[part]] = coadd(speclist)
        else:
            spec = {f"{TG_PART[k[0]]} {k[1]}": v for k, v in phas.items()}

        for name, pha in spec.items():
            pha.set_analysis(analysis, analysis_type)
            if grouping_method in GROUPING_PARAMETER:
                getattr(pha, grouping_method)(grouping_value)
            dataplot.prepare(pha, stat=chi2, **extra_dataplot_arg)
            if multi_observation_plot:
                obs_title = f"Obs {obs.id}"
            else:
                obs_title = ""
            if obsid_has_multiple_obi(obs.obsid):
                obs_title += f" (OBI {obs.obi})"
            if not unique_source:
                source = Source.objects.filter(srcid=obs.srcid).first()
                assert source is not None
                obs_title += f" {source.source_name}"
            obs_title += f" {name}"

            data_out[obs_title] = Table(
                {
                    "xlo": dataplot.xlo,
                    "xhi": dataplot.xhi,
                    "y": dataplot.y,
                    "yerr": dataplot.yerr,
                },
                meta={
                    "xlabel": dataplot.xlabel,
                    "ylabel": dataplot.ylabel,
                    "analysis": analysis,
                    "analysis_type": analysis_type,
                    "grouping_method": grouping_method,
                    "grouping_value": grouping_value,
                },
            )

            dataplot.plot(
                label=obs_title,
                linestyle="-",
                marker=None,
                overplot=not first_plot,
                xerrorbars=True,
                yerrorbars=True,
            )
            first_plot = False
            # In Sherpa 4.19, the labels set in the plot() call above are not automatically added to the legend,
            # so we manually add them here.
            # This can be removed when Sherpa supports this.
            figure_grid = sherpa_plot.backend.current_fig
            figure = figure_grid.children[0][0]
            renderers = figure.renderers[rendered_count:]
            # TEMPORARY WORKAROUND: Sherpa/Bokeh currently assigns a default color to
            # the `Whisker` glyphs, so the error bars do not match the plotted line.
            # Reset the whisker colors here until the Sherpa bug is fixed.
            reset_sherpa_bokeh_whisker_colors(figure)
            rendered_count = len(figure.renderers)
            dataset_whiskers = [
                whisker
                for whisker in collect_sherpa_bokeh_whisker_renderers(figure)
                if whisker.id not in linked_whisker_ids
            ]
            linked_whisker_ids.update(whisker.id for whisker in dataset_whiskers)
            if dataset_whiskers:
                link_whisker_muting(renderers, dataset_whiskers, whisker_checkbox)
                whisker_groups.append((renderers, dataset_whiskers))
            # Remember which spectrum's exposure belongs to each new data source
            # (lines: ``data_source``, error bars: ``Whisker.source``).
            for node in collect_plot_renderers(
                figure
            ) + collect_sherpa_bokeh_whisker_renderers(figure):
                node_source = getattr(node, "data_source", None) or getattr(
                    node, "source", None
                )
                if node_source is not None and node_source.id not in y_source_exposure:
                    y_source_exposure[node_source.id] = (
                        node_source,
                        getattr(pha, "exposure", None) or 1.0,
                    )
            line_renderers = [
                r
                for r in renderers
                if type(getattr(r, "glyph", None)).__name__ == "Line"
            ]
            if line_renderers:
                range_sum_datasets.append((obs_title, line_renderers[0].data_source))
            legend_items.append(
                LegendItem(
                    label=obs_title,
                    renderers=renderers,
                )
            )
            # end manual legend workaround

    # Since the can't control the default Bokeh figure size from Sherpa,
    # we manually resize the figure here to a rectangular format that should work on most screens.
    figure_grid = sherpa_plot.backend.current_fig
    figure = figure_grid.children[0][0]
    whisker_checkbox.js_on_change(
        "active",
        CustomJS(
            args={
                "line_groups": [g[0] for g in whisker_groups],
                "whisker_groups": [g[1] for g in whisker_groups],
            },
            code="""
                // An error bar is shown only if its line is visible and the box is checked
                const show = cb_obj.active;
                whisker_groups.forEach((whiskers, i) => {
                    const line_visible = line_groups[i].every(r => r.visible);
                    const visible = show && line_visible;
                    for (const whisker of whiskers) {
                        for (const obj of [whisker, whisker.upper_head, whisker.lower_head]) {
                            if (obj) obj.visible = visible;
                        }
                        whisker.change.emit();
                    }
                });
            """,
        ),
    )
    try:
        y_axis = figure.yaxis[0]
        y_label = y_axis.axis_label or ""
    except (AttributeError, IndexError):
        y_axis, y_label = None, ""

    figure_legend = Legend(items=legend_items) if legend_items else None
    figure.toolbar_location = "above"
    figure.toolbar.logo = None
    for rendered_figure, _, _ in figure_grid.children:
        rendered_figure.width = 960
        rendered_figure.height = 540

    range_sum_box = add_range_sum_tool(
        figure,
        range_sum_datasets,
        plot_analysis_type,
        RANGE_SUM_TITLES.get(plot_analysis_type, "Sum in range"),
    )
    widget_row = row(whisker_checkbox, *add_axis_controls(figure), sizing_mode="fixed")

    plot_layout = column(widget_row, figure)
    figure.add_layout(figure_legend, "right")
    figure.legend.click_policy = "hide"
    figure.legend.title = "Click to hide/show"

    figure.title = "Spectra Plot"
    if "unit" in extra_dataplot_arg:
        figure.title = (
            "Unfolded spectrum for quicklook only. Not suitable for analysis."
        )

    if range_sum_box is not None:
        plot_layout = column(plot_layout, range_sum_box)

    div, script = components(plot_layout)
    html = f"{CDN.render_css()}{CDN.render_js()}{div}{script}"
    if return_data_out:
        return html, data_out
    return html
