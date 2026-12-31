from decimal import Decimal

import numpy as np
import pytest

from nonprofit_networks.utils import normalize_ein


@pytest.mark.parametrize(
    "ein",
    [
        "042103580",
        "04-2103580",
        "42103580",
        "4-2103580",
        42103580,
        np.int64(42103580),
        " 042103580 ",
        "042103580\n",
    ],
)
def test_normalize_ein_pads_and_strips(ein):
    assert normalize_ein(ein) == "042103580"


def test_normalize_ein_keeps_two_leading_zeros():
    assert normalize_ein("000883682") == "000883682"


@pytest.mark.parametrize(
    "ein",
    [
        None,
        "",
        "abc",
        "N/A",
        "1234567890",
        "12-34-567x",
        # Too short to be an EIN that lost its leading zero
        "0",
        "7",
        7,
        "12-3",
        "2103580",
        2103580,
        # A hyphen anywhere but after the prefix
        "042-103580",
        "0421035-80",
        "42-103580",
        "-42103580",
        "042103580-",
        "04--2103580",
        "04 2103580",
        "04–2103580",
        # Negative numbers, floats and other types
        -42103580,
        42103580.0,
        float("nan"),
        Decimal(42103580),
        True,
        b"042103580",
        # Digits, but not ASCII ones
        "٠٦١٧٤١١٦٢",
        "０４２１０３５８０",
        "²³",
    ],
)
def test_normalize_ein_rejects_invalid(ein):
    with pytest.raises(ValueError, match="Invalid EIN"):
        normalize_ein(ein)


@pytest.mark.parametrize(
    "ein", ["000000000", "00000000", "00-0000000", "999999999", 999999999, "111111111"]
)
def test_normalize_ein_rejects_placeholders(ein):
    with pytest.raises(ValueError, match="Placeholder EIN"):
        normalize_ein(ein)
