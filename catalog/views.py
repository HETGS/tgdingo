# Copyright (C) 2026  MIT - see LICENSE.md
import io
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import quote_plus

from django.conf import settings
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

PREVIEW_IMAGE_ROOT = settings.PREVIEW_IMAGE_ROOT

from .forms import GROUPING_PARAMETER, PlotSelectionForm
from .models import FileRecord, Observation, Source
from .search_state import (
    remember_search,
    remember_search_columns,
    search_results_url,
    selected_search_columns,
)
from .utils.search import (
    ADDITIONAL_RESULT_COLUMNS,
    ADDITIONAL_RESULT_COLUMN_KEYS,
    search_context,
)
from .utils.sky_map import sky_map_svg
from .utils.specta import render_spectral_plot_html
from .utils.statistics import catalog_statistics
from .utils.utils import (
    file_record_path,
    obsid_has_multiple_obi,
    selected_observation_display_name,
)

DOWNLOAD_DATA_OPTIONS = {
    "ARF, RMF, PHA2": [["arf", "rmf", "pha2"], True],
    "PHA Type 1": [["pha1"], False],
    "light curves": [["lc"], False],
    "summary plots": [["sum"], False],
    "obspar": [["obspar"], False],
    "Event files (evt2)": [["evt2"], False],
}

PLOT_ANALYSIS_MODES = ("wavelength", "channel", "energy")
IMAGE_LABELS = {
    "summary_flux_overview": "Overview spectrum",
    "summary_im-b": "Image and orientation",
    "summary_im-a": "Image around 0th order",
    "summary_lc": "Light curve",
    "summary_imsp": "Extraction regions",
    "summary_im_osum": "Order sorting",
    "summary_spf": "Grating spectrum (page 1)",
    "summary_spf-1": "Grating spectrum (page 2)",
    "summary_spc": "Grating spectrum (page 1)",
    "summary_spc-1": "Grating spectrum (page 2)",
    "summary_spc-2": "Grating spectrum (page 3)",
    "summary_spc-3": "Grating spectrum (page 4)",
}


def home(request):
    """Render the TGCat home page.

    Parameters
    ----------
    request : HttpRequest
        Incoming request.

    Returns
    -------
    HttpResponse
        Home page with the search form.
    """
    return render(
        request,
        "catalog/home.html",
        {"catalog_statistics": catalog_statistics()},
    )


def sky_map(request):
    """Render the clickable Galactic-coordinate observation map."""
    return render(request, "catalog/sky_map.html", {"sky_map_svg": sky_map_svg()})


def search_results(request):
    """Render catalog results for the submitted search query."""
    context = search_context(request)
    selected_columns = selected_search_columns(
        request, ADDITIONAL_RESULT_COLUMN_KEYS
    )
    context["additional_result_columns"] = [
        {**column, "visible": column["key"] in selected_columns}
        for column in ADDITIONAL_RESULT_COLUMNS
    ]
    context["last_search_url"] = search_results_url(
        context["query"], context["radius"]
    )
    response = render(request, "catalog/search_results.html", context)
    if context["query"]:
        remember_search(response, context["query"], context["radius"])
    return response


@require_POST
def save_search_columns(request):
    """Persist the optional columns currently shown in the results table."""
    requested_columns = request.POST.getlist("columns")
    allowed_columns = set(ADDITIONAL_RESULT_COLUMN_KEYS)
    columns = list(
        dict.fromkeys(
            column for column in requested_columns if column in allowed_columns
        )
    )
    response = JsonResponse({"columns": columns})
    remember_search_columns(response, columns)
    return response


def help(request):
    """Render a static help page with example search queries.

    Parameters
    ----------
    request : HttpRequest
        Incoming help request.

    Returns
    -------
    HttpResponse
        Search examples page that demonstrates accepted query formats.
    """
    return render(request, "catalog/help.html")


def _normalized_obsid_list(values):
    """Parse a list of selected TGCat row IDs from the request."""
    selected = []
    for value in values:
        for token in str(value).split(","):
            token = token.strip()
            if not token:
                continue
            try:
                selected.append(int(token))
            except ValueError:
                continue
    return list(dict.fromkeys(selected))


