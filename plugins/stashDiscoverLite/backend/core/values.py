"""Small readers for the values payloads and settings hand over.

The ops ask the same questions of their input — is this switch on, is this
number usable, how far may it go — and a copy of each answer had grown in
every module that needed one. These are the shared ones; a caller keeps the
default it wants and these only parse.
"""

# The spellings a boolean setting or argument may arrive in.
TRUTHY = ("true", "1", "yes", "on")


def truthy(value):
    """A boolean however the input spelled it; an absent value is false."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in TRUTHY


def positive_int(value, default):
    """`value` as a positive integer, or `default` when it is not one."""
    try:
        number = int(str(value or "").strip())
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def clamp_int(value, low, high, fallback):
    """`value` as an integer bounded by `low`..`high`, else `fallback`."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, number))
