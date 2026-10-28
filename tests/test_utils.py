import pytest

from nonprofit_networks.utils import normalize_ein


@pytest.mark.parametrize(
    "ein",
    ["042103580", "04-2103580", "42103580", 42103580, " 042103580 "],
)
def test_normalize_ein_pads_and_strips(ein):
    assert normalize_ein(ein) == "042103580"


@pytest.mark.parametrize("ein", [None, "", "abc", "1234567890", "12-34-567x"])
def test_normalize_ein_rejects_invalid(ein):
    with pytest.raises(ValueError):
        normalize_ein(ein)
