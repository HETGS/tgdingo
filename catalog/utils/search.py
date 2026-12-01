# Copyright (C) 2026  MIT - see LICENSE.md
"""Search helpers for finding TGCat sources and observations.

This module contains coordinate parsing, name resolution, result formatting,
and request-context helpers used by the catalog search views.
"""

import functools
import re
from collections import defaultdict
from datetime import date, datetime

import numpy as np
from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.coordinates.name_resolve import NameResolveError
from django.db import DatabaseError, connections, router

from ..models import Observation, Source, SpecProperty

# Fields from ObsID that are always included in the search results
FIXED_OBSERVATION_FIELDS = {
    "obsid",
    "instrument",
    "grating",
    "exposure",
    "date_obs",
}

# The default is to offer all field in table "obsid",
# but some fields are never used to meant to internal use only.
EXCLUDED_OPTIONAL_OBSERVATION_FIELDS = {
    "phase",
    "period",
    "dtycycle",
    "zo_method",
    "finzero_version",
    "vv_sci",
    "vv_date",
    "reject",
    "review",
    "notes",
    "grpflg",
    "tgcat_version",
    "proc_version",
    "multiple_sources",
    "extended",
}


# There are more bands in the table, but the list of choices is so long
# that it is not practical to offer them all as optional columns.
SELECTABLE_SPEC_PROPERTY_LABELS = {
    "heg_band": "HEG band",
    "meg_band": "MEG band",
    "letgs_band": "LETGS band",
    "letg_acis_band": "LETG/ACIS band",
    "zeroth_order": "Zeroth order",
    "Fe K": "Fe K",
    "Ca19": "Ca XIX",
    "Si14": "Si XIV",
    "Si13": "Si XIII",
    "Mg12": "Mg XII",
    "Mg11": "Mg XI",
    "Ne10": "Ne X",
    "Ne9": "Ne IX",
    "O8a": "O VIII",
    "O7": "O VII",
}


SELECTABLE_SPEC_PROPERTY_FIELDS = {
    "energy_flux": "flux",
    "err_energy_flux": "flux error",
    "count_rate": "rate",
    "err_count_rate": "rate error",
}

OBSERVATION_COLUMN_LABELS = {
    "id": "TGCat ID",
    "qid": "Query ID",
    "grpid": "Group ID",
    "srcid": "Source ID",
    "obi": "OBI",
    "target": "Target",
    "pi": "PI",
    "detector_aimpoint": "Detector aimpoint",
    "readmode": "Read mode",
    "datamode": "Data mode",
    "x": "X",
    "y": "Y",
    "ra": "RA",
    "decl": "Declination",
    "ra_targ": "Target RA",
    "dec_targ": "Target declination",
    "proc_date": "Processing date",
    "events": "Events",
    "windowed": "Windowed",
    "extended": "Extended",
    "multiple_sources": "Multiple sources",
    "pileup": "Pileup",
    "ciao_version": "CIAO version",
    "caldb_version": "CALDB version",
    "review": "Review",
    "grpflg": "Group flag",
    "comment": "Comment",
}

ADDITIONAL_RESULT_COLUMNS = (
    *(
        {
            "key": f"obsid_{field.name}",
            "field": field.name,
            "table": "obsid",
            "label": f"{OBSERVATION_COLUMN_LABELS.get(field.name, field.name)}",
        }
        for field in Observation._meta.concrete_fields
        if field.name not in FIXED_OBSERVATION_FIELDS
        and field.name not in EXCLUDED_OPTIONAL_OBSERVATION_FIELDS
    ),
    *(
        {
            "key": f"spec_prop_{label}_{field}",
            "field": field,
            "spec_label": label,
            "table": "spec_prop",
            "label": f"{label_display} {field_display}",
        }
        for label, label_display in SELECTABLE_SPEC_PROPERTY_LABELS.items()
        for field, field_display in SELECTABLE_SPEC_PROPERTY_FIELDS.items()
    ),
)
ADDITIONAL_RESULT_COLUMN_KEYS = tuple(
    column["key"] for column in ADDITIONAL_RESULT_COLUMNS
)


def _display_value(value):
    """Convert a database value to stable, readable table text."""
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _spectral_properties_by_observation(observation_ids):
    """Load all spectral-property rows with one query for the result set."""
    properties_by_observation = defaultdict(list)
    if not observation_ids:
        return properties_by_observation

    database = router.db_for_read(SpecProperty)
    if (
        SpecProperty._meta.db_table
        not in connections[database].introspection.table_names()
    ):
        return properties_by_observation

    fields = [field.name for field in SpecProperty._meta.concrete_fields]
    rows = SpecProperty.objects.filter(id__in=observation_ids).values(*fields)
    for row in rows:
        properties_by_observation[row["id"]].append(row)
    return properties_by_observation


