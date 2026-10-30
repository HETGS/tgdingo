# Copyright (C) 2026  MIT - see LICENSE.md
"""Helpers for displaying summary statistics about the TGCat catalog."""

from django.db.models import Count

from ..models import Observation, Source


def catalog_statistics():
    """Return summary counts and the source with the most catalog entries."""
    accepted_observations = Observation.objects.filter(reject="N")
    entry_counts = (
        accepted_observations.values("srcid")
        .annotate(entry_count=Count("id"))
    )

    source_names = dict(Source.objects.values_list("srcid", "source_name"))
    entries_by_source_name = {}
    for entry_count in entry_counts:
        source_name = source_names.get(entry_count["srcid"], "Unknown source")
        entries_by_source_name[source_name] = (
            entries_by_source_name.get(source_name, 0) + entry_count["entry_count"]
        )

    most_entries_source = None
    if entries_by_source_name:
        source_name, entry_count = max(
            entries_by_source_name.items(),
            key=lambda item: (item[1], item[0]),
        )
        most_entries_source = {
            "name": source_name,
            "entries": entry_count,
        }

    return {
        "total_spectra": accepted_observations.count(),
        "unique_obsids": accepted_observations.values("obsid").distinct().count(),
        "unique_sources": accepted_observations.values("srcid").distinct().count(),
        "most_entries_source": most_entries_source,
    }
