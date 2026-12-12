"""The performer filter dialog's criteria, evaluated over aggregated rows.

The scene list applies its criteria as SQL over the catalog
(`backend/store/criteria.py`); a performer list is assembled in Python first
(it aggregates, links and names the rows), so its criteria are evaluated here,
on the same row dicts. The request is still Stash's shape — one entry per
criterion, keyed by type, with a `modifier` and a `value` (plus `value2` for a
range) — so the dialog's codec has one contract on both surfaces.

Only the criteria a performer row actually holds are here: name, country,
birth date and the catalog's work count. The gender bucket and the library
switch travel beside the request (the toolbar and the dialog share their
state), not in this payload.
"""

import datetime
import re


def _text(value, entry):
    modifier = str(entry.get("modifier") or "EQUALS").upper()
    target = "" if entry.get("value") is None else str(entry.get("value"))
    text = str(value or "")

    if modifier == "IS_NULL":
        return text == ""
    if modifier == "NOT_NULL":
        return text != ""

    if modifier == "EQUALS":
        return text == target
    if modifier == "NOT_EQUALS":
        return text != target
    if modifier == "INCLUDES":
        return target.casefold() in text.casefold()
    if modifier == "EXCLUDES":
        return target.casefold() not in text.casefold()
    if modifier in ("MATCHES_REGEX", "NOT_MATCHES_REGEX"):
        try:
            matched = re.search(target, text) is not None
        except re.error:
            # An unusable pattern is not a filter; let the row through rather
            # than emptying the list on a typo.
            return True
        return matched if modifier == "MATCHES_REGEX" else not matched
    return True


def _date(value, entry):
    modifier = str(entry.get("modifier") or "EQUALS").upper()
    text = str(value or "")
    target = str(entry.get("value") or "").strip()
    target2 = str(entry.get("value2") or "").strip()

    if modifier == "IS_NULL":
        return text == ""
    if modifier == "NOT_NULL":
        return text != ""

    if modifier in ("EQUALS", "NOT_EQUALS", "GREATER_THAN", "LESS_THAN"):
        # `YYYY-MM-DD` sorts as text, which is the comparison Stash's own
        # date criterion makes too.
        if not text or not target:
            # A row with no date is not "equal" to a date; NOT_EQUALS keeps it,
            # the way SQL's NULL rules do.
            return modifier == "NOT_EQUALS"
        if modifier == "EQUALS":
            return text == target
        if modifier == "NOT_EQUALS":
            return text != target
        if modifier == "GREATER_THAN":
            return text > target
        return text < target
    if modifier in ("BETWEEN", "NOT_BETWEEN"):
        if not text or not target or not target2:
            return modifier == "NOT_BETWEEN"
        inside = target <= text <= target2
        return inside if modifier == "BETWEEN" else not inside
    return True


def _year_date(value, entry):
    """A date criterion over a year-precision value (career start/end).

    stash-box gives these as years while native Stash stores a fuzzy date.
    The comparison is on the year the criterion names, which is the precision
    the source can answer; a missing year is null, as the native criterion's
    IS_NULL/NOT_NULL expect.
    """
    modifier = str(entry.get("modifier") or "EQUALS").upper()
    if modifier == "IS_NULL":
        return value in (None, "")
    if modifier == "NOT_NULL":
        return value not in (None, "")
    year = _year_of_value(value)
    target = _year_of_value(entry.get("value"))
    target2 = _year_of_value(entry.get("value2"))
    if year is None or target is None:
        return modifier == "NOT_EQUALS"
    if modifier == "EQUALS":
        return year == target
    if modifier == "NOT_EQUALS":
        return year != target
    if modifier == "GREATER_THAN":
        return year > target
    if modifier == "LESS_THAN":
        return year < target
    if modifier in ("BETWEEN", "NOT_BETWEEN"):
        if target2 is None:
            return modifier == "NOT_BETWEEN"
        inside = target <= year <= target2
        return inside if modifier == "BETWEEN" else not inside
    return True


def _year_of_value(value):
    """The first four digits of a year or fuzzy date, or None."""
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else None
    text = str(value or "").strip()
    if len(text) >= 4 and text[:4].isdigit():
        return int(text[:4])
    return None


def _number(value, entry):
    modifier = str(entry.get("modifier") or "EQUALS").upper()
    if modifier == "IS_NULL":
        return value in (None, "")
    if modifier == "NOT_NULL":
        return value not in (None, "")
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        return True
    try:
        target = float(entry.get("value") or 0)
    except (TypeError, ValueError):
        return True
    try:
        target2 = float(entry.get("value2") or 0)
    except (TypeError, ValueError):
        target2 = 0.0

    if modifier == "EQUALS":
        return number == target
    if modifier == "NOT_EQUALS":
        return number != target
    if modifier == "GREATER_THAN":
        return number > target
    if modifier == "LESS_THAN":
        return number < target
    if modifier in ("BETWEEN", "NOT_BETWEEN"):
        inside = target <= number <= target2
        return inside if modifier == "BETWEEN" else not inside
    return True


