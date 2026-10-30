# Copyright (C) 2026  MIT - see LICENSE.md
"""Generate the clickable full-sky Galactic-coordinate observation map."""

import io
import hashlib
from urllib.parse import urlencode

import matplotlib
import numpy as np
from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.wcs import WCS
from django.conf import settings
from django.db.models import OuterRef, Subquery
from django.urls import reverse

matplotlib.use("svg")

from matplotlib.backends.backend_svg import FigureCanvasSVG
from matplotlib.figure import Figure

from ..models import Observation


def _observation_rows():
    """Return a list of unique ObsID rows with RA and Decl coordinates.

    The function uses a subquery to select the first valid observation
    row for each obsid, avoiding duplicate ObsIDs before the map is generated.
    """
    first_observation = (
        Observation.objects.filter(
            obsid=OuterRef("obsid"),
            reject="N",
            ra__isnull=False,
            decl__isnull=False,
        )
        .order_by("id")
    )
    return list(
        Observation.objects.filter(reject="N")
        .exclude(ra__isnull=True)
        .exclude(decl__isnull=True)
        .filter(id=Subquery(first_observation.values("id")[:1]))
        .values("obsid", "ra", "decl")
        .order_by("obsid", "id")
    )


def _cache_paths():
    cache_path = settings.TEMPORARY_DATA / "sky_map.svg"
    return cache_path, cache_path.with_suffix(".svg.sha256")


def sky_map_svg():
    """Return an SVG map with one clickable marker for each unique ObsID.

    Cache the generated SVG and only regenerate it if the underlying observation data has changed.
    """
    observations = _observation_rows()
    signature = hashlib.sha256(repr(observations).encode("utf-8")).hexdigest()
    cache_path, signature_path = _cache_paths()
    if (
        cache_path.is_file()
        and signature_path.is_file()
        and signature_path.read_text(encoding="ascii").strip() == signature
    ):
        return cache_path.read_text(encoding="utf-8")

    equatorial_coordinates = SkyCoord(
        ra=[observation["ra"] for observation in observations] * u.deg,
        dec=[observation["decl"] for observation in observations] * u.deg,
    )

    figure = Figure(figsize=(12, 6), dpi=100)
    FigureCanvasSVG(figure)
    wcs = WCS(naxis=2)
    wcs.wcs.ctype = ["GLON-MOL", "GLAT-MOL"]
    wcs.wcs.crval = [0, 0]
    wcs.wcs.crpix = [180, 90]
    wcs.wcs.cdelt = [-1, 1]
    axes = figure.add_subplot(111, projection=wcs)
    axes.set_xlim(0, 360)
    axes.set_ylim(0, 180)
    longitude_axis = axes.coords[0]
    latitude_axis = axes.coords[1]
    longitude_axis.set_axislabel("Galactic longitude (l)")
    latitude_axis.set_axislabel("Galactic latitude (b)")
    longitude_axis.set_ticks(spacing=29.999 * u.deg)
    latitude_axis.set_ticks(spacing=15 * u.deg)
    longitude_axis.grid(color="#64748b", alpha=0.35, linestyle=":")
    latitude_axis.grid(color="#64748b", alpha=0.35, linestyle=":")
    figure.subplots_adjust(left=0.1, right=0.95, bottom=0.14, top=0.9)
    figure.text(0.5, 0.04, "Galactic longitude (l)", ha="center", va="center")
    figure.text(
        0.03,
        0.5,
        "Galactic latitude (b)",
        ha="center",
        va="center",
        rotation="vertical",
    )

    search_path = reverse("catalog:search_results")
    elements = axes.scatter(
        equatorial_coordinates.ra,
        equatorial_coordinates.dec,
        transform=axes.get_transform("fk5"),
        s=30,
        edgecolor="b",
        facecolor="b",
        alpha=0.2,
    )
    coordinate_strings = np.char.add(
        np.char.mod("%.6f, ", equatorial_coordinates.ra.deg),
        np.char.mod("%.6f", equatorial_coordinates.dec.deg),
    )
    elements.set_urls(
        [
            f"{search_path}?{urlencode({'q': query, 'radius': 0.25})}"
            for query in coordinate_strings
        ]
    )

    output = io.StringIO()
    figure.savefig(output, format="svg", bbox_inches="tight")
    svg = output.getvalue()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(svg, encoding="utf-8")
    signature_path.write_text(signature, encoding="ascii")
    return svg
