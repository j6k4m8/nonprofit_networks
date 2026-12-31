import numbers
import re


def deep_dict_access(data: dict, key: str, default=None, raise_keyerror=False):
    """
    Access a nested dictionary using a dot-separated key.
    """
    keys = key.split(".")
    for k in keys:
        try:
            data = data[k]
        except KeyError:
            if raise_keyerror:
                raise KeyError(f"Key '{k}' not found in the dictionary.")
            return default
    return data


# Eight digits is an EIN that lost its leading zero by being read as a number
_EIN = re.compile(r"[0-9]{8,9}|[0-9]{1,2}-[0-9]{7}")


def normalize_ein(ein: str | int) -> str:
    """
    Normalize an EIN to a 9-digit string with leading zeros and no hyphen.

    EINs show up as ints (ProPublica API), hyphenated strings, and strings with
    their leading zero stripped. Use this everywhere an EIN is compared or
    used as a key so that all of these refer to the same organization.

    Raises ValueError for anything else, including the placeholders filers use
    for "no EIN" (000000000, 999999999): padding or passing those would make
    one organization out of many.
    """
    match = None
    if isinstance(ein, (str, numbers.Integral)):
        match = _EIN.fullmatch(str(ein).strip())
    if not match:
        raise ValueError(f"Invalid EIN: {ein!r}")
    digits = match[0].replace("-", "").zfill(9)
    if len(set(digits)) == 1:
        raise ValueError(f"Placeholder EIN: {ein!r}")
    return digits


__all__ = ["deep_dict_access", "normalize_ein"]