def _selected_download_file_entries(selected_obsids, selected_categories):
    """Yield selected TGCat files and their archive-relative names."""
    selected_categories = set(selected_categories)
    allowed_types = {
        file_type.lower()
        for category in selected_categories
        for file_type in DOWNLOAD_DATA_OPTIONS.get(category, [[], False])[0]
    }

    for obsid in selected_obsids:
        observations = list(
            Observation.objects.filter(id=obsid).filter(reject="N").order_by("id").all()
        )
        for observation in observations:
            file_rows = (
                FileRecord.objects.filter(id=observation.id)
                .filter(name="file")
                .exclude(value__isnull=True)
                .exclude(value="")
                .order_by("arc", "type", "value")
                .all()
            )
            for row in file_rows:
                file_type = str(getattr(row, "type", "") or "").strip().lower()
                if not file_type or file_type not in allowed_types:
                    continue

                arc_name = str(getattr(row, "arc", "") or "").strip()
                value_name = str(getattr(row, "value", "") or "").strip()
                source_path = file_record_path(
                    observation.id, file_type, value_name, arc_name
                )
                if source_path is None:
                    continue

                archive_name = (
                    f"obs_{getattr(observation, 'obsid', 'unknown')}_"
                    f"tgid_{getattr(observation, 'id', 'unknown')}"
                    f"/{source_path.name}"
                )
                yield source_path, archive_name


def _build_download_archive(selected_obsids, selected_categories, archive_format="zip"):
    """Create a zip or tar archive of all matching TGCat files for the selected observations."""
    archive_buffer = io.BytesIO()
    archive_format = archive_format.lower()

    if archive_format == "tar":
        with tarfile.open(fileobj=archive_buffer, mode="w") as archive:
            for source_path, archive_name in _selected_download_file_entries(
                selected_obsids, selected_categories
            ):
                archive.add(source_path, arcname=archive_name, recursive=False)
    # Catches everything that's not "tar". Usually this means ZIP, but means
    # it doesn't crash with a malicious archive_format value.
    else:
        # Individual data files in the database are already compressed
        # so compressing again here would take a lot of time with only a few % gain of space.
        # Default compression is ZIP_STORED, which is fast and does not recompress the files.
        with zipfile.ZipFile(archive_buffer, mode="w") as archive:
            for source_path, archive_name in _selected_download_file_entries(
                selected_obsids, selected_categories
            ):
                archive.write(source_path, arcname=archive_name)

    archive_buffer.seek(0)
    return archive_buffer


def _sanitize_archive_name(value):
    """Convert a dataset label into a safe archive entry name."""
    text = str(value or "spectrum")
    cleaned = "".join(
        ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in text
    )
    cleaned = cleaned.strip("._ ") or "spectrum"
    return cleaned + ".ecsv"


def _build_plot_data_archive(data_out, archive_format="zip"):
    """Create a zip or tar archive of the plotted datasets as ECSV tables."""
    archive_buffer = io.BytesIO()
    archive_format = (archive_format or "zip").lower()

    if archive_format == "tar":
        with tarfile.open(fileobj=archive_buffer, mode="w") as archive:
            for title, table in data_out.items():
                filename = _sanitize_archive_name(title)
                content = io.StringIO()
                table.write(content, format="ascii.ecsv", overwrite=True)
                payload = content.getvalue().encode("utf-8")
                info = tarfile.TarInfo(filename)
                info.size = len(payload)
                archive.addfile(info, io.BytesIO(payload))
    else:
        with zipfile.ZipFile(archive_buffer, mode="w") as archive:
            for title, table in data_out.items():
                filename = _sanitize_archive_name(title)
                content = io.StringIO()
                table.write(content, format="ascii.ecsv", overwrite=True)
                archive.writestr(filename, content.getvalue())

    archive_buffer.seek(0)
    return archive_buffer


def download_selection(request):
    """Render the bulk-download selection page or return a ZIP/TAR archive for the chosen groups."""
    raw_obsids = (
        request.GET.getlist("obsids")
        + request.POST.getlist("obsids")
        + request.GET.getlist("tgcat_ids")
        + request.POST.getlist("tgcat_ids")
    )
    selected_obsids = _normalized_obsid_list(raw_obsids)

    selected_obs_labels = [
        selected_observation_display_name(obsid) for obsid in selected_obsids
    ]

    if request.method == "POST":
        selected_categories = request.POST.getlist("categories") or []
        if not selected_obsids or not selected_categories:
            return render(
                request,
                "catalog/download_selection.html",
                {
                    "selected_obsids": selected_obsids,
                    "selected_obs_labels": selected_obs_labels,
                    "selected_categories": [],
                    "download_options": DOWNLOAD_DATA_OPTIONS,
                    "error": "Select at least one observation and one download option.",
                },
            )

        archive_format = request.POST.get("archive_format", "zip").lower()
        if archive_format not in {"zip", "tar"}:
            archive_format = "zip"

        archive_buffer = _build_download_archive(
            selected_obsids, selected_categories, archive_format
        )
        content_type = (
            "application/x-tar" if archive_format == "tar" else "application/zip"
        )
        extension = "tar" if archive_format == "tar" else "zip"
        response = HttpResponse(archive_buffer.getvalue(), content_type=content_type)
        response["Content-Disposition"] = (
            f'attachment; filename="tgcat_selection.{extension}"'
        )
        return response

    default_selected_categories = [
        category
        for category, (_, is_selected_by_default) in DOWNLOAD_DATA_OPTIONS.items()
        if is_selected_by_default
    ]
    selected_categories = (
        request.GET.getlist("categories") or default_selected_categories
    )
    return render(
        request,
        "catalog/download_selection.html",
        {
            "selected_obsids": selected_obsids,
            "selected_obs_labels": selected_obs_labels,
            "selected_categories": selected_categories,
            "download_options": DOWNLOAD_DATA_OPTIONS,
            "plot_tgcat_ids": selected_obsids,
        },
    )


