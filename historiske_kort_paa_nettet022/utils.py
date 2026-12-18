"""Small helpers with no QGIS dependencies.

Keeping URL and display formatting here makes the API contract testable without
starting QGIS.
"""

from math import isfinite
from urllib.parse import quote, urlencode


SITE_ORIGIN = "https://historiskekort.dataforsyningen.dk"
SITE_SEARCH_URL = SITE_ORIGIN + "/kort"
DOWNLOAD_BASE = SITE_ORIGIN + "/api/arkiv/download/"


def _number(value):
    number = float(value)
    if not isfinite(number):
        raise ValueError("Koordinaten er ikke et endeligt tal")
    return number


def format_point_wkt(longitude, latitude):
    """Return an EPSG:4326 point using Arkivmeta's documented axis order."""
    return "POINT({:.8f} {:.8f})".format(_number(longitude), _number(latitude))


def format_polygon_wkt(coordinates):
    """Return a closed EPSG:4326 polygon from (longitude, latitude) pairs."""
    points = [(_number(x), _number(y)) for x, y in coordinates]
    if len(points) < 4:
        raise ValueError("En polygon kræver mindst fire koordinatpar")
    if points[0] != points[-1]:
        points.append(points[0])
    body = ", ".join("{:.8f} {:.8f}".format(x, y) for x, y in points)
    return "POLYGON(({}))".format(body)


def display_text(value, default=""):
    """Convert nullable API values to compact display text."""
    if value is None:
        return default
    if isinstance(value, (list, tuple, set)):
        return ", ".join(display_text(item) for item in value if item is not None)
    return str(value).strip() or default


def period_text(record):
    """Format the map validity period without displaying Python null values."""
    start = display_text(record.get("gaeldendeperiode_gaeldendefra"))
    end = display_text(record.get("gaeldendeperiode_gaeldendetil"))
    if start and end:
        return "{}–{}".format(start, end)
    if start:
        return "Fra {}".format(start)
    if end:
        return "Til {}".format(end)
    return ""


def build_site_search_url(parameters):
    """The new archive reads repeatable filters using URLSearchParams.getAll."""
    clean = {}
    for key, value in parameters.items():
        if key not in {"limit", "offset", "sort", "direction", "kortgruppe",
                       "kortvaerk", "titel", "fritekstsoegning", "geometri",
                       "kortomraade", "udsnit"} or value in (None, "", []):
            continue
        clean[key] = value
    if not clean:
        return SITE_SEARCH_URL
    return "{}?{}".format(SITE_SEARCH_URL, urlencode(clean, doseq=True))


def record_url(identifier):
    value = display_text(identifier)
    if not value or value in (".", "..") or any(c in value for c in "/\\"):
        return ""
    return SITE_SEARCH_URL + "/" + quote(value, safe="")


def media_url(media):
    if not isinstance(media, dict):
        return ""
    key = display_text(media.get("key")).lstrip("/")
    if not key or "\\" in key or any(p in (".", "..", "") for p in key.split("/")):
        return ""
    return DOWNLOAD_BASE + quote(key, safe="/")


def widths_for(width):
    # The website keeps at least 1,000 px between a preset and the original.
    return list(range(1000, min(15000, int(width or 0) - 999), 1000))