def filter_rows(rows, criteria, works=None):
    """The rows that satisfy every criterion, in their existing order.

    `works` maps a performer id to the number of catalog scenes carrying it;
    it is only consulted when a `scene_count` criterion is present.
    """
    if not isinstance(criteria, dict):
        return rows
    works = works or {}

    checks = []
    for name, entry in criteria.items():
        if not isinstance(entry, dict):
            continue
        if name in ("name", "country"):
            checks.append(
                lambda row, n=name, e=entry: _text(row.get(n), e)
            )
        elif name == "birthdate":
            checks.append(lambda row, e=entry: _date(row.get("birth_date"), e))
        elif name in (
            "disambiguation",
            "ethnicity",
            "hair_color",
            "eye_color",
            "measurements",
            "fake_tits",
            "tattoos",
            "piercings",
        ):
            checks.append(
                lambda row, n=name, e=entry: _text(row.get(n), e)
            )
        elif name in ("height_cm", "death_year"):
            checks.append(
                lambda row, n=name, e=entry: _number(row.get(n), e)
            )
        elif name in ("career_start", "career_end"):
            checks.append(
                lambda row, n=name, e=entry: _year_date(row.get(n), e)
            )
        elif name == "death_date":
            checks.append(lambda row, e=entry: _date(row.get("death_date"), e))
        elif name == "scene_count":
            checks.append(
                lambda row, e=entry: _number(works.get(row.get("id"), 0), e)
            )
        elif name == "gender":
            checks.append(lambda row, e=entry: _choice(row.get("gender"), e))
        elif name == "aliases":
            checks.append(lambda row, e=entry: _alias(row.get("aliases"), e))
        elif name in ("birth_year", "age"):
            checks.append(
                lambda row, n=name, e=entry: _number(
                    _year_of(row.get("birth_date"))
                    if n == "birth_year"
                    else _age_of(row.get("birth_date")),
                    e,
                )
            )
        elif name in ("favorite", "filter_favorites"):
            checks.append(lambda row, e=entry: _favorite(row, e))
        elif name == "stash_id":
            checks.append(lambda row, e=entry: _text(row.get("id"), e))
        elif name == "status":
            checks.append(lambda row, e=entry: _status(row, e))
        elif name == "library":
            checks.append(lambda row, e=entry: _library(row, e))
        # An unknown criterion is one this version cannot answer; ignoring it
        # matches how the scene side treats one written by another version.

    if not checks:
        return rows
    return [row for row in rows if all(check(row) for check in checks)]


def _choice(value, entry):
    """A multi-value criterion: the Stash gender criterion's own shape.

    Stash's filter stores the display strings ("Transgender Female",
    "Non-Binary"), while the catalog stores enum spellings; both normalize to
    the same key here.
    """
    modifier = str(entry.get("modifier") or "INCLUDES").upper()

    def key(item):
        return re.sub(r"[\s-]+", "_", str(item or "").strip().upper())

    text = key(value)
    values = {key(item) for item in (entry.get("value") or []) if str(item).strip()}

    if modifier == "IS_NULL":
        return text == ""
    if modifier == "NOT_NULL":
        return text != ""
    if modifier == "EXCLUDES":
        # "Not these" keeps a row whose value is empty, as Stash's SQL does.
        return not text or text not in values
    return text in values


def _library(row, entry):
    """Whether the library holds the performer.

    The criterion is the set of places to keep: local (the library's own
    records), remote (source-only performers), or both.
    """
    value = entry.get("value")
    in_library = row.get("in_library") is True
    if not isinstance(value, list):
        return True
    values = {
        str(item).strip().lower()
        for item in value
        if str(item or "").strip()
    }
    if values == {"local"}:
        return in_library
    if values == {"remote"}:
        return not in_library
    return True


def _alias(values, entry):
    """A string criterion over the performer's aliases (any one may match)."""
    modifier = str(entry.get("modifier") or "EQUALS").upper()
    aliases = [str(value) for value in (values or []) if str(value or "")]
    target = "" if entry.get("value") is None else str(entry.get("value"))

    if modifier == "IS_NULL":
        return not aliases
    if modifier == "NOT_NULL":
        return bool(aliases)
    if modifier == "EQUALS":
        return any(alias == target for alias in aliases)
    if modifier == "NOT_EQUALS":
        return all(alias != target for alias in aliases)
    if modifier == "INCLUDES":
        return any(target.casefold() in alias.casefold() for alias in aliases)
    if modifier == "EXCLUDES":
        return all(
            target.casefold() not in alias.casefold() for alias in aliases
        )
    if modifier in ("MATCHES_REGEX", "NOT_MATCHES_REGEX"):
        try:
            matched = any(re.search(target, alias) for alias in aliases)
        except re.error:
            return True
        return matched if modifier == "MATCHES_REGEX" else not matched
    return True


def _year_of(value):
    """The birth year as a number, or 0 when the row has no usable date."""
    text = str(value or "")
    if len(text) < 4 or not text[:4].isdigit():
        return 0
    return int(text[:4])


def _age_of(value):
    """Whole years since the birth date, or 0 without one."""
    text = str(value or "")
    try:
        born = datetime.date.fromisoformat(text[:10])
    except ValueError:
        return 0
    today = datetime.date.today()
    return today.year - born.year - (
        (today.month, today.day) < (born.month, born.day)
    )


def _favorite(row, entry):
    """The favourite mark, from Stash's boolean criterion (or a string one)."""
    value = entry.get("value")
    wanted = value is True or str(value).lower() == "true"
    return (row.get("favorite") is True) == wanted


def _status(row, entry):
    """The reader's subscribed/ignored state, from the entity mirror.

    The criterion carries the include-only value list the dialog writes: the
    row passes when its state is one of the values. An empty list is no
    filter.
    """
    state = str(row.get("state") or "").strip().lower()
    raw = entry.get("value")
    values = (
        {str(value).strip().lower() for value in raw if str(value).strip()}
        if isinstance(raw, list)
        else set()
    )
    return not values or state in values