def plot_selection(request):
    """Render the plotting page for the currently selected observation(s)."""
    raw_tgcat_ids = request.GET.getlist("tgcat_ids") + request.POST.getlist(
        "tgcat_ids"
    )
    selected_tgcat_ids = _normalized_obsid_list(raw_tgcat_ids)
    selected_obs_labels = [
        selected_observation_display_name(tgcat_id) for tgcat_id in selected_tgcat_ids
    ]
    is_post = request.method == "POST"
    if is_post:
        plot_form = PlotSelectionForm(request.POST)
        form_is_valid = plot_form.is_valid()
        cleaned_data = plot_form.cleaned_data if form_is_valid else {}
    else:
        plot_form = PlotSelectionForm(initial={"analysis": "wavelength"})
        form_is_valid = True
        cleaned_data = {
            "analysis": "wavelength",
            "analysis_type": "rate",
            "grouping_method": "",
            "add_plus_minus_orders": False,
            "add_heg_meg": False,
        }
    analysis = cleaned_data.get("analysis", "wavelength")
    analysis_type = cleaned_data.get("analysis_type") or "rate"
    download_format = (
        request.POST.get("download_format") or request.GET.get("download_format")
    )

    plot_html = None
    plot_error = None
    data_out = {}
    if selected_tgcat_ids and form_is_valid:
        try:
            grouping_method = cleaned_data.get("grouping_method") or None
            grouping_parameter = GROUPING_PARAMETER.get(grouping_method)
            add_plus_minus_orders = bool(
                cleaned_data.get("add_plus_minus_orders", False)
            )
            add_heg_meg = bool(cleaned_data.get("add_heg_meg", False))
            render_result = render_spectral_plot_html(
                selected_tgcat_ids[0]
                if len(selected_tgcat_ids) == 1
                else selected_tgcat_ids,
                analysis,
                grouping_method,
                cleaned_data.get("group_value") if grouping_parameter else None,
                add_plus_minus_orders=add_plus_minus_orders,
                add_heg_meg=add_heg_meg,
                analysis_type=analysis_type,
                return_data_out=True,
            )
            if isinstance(render_result, tuple):
                plot_html, data_out = render_result
            else:
                plot_html = render_result
        except Exception as exc:  # pragma: no cover - runtime-only safeguard
            plot_error = str(exc)

    if download_format in {"zip", "tar"} and data_out:
        archive_buffer = _build_plot_data_archive(data_out, download_format)
        content_type = (
            "application/x-tar" if download_format == "tar" else "application/zip"
        )
        extension = "tar" if download_format == "tar" else "zip"
        response = HttpResponse(
            archive_buffer.getvalue(), content_type=content_type
        )
        response["Content-Disposition"] = (
            f'attachment; filename="spectral_plot_data.{extension}"'
        )
        return response

    return render(
        request,
        "catalog/plot_selection.html",
        {
            "selected_tgcat_ids": selected_tgcat_ids,
            "plot_tgcat_ids": selected_tgcat_ids,
            "selected_obs_labels": selected_obs_labels,
            "analysis": analysis,
            "plot_analysis_modes": PLOT_ANALYSIS_MODES,
            "plot_form": plot_form,
            "plot_html": plot_html,
            "plot_error": plot_error,
        },
    )


