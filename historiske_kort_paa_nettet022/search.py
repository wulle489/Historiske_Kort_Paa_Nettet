"""Local filters and ordering for archive search results; no Qt dependencies."""
import re

from .utils import display_text


def year(value):
    match = re.search(r"(?<!\d)([1-9]\d{2,3})(?!\d)", display_text(value))
    return int(match.group(1)) if match else None


def years(record):
    start = year(record.get("gaeldendeperiode_gaeldendefra"))
    end = year(record.get("gaeldendeperiode_gaeldendetil"))
    if start and end and start > end:
        return end, start
    return start, end


def denominators(raw):
    """Parse 4000, 1:4.000, 1 : 4 000, 1/4000 or a list of scales."""
    if isinstance(raw, (list, tuple)):
        return [n for s in raw for n in denominators(s)]
    if isinstance(raw, float) and raw.is_integer():
        raw = int(raw)
    value = display_text(raw)
    numbers = re.findall(r"(?<!\d)1\s*[:/]\s*(\d+(?:[.,\s]\d{3})*)", value)
    if not numbers and re.fullmatch(r"\d+(?:[.,\s]\d{3})*", value):
        numbers = [value]
    return [int(n) for n in (re.sub(r"\D", "", s) for s in numbers)
            if len(n) <= 12 and int(n) > 0]


def matches(record, filters):
    lo, hi = filters["from"], filters["to"]
    if lo or hi:
        start, end = years(record)
        if not (start or end):
            return False
        # A missing endpoint is an open bound, as in "Fra ..." / "Til ...".
        if (lo and end and end < lo) or (hi and start and start > hi):
            return False
    scale = filters["scale"]
    if scale:
        values = denominators(record.get("maalestok"))
        if not values:
            return False
        mode = filters["mode"]
        if mode == "exact":
            return scale in values
        # The larger scale has the smaller denominator.
        return min(values) <= scale if mode == "larger" else max(values) >= scale
    return True


def sort_value(record, column):
    if column == 3:
        start, end = years(record)
        return (start or end, end or start) if start or end else None
    if column == 4:
        return min(denominators(record.get("maalestok")), default=None)
    name = ("titel", "kortgruppe", "kortvaerk", "", "", "kortbladnummer")[column]
    text = display_text(record.get(name)).casefold()
    if not text:
        return None
    text = text.translate(str.maketrans("æøå", "{|}"))
    return tuple(int(p) if p.isdecimal() and len(p) < 16 else p
                 for p in re.split(r"(\d{1,15})", text))


def ordered(records, column, descending):
    known, unknown = [], []
    for record in records:
        key = sort_value(record, column)
        if key is None:
            unknown.append(record)
        else:
            known.append((key, record))
    known.sort(key=lambda pair: pair[0], reverse=descending)
    return [row for _, row in known] + unknown
