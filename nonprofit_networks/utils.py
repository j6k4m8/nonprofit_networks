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


def normalize_ein(ein: str | int) -> str:
    """
    Normalize an EIN to a 9-digit string with leading zeros and no hyphen.

    EINs show up as ints (ProPublica API), hyphenated strings, and strings with
    their leading zeros stripped. Use this everywhere an EIN is compared or
    used as a key so that all of these refer to the same organization.
    """
    digits = str(ein).strip().replace("-", "")
    if not digits.isdigit() or len(digits) > 9:
        raise ValueError(f"Invalid EIN: {ein!r}")
    return digits.zfill(9)


__all__ = ["deep_dict_access", "normalize_ein"]
