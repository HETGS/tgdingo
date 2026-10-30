# Copyright (C) 2026  MIT - see LICENSE.md
"""Search helpers for finding TGCat sources and observations.

This module contains coordinate parsing, name resolution, result formatting,
and request-context helpers used by the catalog search views.
"""

import functools
import re

from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.coordinates.name_resolve import NameResolveError
from django.db import DatabaseError

from ..models import Observation, Source


def parse_coordinate(value):
    """Parse a user-supplied coordinate string into an Astropy SkyCoord."""
    if value is None:
        return None

    text = re.sub(r"\s+", " ", value.strip())
    text = re.sub(r":", " ", text)
    if not text:
        return None

    if "," in text:
        parts = [part.strip() for part in text.split(",") if part.strip()]
        if len(parts) == 2:
            try:
                return SkyCoord(parts[0], parts[1], unit=(u.deg, u.deg))
            except (TypeError, ValueError, u.UnitsError):
                pass

    tokens = text.split()
    if len(tokens) == 2:
        try:
            return SkyCoord(float(tokens[0]), float(tokens[1]), unit=u.deg)
        except (TypeError, ValueError):
            pass
        try:
            return SkyCoord(tokens[0], tokens[1], unit=(u.hourangle, u.deg))
        except (TypeError, ValueError, u.UnitsError):
            pass

    if len(tokens) >= 6:
        ra_text = " ".join(tokens[:3])
        dec_text = " ".join(tokens[3:6])
        try:
            return SkyCoord(ra_text, dec_text, unit=(u.hourangle, u.deg))
        except (TypeError, ValueError, u.UnitsError):
            pass

    return None


def observation_detail_slug(obsid, obi=None, obsid_counts=None):
    """Return the canonical observation detail URL slug for a row."""
    if obsid is None:
        return ""
    if obsid_counts is not None and obsid_counts.get(obsid, 0) > 1 and obi is not None:
        return f"{obsid}-{obi}"
    return str(obsid)


def observation_result_entries(observations, source=None):
    """Convert observation records into deduplicated result dictionaries."""
    results = []
    seen = set()
    obsid_counts = {}
    for observation in observations:
        obsid_counts[observation.obsid] = obsid_counts.get(observation.obsid, 0) + 1

    for observation in observations:
        source_for_observation = source
        if source_for_observation is None:
            source_for_observation = Source.objects.filter(
                srcid=observation.srcid
            ).first()
            assert source_for_observation is not None, (
                "Observation has no matching source."
            )
        key = (observation.obsid, observation.obi, observation.srcid)
        if key in seen:
            continue
        seen.add(key)

        observation_date_iso = observation.date_obs.strftime("%Y-%m-%d %H:%M:%S")
        results.append(
            {
                "name": source_for_observation.source_name,
                "observation_id": observation.obsid,
                "obi": observation.obi,
                "show_obi": obsid_counts.get(observation.obsid, 0) > 1,
                "detail_slug": observation_detail_slug(
                    observation.obsid, observation.obi, obsid_counts
                ),
                "tgcat_id": observation.id,
                "instrument": observation.instrument,
                "grating": observation.grating,
                "exposure": observation.exposure,
                "exposure_ks": round(observation.exposure / 1000.0),
                "observation_date_iso": observation_date_iso,
                "source_id": source_for_observation.srcid,
            }
        )
    return results


def source_observation_results(source):
    """Build result records for all accepted observations attached to a source."""
    matched_observations = list(
        Observation.objects.filter(srcid=source.srcid)
        .filter(reject="N")
        .order_by("obsid")
        .all()
    )
    return observation_result_entries(matched_observations, source=source)


def coordinate_search_results(query, radius_deg: float = 0.1):
    """Return accepted observations within a radius of a coordinate."""
    coord = query if isinstance(query, SkyCoord) else parse_coordinate(query)
    if coord is None:
        return []

    radius = float(radius_deg or 0.1)
    sources = list(Source.objects.filter(reject="N").order_by("srcid").all())
    if not sources:
        return []

    catalog = SkyCoord([s.ra for s in sources], [s.decl for s in sources], unit=u.deg)
    d2d = coord.separation(catalog)
    matches = d2d < radius * u.deg

    results = []
    for match_index, is_match in enumerate(matches):
        if is_match:
            results.extend(source_observation_results(sources[int(match_index)]))
    return results


@functools.lru_cache(maxsize=256)
def resolve_name(query):
    """Resolve a catalog name once per process and cache success or failure."""
    try:
        return SkyCoord.from_name(query)
    except (ValueError, TypeError, NameResolveError):
        return None


def search_results(query: str, radius_deg: float = 0.1):
    """Search catalog sources and observations by name, coordinate, or obsid."""
    if not query:
        return []

    query = query.strip()
    observation_ids_match = re.fullmatch(r"\d+(?:[,\s]+\d+)*", query)
    if observation_ids_match:
        observation_ids = [int(value) for value in re.split(r"[,\s]+", query)]
        matching_observations = list(
            Observation.objects.filter(obsid__in=observation_ids)
            .filter(reject="N")
            .order_by("id")
            .all()
        )
        return observation_result_entries(matching_observations)

    if parse_coordinate(query) is not None:
        return coordinate_search_results(query, radius_deg=radius_deg)

    results = []
    try:
        objects = (
            Source.objects.filter(source_name__icontains=query)
            | Source.objects.filter(simbad_ID__icontains=query)
            | Source.objects.filter(ned_ID__icontains=query)
        )
        for source in objects:
            results.extend(source_observation_results(source))
    except (AttributeError, TypeError, DatabaseError):
        pass

    resolved_coord = resolve_name(query)
    if resolved_coord is not None:
        results.extend(coordinate_search_results(resolved_coord, radius_deg=radius_deg))

    seen = set()
    deduplicated = []
    for result in results:
        key = (
            result.get("name"),
            result.get("observation_id"),
            result.get("obi"),
            result.get("instrument"),
            result.get("source_id"),
        )
        if key not in seen:
            seen.add(key)
            deduplicated.append(result)
    return deduplicated


def search_context(request):
    """Build the context for a catalog results page."""
    query = (request.GET.get("q") or "").strip()
    radius_raw = request.GET.get("radius")
    try:
        radius = float(radius_raw)
    except (TypeError, ValueError):
        radius = 0.1
    return {"query": query, "radius": radius, "results": search_results(query, radius)}
