# Copyright (C) 2026  MIT - see LICENSE.md
import json
import math
from urllib.parse import urlencode

from django.core import signing
from django.urls import reverse

LAST_SEARCH_COOKIE = "tgdingo_last_search"
LAST_SEARCH_COOKIE_SALT = "tgdingo.last-search"
LAST_SEARCH_MAX_AGE = 30 * 24 * 60 * 60


def search_results_url(query, radius):
    """Build the URL for a catalog search."""
    return f"{reverse('catalog:search_results')}?{urlencode({'q': query, 'radius': radius})}"


def last_search_url(request):
    """Return the last valid search URL stored for this browser."""
    payload = request.get_signed_cookie(
        LAST_SEARCH_COOKIE,
        default=None,
        salt=LAST_SEARCH_COOKIE_SALT,
    )
    if payload is None:
        return reverse("catalog:search_results")

    try:
        state = json.loads(payload)
        query = state["query"]
        radius = float(state["radius"])
    except (TypeError, ValueError, KeyError, json.JSONDecodeError):
        return reverse("catalog:search_results")

    if not isinstance(query, str) or not query or not math.isfinite(radius):
        return reverse("catalog:search_results")

    return search_results_url(query, radius)


def remember_search(response, query, radius):
    """Store the latest search state in a signed cookie."""
    response.set_signed_cookie(
        LAST_SEARCH_COOKIE,
        json.dumps({"query": query, "radius": radius}),
        salt=LAST_SEARCH_COOKIE_SALT,
        max_age=LAST_SEARCH_MAX_AGE,
        httponly=True,
        samesite="Lax",
    )
