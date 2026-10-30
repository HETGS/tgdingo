# Copyright (C) 2026  MIT - see LICENSE.md
from .search_state import last_search_url


def search_state(request):
    """Expose the last search link to the shared page header."""
    return {"last_search_url": last_search_url(request)}