def _as_plain_text(value):
    """Convert binary or non-string values to plain text for template display.

    Parameters
    ----------
    value : object
        Value that may be ``None``, bytes, or another Python object.

    Returns
    -------
    str
        String-safe text representation for rendering in templates.
    """
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _preview_image_entries_for_observation(observation):
    """Return preview-image metadata for an observation from the SQL file metadata.

    The database row identifies the logical preview family (for example,
    "summary_spf.ps"), while the actual PNGs in the preview directory are page-aware and
    can exist as "tgcid_<internal_id>_summary_spf.png",
    "tgcid_<internal_id>_summary_spf-1.png", etc. We therefore check a small, known set
    of likely numbered variants rather than scanning the whole preview directory.
    """
    if not PREVIEW_IMAGE_ROOT.exists() or not PREVIEW_IMAGE_ROOT.is_dir():
        raise Http404("Preview image directory is not configured or does not exist.")

    image_rows = []
    for row in (
        FileRecord.objects.filter(id=observation.id)
        .filter(name="file")
        .filter(type="sum")
        .exclude(value__isnull=True)
        .exclude(value="")
        .order_by("type", "value")
        .all()
    ):
        value = str(getattr(row, "value", "") or "").strip()
        if not value:
            continue

        candidate = Path(value)
        stem = candidate.stem
        if not stem or "_thumb" in stem.lower():
            continue

        base_prefix = f"tgcid_{observation.id}_{stem}"
        filenames = [base_prefix + ".png"]
        filenames.extend(f"{base_prefix}-{page}.png" for page in range(1, 4))

        for filename in filenames:
            if "_thumb" in filename.lower():
                continue

            target = (PREVIEW_IMAGE_ROOT / filename).resolve()
            if not target.exists() or not target.is_file():
                continue

            name = filename.removeprefix(f"tgcid_{observation.id}_").removesuffix(
                ".png"
            )
            thumbnail = f"tgcid_{observation.id}_{name}_thumb.png"
            label = IMAGE_LABELS.get(name, name)
            image_rows.append(
                {"filename": filename, "label": label, "thumbnail": thumbnail}
            )

    return image_rows


def preview_image(request, filename):
    """Serve a preview image from the configured PNG directory."""
    target = (PREVIEW_IMAGE_ROOT / filename).resolve()
    if not target.exists() or not target.is_file():
        raise Http404("Preview image not found.")

    return FileResponse(target.open("rb"), content_type="image/png")


def observation_detail(request, tgcat_id):
    """Render a single accepted observation by TGCat row ID."""
    observation = (
        Observation.objects.filter(id=tgcat_id)
        .filter(reject="N")
        .order_by("obi", "id")
        .first()
    )
    if observation is None:
        raise Http404("Observation not found.")

    obsid = observation.obsid
    queryset = (
        Observation.objects.filter(obsid=obsid)
        .filter(reject="N")
        .order_by("obi", "id")
    )
    applicable_tgcat_ids = list(queryset.values_list("id", flat=True))
    source = Source.objects.filter(srcid=observation.srcid).first()
    show_obi = obsid_has_multiple_obi(observation.obsid)

    source_label = source.source_name
    source_url = None
    if (
        source
        and getattr(source, "simbad_ID", None)
        and str(source.simbad_ID) != "NO_AUTO_MATCH"
    ):
        source_url = (
            "https://simbad.cds.unistra.fr/simbad/sim-basic?Ident="
            + quote_plus(str(source.simbad_ID))
        )

    observation_date_iso = observation.date_obs.strftime("%Y-%m-%d %H:%M:%S")

    context = {
        "observation": observation,
        "source": source,
        "target_name": source_label,
        "source_url": source_url,
        "show_obi": show_obi,
        "coordinates": {
            "ra": getattr(observation, "ra_targ", None)
            if getattr(observation, "ra_targ", None) is not None
            else getattr(observation, "ra", None),
            "decl": getattr(observation, "dec_targ", None)
            if getattr(observation, "dec_targ", None) is not None
            else getattr(observation, "decl", None),
        },
        "exposure_ks": round(observation.exposure / 1000.0),
        "observation_date_iso": observation_date_iso,
        "comment_text": _as_plain_text(getattr(observation, "comment", None)),
        "preview_images": _preview_image_entries_for_observation(observation),
        "plot_tgcat_ids": applicable_tgcat_ids,
        "download_obsids": applicable_tgcat_ids,
    }
    return render(request, "catalog/observation_detail.html", context)


def download_product(request, filename):
    """Stream a local TGCat product file back to the client as an attachment.

    Parameters
    ----------
    request : HttpRequest
        Incoming download request.
    filename : str
        Name of the product file beneath the configured data root.

    Returns
    -------
    FileResponse
        File download response for the requested artifact.

    Raises
    ------
    Http404
        If the requested file does not exist or is not a regular file.
    """
    target = Path(settings.DATA_FILE_ROOT) / filename
    if not target.exists() or not target.is_file():
        raise Http404("Requested data product was not found.")
    return FileResponse(target.open("rb"), as_attachment=True, filename=filename)
