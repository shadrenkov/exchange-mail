"""Parse English calendar dates and remove a single date range from a search."""

import re
from datetime import date, timedelta

MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
MONTH_NUMBERS = {name.lower(): i for i, name in enumerate(MONTH_NAMES, 1)}
MONTH_NUMBERS.update({name[:3]: i for name, i in list(MONTH_NUMBERS.items())})
_MONTH_PATTERN = "|".join(MONTH_NUMBERS)
_DAY_OFFSETS = {"day before yesterday": -2, "yesterday": -1, "today": 0,
                "tomorrow": 1, "day after tomorrow": 2}
_NUMBER_WORDS = {word: i for i, word in enumerate(
    "one two three four five six seven eight nine ten".split(), 1
)}

_DAY = re.compile(
    rf"\b(?:{'|'.join(_DAY_OFFSETS)}|\d{{4}}-\d{{2}}-\d{{2}}|"
    rf"\d{{1,2}}[./]\d{{1,2}}(?:[./]\d{{2,4}})?|"
    rf"(?:\d{{1,2}} (?:{_MONTH_PATTERN})|(?:{_MONTH_PATTERN}) \d{{1,2}})"
    rf"(?:,? \d{{4}})?)\b", re.I
)
_PERIOD = re.compile(
    rf"\b(?:(?:in|over|during|for) )?(?:the )?(?:"
    rf"(?:last|past) (?P<count>[1-9]\d{{0,2}}|{'|'.join(_NUMBER_WORDS)}) "
    rf"(?P<unit>days?|weeks?|months?)|(?P<which>this|last) (?P<period>week|month))\b",
    re.I,
)
_MONTH = re.compile(rf"\b(?:in|during|for) (?P<month>{_MONTH_PATTERN})(?: (?P<year>\d{{4}}))?\b", re.I)


def parse_day(text: str, today: date) -> date | None:
    """Accept a named day, ISO date, numeric day/month or a date with a month name."""
    match = _DAY.search((text or "").lower())
    if not match:
        return None
    value = match.group()
    if value in _DAY_OFFSETS:
        return today + timedelta(days=_DAY_OFFSETS[value])
    try:
        if "-" in value:
            return date.fromisoformat(value)
        first, second, *year = re.split(r"[, ./]+", value)
        if first in MONTH_NUMBERS:
            first, second = second, first
        month = MONTH_NUMBERS[second] if second in MONTH_NUMBERS else int(second)
        full_year = int(year[0]) if year else today.year
        if year and len(year[0]) == 2:
            full_year += 2000
        return date(full_year, month, int(first))
    except ValueError:
        return None


def _month_range(first: date) -> tuple[date, date]:
    import calendar
    return first, first.replace(day=calendar.monthrange(first.year, first.month)[1])


def extract(text: str, today: date) -> tuple[str, date | None, date | None]:
    """Return the remaining search terms and inclusive bounds, if recognized."""
    text = (text or "").strip()
    if match := _PERIOD.search(text):
        if count := match["count"]:
            number = int(count) if count.isdigit() else _NUMBER_WORDS[count.lower()]
            days = number * {"day": 1, "week": 7, "month": 30}[match["unit"].lower().rstrip("s")]
            start, end = today - timedelta(days=days - 1), today
        elif match["period"].lower() == "week":
            start = today - timedelta(days=today.weekday())
            if match["which"].lower() == "last":
                start -= timedelta(weeks=1)
            end = start + timedelta(days=6)
        else:
            first = today.replace(day=1)
            if match["which"].lower() == "last":
                first = (first - timedelta(days=1)).replace(day=1)
            start, end = _month_range(first)
    elif match := _DAY.search(text):
        start = end = parse_day(match.group(), today)
        if start is None:
            return text, None, None
    elif match := _MONTH.search(text):
        month = MONTH_NUMBERS[match["month"].lower()]
        year = int(match["year"]) if match["year"] else today.year - (month > today.month)
        if not year:
            return text, None, None
        start, end = _month_range(date(year, month, 1))
    else:
        return text, None, None
    before = re.sub(r"\bon $", "", text[:match.start()], flags=re.I)
    return " ".join((before + " " + text[match.end():]).split()), start, end