def _spec_property_value(rows, label, field_name):
    """Return one spectral-property field for the requested label."""
    row = next((row for row in rows if row.get("label") == label), None)
    if row is None:
        return ""
    value = row.get(field_name)
    if isinstance(value, (int, float)):
        if value != 0 and abs(value) < 1e-4:
            return f"{value:.1e}"
        return f"{value:.2g}"
    return _display_value(value)


def _additional_result_values(observation, spectral_properties):
    """Build every optional output value for a search result."""
    properties = spectral_properties.get(observation.id, [])
    values = []
    for column in ADDITIONAL_RESULT_COLUMNS:
        if column["table"] == "obsid":
            value = _display_value(getattr(observation, column["field"], None))
        else:
            value = _spec_property_value(
                properties, column["spec_label"], column["field"]
            )
        values.append({"key": column["key"], "value": value})
    return values


def complete_additional_result_values(results):
    """Ensure externally produced result dictionaries have a complete column shape."""
    for result in results:
        result.setdefault(
            "additional_columns",
            [{"key": key, "value": ""} for key in ADDITIONAL_RESULT_COLUMN_KEYS],
        )
    return results


def parse_coordinate(value):
    """Parse a user-supplied coordinate string into an Astropy SkyCoord.

    The function attempts to parse the input string as a coordinate in various formats.
    If the parsing is successful, it returns a SkyCoord object; otherwise, it returns None
    to indicate that the input could not be interpreted as a valid coordinate.

    The following formats are supported:
    - Decimal degrees: "165.45593, -34.70856" or "165.45593 -34.70856"
    - Sexagesimal: "11 01 51.90 -34 42 17.03" or "11:01:51 -34:42:17" or "11 01 -34 42"

    In other words, if there are two tokens, they are interpreted as decimal degrees.
    If there are 4 or 6 tokens, they are interpreted as sexagesimal coordinates.
    """
    if value is None:
        return None

    text = re.sub(r"\s+", " ", value.strip())
    text = text.replace(",", " ").replace(":", " ")
    if not text:
        return None

    tokens = text.split()
    n_token = len(tokens)
    if n_token == 2:
        try:
            return SkyCoord(tokens[0], tokens[1], unit=(u.deg, u.deg))
        except (TypeError, ValueError, u.UnitsError):
            pass

    # examples for len=4: 11 01 -34 42, len=6: 11 01 51.90 -34 42 17.03, etc.
    if n_token in [4, 6]:
        ra_text = " ".join(tokens[: n_token // 2])
        dec_text = " ".join(tokens[n_token // 2 :])
        try:
            return SkyCoord(ra_text, dec_text, unit=(u.hourangle, u.deg))
        except (TypeError, ValueError, u.UnitsError):
            pass

    return None


def observation_result_entries(observations, source=None):
    """Convert observation records into deduplicated result dictionaries."""
    results = []
    seen = set()
    obsid_counts = {}
    for observation in observations:
        obsid_counts[observation.obsid] = obsid_counts.get(observation.obsid, 0) + 1
    spectral_properties = _spectral_properties_by_observation(
        {observation.id for observation in observations}
    )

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
                "tgcat_id": observation.id,
                "instrument": observation.instrument,
                "grating": observation.grating,
                "exposure": observation.exposure,
                "exposure_ks": round(observation.exposure / 1000.0),
                "observation_date_iso": observation_date_iso,
                "source_id": source_for_observation.srcid,
                "additional_columns": _additional_result_values(
                    observation, spectral_properties
                ),
            }
        )
    return results


def coordinate_search_results(coord: SkyCoord, radius_deg: float):
    """Return accepted observations within a radius of a coordinate."""
    if coord is None:
        return []  # Should not happen, but just in case, better than crashing.

    # "or" statement will get default in case radius_deg is None or not a number
    radius = float(radius_deg or 0.1)

    sources = list(Source.objects.filter(reject="N").order_by("srcid").all())

    catalog = SkyCoord([s.ra for s in sources], [s.decl for s in sources], unit=u.deg)
    srcids = np.array([s.srcid for s in sources])
    d2d = coord.separation(catalog)
    matches = d2d < radius * u.deg

    matching_observations = list(
        Observation.objects.filter(srcid__in=list(srcids[matches]))
        .filter(reject="N")
        .order_by("id")
        .all()
    )
    return observation_result_entries(matching_observations)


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

    coord = parse_coordinate(query)
    if coord is not None and radius_deg > 0:
        return coordinate_search_results(coord, radius_deg=radius_deg)

    results = []
    try:
        objects = (
            Source.objects.filter(source_name__icontains=query)
            | Source.objects.filter(simbad_ID__icontains=query)
            | Source.objects.filter(ned_ID__icontains=query)
        )
        srcids = [s.srcid for s in objects]
        matching_observations = list(
            Observation.objects.filter(srcid__in=list(srcids))
            .filter(reject="N")
            .order_by("id")
            .all()
        )
        results = observation_result_entries(matching_observations)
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
    results = complete_additional_result_values(search_results(query, radius))
    return {"query": query, "radius": radius, "results": results}
