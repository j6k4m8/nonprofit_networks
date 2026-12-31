# Offline tests for finding returns in the IRS index and fetching them out of
# the batch zips, against a fake irs.gov (fixtures/irs/fake_site.py).

import json
import os
import random
import re
import sqlite3
import zipfile
import zlib
from datetime import datetime

import httpx
import pytest

from nonprofit_networks import irs, propublica_sdk
from nonprofit_networks.errors import (
    AmbiguousFilingError,
    FilingNotFoundError,
    FilingUnavailableError,
    IndexUnavailableError,
)
from nonprofit_networks.irs import submission_key
from nonprofit_networks.propublica_sdk import ProPublicaClient

from .fixtures.irs.fake_site import FakeIrs, deflate64, deflate64_zip_bytes, return_xml

EIN = "046000001"
JUNE_2024 = "202401539349300101"  # submitted on day 153 of 2024


@pytest.fixture(autouse=True)
def _december_2025(monkeypatch):
    monkeypatch.setattr(propublica_sdk, "_current_year", lambda: 2025)


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(irs.time, "sleep", slept.append)
    return slept


@pytest.fixture
def site():
    """An IRS site with empty indices for 2022 to 2025 and no zips."""
    site = FakeIrs()
    for year in range(2022, 2026):
        site.add_index(year)
    return site


@pytest.fixture
def client(site, tmp_path):
    return ProPublicaClient(cache_directory=str(tmp_path), http_client=site.client())


def name_of(parsed):
    filer = parsed["Return"]["ReturnHeader"]["Filer"]
    return filer["BusinessName"]["BusinessNameLine1Txt"]


def add_return(site, object_id, index_year=2024, batch="2024_TEOS_XML_06A", **header):
    """Put one return in an index and in the batch that index names."""
    header = {"ein": EIN, "period": "2023-12", "form": "990", **header}
    row = (header["ein"], header["period"].replace("-", ""), header["form"], object_id)
    add_returns(site, index_year, [(row, batch, return_xml(name=object_id, **header))])


def add_returns(site, index_year, entries):
    batches = {}
    for row, batch, xml in entries:
        batches.setdefault(batch, {})[f"{batch}/{row[3]}_public.xml"] = xml
    site.add_index(index_year, [(*row, batch) for row, batch, _ in entries])
    for batch, files in batches.items():
        site.add_zip(batch, files)


def entry(object_id, period="2023-12", form="990", batch="2024_TEOS_XML_06A", **header):
    row = (EIN, period.replace("-", ""), form, object_id)
    xml = return_xml(ein=EIN, period=period, form=form, name=object_id, **header)
    return row, batch, xml


# --- Which return is chosen


def test_submission_key_ignores_the_fifth_digit():
    november_14, november_17 = "202413199349316041", "202403229349300510"
    assert submission_key(november_14) == (2024, 319)
    assert submission_key(november_17) == (2024, 322)
    assert max([november_14, november_17], key=submission_key) == november_17
    assert max([november_14, november_17]) == november_14


@pytest.mark.parametrize("bad", ["", "2024", "20240153934930010X", None, "2" * 19])
def test_submission_key_rejects_what_is_not_an_object_id(bad):
    with pytest.raises(ValueError, match="object ID"):
        submission_key(bad)


@pytest.mark.parametrize("month", [None, 12, "12"])
@pytest.mark.parametrize("year", [2023, "2023"])
def test_year_is_the_year_the_period_ends(site, client, year, month):
    add_returns(
        site,
        2024,
        [
            entry(JUNE_2024, period="2023-12"),
            entry("202401549349300102", period="2022-12"),
            entry("202401559349300103", period="2024-03"),
        ],
    )
    parsed = client.get_full_filing(EIN, year, month, as_json=True)
    assert name_of(parsed) == JUNE_2024


@pytest.mark.parametrize("index_year", [2023, 2024, 2025])
def test_every_index_from_the_period_year_on_is_searched(site, client, index_year):
    object_id = f"{index_year}03009349300101"
    batch = f"{index_year}_TEOS_XML_11A"
    add_return(site, object_id, index_year=index_year, batch=batch)
    assert name_of(client.get_full_filing(EIN, 2023, 12, as_json=True)) == object_id


def test_amendment_in_a_later_index_replaces_the_original(site, client):
    add_return(site, JUNE_2024)
    amended = "202500109349300101"
    add_return(site, amended, index_year=2025, batch="2025_TEOS_XML_01A")
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == amended


@pytest.mark.parametrize("reverse", [False, True])
def test_latest_submission_wins_where_text_order_is_wrong(site, client, reverse):
    earlier, later = "202413199349316041", "202403229349300510"
    entries = [entry(earlier), entry(later)]
    add_returns(site, 2024, entries[::-1] if reverse else entries)
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == later
    assert list(client.find_filings(EIN, 2023).OBJECT_ID) == [earlier, later]


@pytest.mark.parametrize("reverse", [False, True])
def test_same_day_copies_are_compared_by_timestamp(site, client, reverse):
    # In UTC the first is 23:00 and the second 01:00 the next day
    earlier = entry("202423199349311657", ts="2024-11-14T18:00:00-05:00")
    later = entry("202413199349303063", ts="2024-11-14T17:00:00-08:00")
    entries = [earlier, later]
    add_returns(site, 2024, entries[::-1] if reverse else entries)
    parsed = client.get_full_filing(EIN, 2023, as_json=True)
    assert name_of(parsed) == "202413199349303063"


def test_same_day_copies_without_a_timestamp_are_ambiguous(site, client):
    first, second = "202423199349311657", "202433199349303063"
    add_returns(site, 2024, [entry(first), entry(second, ts=None)])
    with pytest.raises(AmbiguousFilingError, match=f"{first}, {second}"):
        client.get_full_filing(EIN, 2023)


@pytest.mark.parametrize("order", [1, -1])
def test_990t_is_not_returned_in_place_of_the_990(site, client, order):
    form_990, form_990t = JUNE_2024, "202403009339300102"  # the 990-T is later
    entries = [entry(form_990), entry(form_990t, form="990T")]
    add_returns(site, 2024, entries[::order])
    assert name_of(client.get_full_filing(EIN, 2023, 12, as_json=True)) == form_990
    for types in ("990T", ["990T"]):
        parsed = client.get_full_filing(EIN, 2023, as_json=True, return_types=types)
        assert name_of(parsed) == form_990t


def test_only_a_990t_is_not_found_and_the_message_says_so(site, client):
    add_return(site, JUNE_2024, form="990T")
    with pytest.raises(FilingNotFoundError, match=r"2023-12 \(Form 990T\)"):
        client.get_full_filing(EIN, 2023)


@pytest.mark.parametrize("types", ["990X", (), ("990", "991")])
def test_unknown_return_types_are_rejected(client, types):
    with pytest.raises(ValueError, match="return_types"):
        client.get_full_filing(EIN, 2023, return_types=types)


def test_several_periods_in_one_year_are_ambiguous_without_month(site, client):
    june, december = JUNE_2024, "202402009349300102"
    entries = [entry(june, period="2023-06"), entry(december, period="2023-12")]
    add_returns(site, 2024, entries)
    with pytest.raises(AmbiguousFilingError, match="2023-06, 2023-12"):
        client.get_full_filing(EIN, 2023)
    assert name_of(client.get_full_filing(EIN, 2023, 6, as_json=True)) == june


@pytest.mark.parametrize("year, month", [(2023, 13), (2023, 0), (2023, "13"), (23, 1)])
def test_impossible_period_raises_value_error(site, client, year, month):
    with pytest.raises(ValueError, match="must be") as raised:
        client.get_full_filing(EIN, year, month)
    assert not isinstance(raised.value, FilingNotFoundError)
    assert site.requests == []


def test_not_found_names_what_is_listed_and_the_snapshots(site, client, tmp_path):
    add_return(site, JUNE_2024, period="2022-06")
    client.download_irs_indices([2022, 2023, 2024, 2025])
    day = datetime(2025, 3, 9, 12).timestamp()
    os.utime(tmp_path / "irs_indices" / "index_2024.csv", (day, day))

    with pytest.raises(FilingNotFoundError) as raised:
        client.get_full_filing(EIN, 2022, 12)

    message = str(raised.value)
    assert "990 / 990EZ / 990PF" in message and "ending in 2022-12" in message
    assert "2022-06 (Form 990)" in message
    assert "2024 (downloaded 2025-03-09)" in message
    assert "download_irs_indices([2025], refresh=True)" in message
    assert client.index_snapshots()[2024].date().isoformat() == "2025-03-09"


def test_not_found_for_an_unknown_ein(client):
    with pytest.raises(FilingNotFoundError, match="no return at all"):
        client.get_full_filing("131624100", 2023)


def test_an_unpublished_current_year_is_skipped_and_asked_for_once(site, client):
    del site.files["/2025/index_2025.csv"]
    add_return(site, JUNE_2024)
    client.get_full_filing(EIN, 2023, as_json=True)
    with pytest.raises(FilingNotFoundError, match="not published: 2025"):
        client.get_full_filing("131624100", 2023)
    assert site.paths().count("/2025/index_2025.csv") == 1


def test_a_missing_past_year_is_not_silent(site, client):
    del site.files["/2023/index_2023.csv"]
    with pytest.warns(UserWarning, match="no longer serves an index for 2023"):
        client.download_irs_indices([2023])


@pytest.mark.parametrize("ein", [EIN, "04-6000001", 46000001])
def test_leading_zero_ein(site, client, ein):
    add_return(site, JUNE_2024)
    assert name_of(client.get_full_filing(ein, 2023, as_json=True)) == JUNE_2024


def test_find_filings_lists_every_year_oldest_submission_first(site, client):
    for year in range(2017, 2022):
        site.add_index(year)
    # Text order would put the 2024 return of day 100 after the one of day 300
    late, early = "202403009349300101", "202431009349300102"
    site.add_index(2018, [(EIN, 201712, "990EO", "201801009349300103")])
    site.add_index(
        2024,
        [
            (EIN, 202312, "990", late, "2024_TEOS_XML_10A"),
            (EIN, 202212, "990PF", early, "2024_TEOS_XML_04A"),
            (EIN, 202312, "990T", "202402009339300104", "2024_TEOS_XML_07A"),
            ("131624100", 202312, "990", "202402009349300105", "2024_TEOS_XML_07A"),
        ],
    )
    found = client.find_filings(EIN)
    assert list(found.OBJECT_ID) == ["201801009349300103", early, late]
    assert list(found.INDEX_YEAR) == [2018, 2024, 2024]
    assert list(found.RETURN_TYPE) == ["990EZ", "990PF", "990"]
    assert list(client.find_filings(EIN, 2023, return_types=None).RETURN_TYPE) == [
        "990T",
        "990",
    ]
    assert client.find_filings("133238657").empty


@pytest.mark.parametrize(
    "old, new", [("990O", "990"), ("990EO", "990EZ"), ("990PR", "990PF")]
)
def test_form_codes_of_the_old_indices(site, client, old, new):
    for year in range(2019, 2022):
        site.add_index(year)
    object_id = "202001009349300101"
    site.add_index(2020, [(EIN, 201912, old, object_id)])
    xml = return_xml(period="2019-12", form=new, name=object_id)
    site.add_zip("download990xml_2020_1", {f"{object_id}_public.xml": xml})
    parsed = client.get_full_filing(EIN, 2019, as_json=True, return_types=new)
    assert name_of(parsed) == object_id


# --- Fetching one return out of the zips


def test_only_the_bytes_of_one_return_are_fetched(site, client):
    padding = random.Random(0).randbytes(3_000_000)
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A")])
    site.add_zip(
        "2024_TEOS_XML_06A",
        {
            "2024_TEOS_XML_06A/202401539349300100_public.xml": padding,
            f"2024_TEOS_XML_06A/{JUNE_2024}_public.xml": return_xml(name=JUNE_2024),
        },
    )
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == JUNE_2024
    gets = [r for r in site.requests if r.method == "GET" and "zip" in r.url.path]
    spans = [re.fullmatch(r"bytes=(\d+)-(\d+)", r.headers["range"]) for r in gets]
    assert sum(int(s[2]) - int(s[1]) + 1 for s in spans) < 200_000


def test_directory_and_return_are_cached_on_disk(site, client, tmp_path):
    second = "202401549349300102"
    entries = [entry(JUNE_2024), entry(second, period="2022-12")]
    add_returns(site, 2024, entries)
    client.download_irs_indices([2022, 2023, 2024, 2025])
    client.get_full_filing(EIN, 2023, as_json=True)
    assert (tmp_path / "irs_returns" / f"{JUNE_2024}.xml").exists()

    later = ProPublicaClient(cache_directory=str(tmp_path), http_client=site.client())
    site.requests.clear()
    later.get_full_filing(EIN, 2023, as_json=True)
    assert site.requests == []
    later.get_full_filing(EIN, 2022, as_json=True)
    assert site.paths() == ["/2024/2024_TEOS_XML_06A.zip"]


@pytest.mark.parametrize("named", ["2024_TEOS_XML_05A", "2024_TEOS_XML_05a"])
def test_return_in_another_batch_than_the_index_names(site, client, named):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, named)])
    site.add_zip("2024_TEOS_XML_05A", {"202401539349300999_public.xml": b"<x/>"})
    site.add_zip("2024_TEOS_XML_05B", {f"{JUNE_2024}_public.xml": return_xml()})
    site.add_zip("2024_TEOS_XML_06A", {"202401539349300998_public.xml": b"<x/>"})
    client.get_full_filing(EIN, 2023, as_json=True)
    assert "/2024/2024_TEOS_XML_06A.zip" not in site.paths("GET")


def test_named_batch_that_does_not_exist(site, client):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_99Z")])
    site.add_zip("2024_TEOS_XML_09A", {f"{JUNE_2024}_public.xml": return_xml()})
    client.get_full_filing(EIN, 2023, as_json=True)


def test_index_without_batch_column(site, client):
    object_id = "202301539349300101"
    site.add_index(2023, [(EIN, 202212, "990", object_id)])
    assert b"XML_BATCH_ID" not in site.files["/2023/index_2023.csv"]
    site.add_zip("2023_TEOS_XML_01A", {"202300109349300999_public.xml": b"<x/>"})
    site.add_zip(
        "2023_TEOS_XML_07A", {f"{object_id}_public.xml": return_xml(period="2022-12")}
    )
    client.get_full_filing(EIN, 2022, 12, as_json=True)
    assert "/2023/2023_TEOS_XML_01A.zip" not in site.paths("GET")


def test_zip_only_the_downloads_page_knows(site, client):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "")])
    site.add_zip("2024_TEOS_XML_SPECIAL", {f"{JUNE_2024}_public.xml": return_xml()})
    site.linked = ["/2024/2024_TEOS_XML_SPECIAL.zip"]
    client.get_full_filing(EIN, 2023, as_json=True)


def test_before_2021_the_return_may_be_in_the_previous_years_zips(site, client):
    for year in range(2017, 2022):
        site.add_index(year)
    object_id = "201703209349201500"
    site.add_index(2018, [(EIN, 201612, "990", object_id)])
    site.add_zip("download990xml_2018_1", {"201800109349300999_public.xml": b"<x/>"})
    site.add_zip("download990xml_2017_1", {"201700109349300999_public.xml": b"<x/>"})
    site.add_zip(
        "download990xml_2017_2",
        {f"{object_id}_public.xml": return_xml(period="2016-12")},
    )
    client.get_full_filing(EIN, 2016, as_json=True)


def test_deflate64_batch(site, client):
    # A run longer than 258 bytes is where the two formats differ
    run = b"a" * 100_000
    content = return_xml().replace(
        b"<ReturnData/>", b"<ReturnData>%s</ReturnData>" % run
    )
    assert zlib.decompress(deflate64(content), -zlib.MAX_WBITS) != content
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A")])
    site.add_zip(
        "2024_TEOS_XML_06A", deflate64_zip_bytes(f"{JUNE_2024}_public.xml", content)
    )
    parsed = client.get_full_filing(EIN, 2023, as_json=True)
    assert parsed["Return"]["ReturnData"] == run.decode()


def test_corrupt_member_is_not_returned(site, client):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A")])
    files = {f"{JUNE_2024}_public.xml": return_xml(name="GOOD NAME")}
    site.add_zip("2024_TEOS_XML_06A", files, zipfile.ZIP_STORED)
    path = "/2024/2024_TEOS_XML_06A.zip"
    site.files[path] = site.files[path].replace(b"GOOD NAME", b"EVIL NAME")
    with pytest.raises(FilingUnavailableError, match="CRC"):
        client.get_full_filing(EIN, 2023)


def test_unavailable_return_names_the_object_id_and_what_was_tried(site, client):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_05A")])
    site.add_zip("2024_TEOS_XML_05A", {"202401539349300999_public.xml": b"<x/>"})
    site.add_zip("2024_TEOS_XML_12A", {"202401539349300998_public.xml": b"<x/>"})
    with pytest.raises(FilingUnavailableError) as raised:
        client.get_full_filing(EIN, 2023)
    for text in (JUNE_2024, "2024_TEOS_XML_05A.zip", "2024_TEOS_XML_12A.zip"):
        assert text in str(raised.value)


def test_unavailable_amendment_does_not_fall_back_to_the_original(site, client):
    site.add_index(
        2024,
        [
            (EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A"),
            (EIN, 202312, "990", "202403009349300102", "2024_TEOS_XML_11A"),
        ],
    )
    site.add_zip("2024_TEOS_XML_06A", {f"{JUNE_2024}_public.xml": return_xml()})
    with pytest.raises(FilingUnavailableError, match="202403009349300102"):
        client.get_full_filing(EIN, 2023)


@pytest.mark.parametrize(
    "trouble", [403, 408, 429, 500, 502, 503, 504, httpx.ReadTimeout("slow")]
)
def test_passing_trouble_is_retried_with_backoff(site, client, sleeps, trouble):
    add_return(site, JUNE_2024)
    site.trouble["/2024/2024_TEOS_XML_06A.zip"] = [trouble, trouble]
    client.get_full_filing(EIN, 2023, as_json=True)
    assert sleeps == [1, 2]


def test_lasting_trouble_is_unavailable_and_can_be_asked_again(site, client, sleeps):
    add_return(site, JUNE_2024)
    site.trouble["/2024/2024_TEOS_XML_06A.zip"] = [503] * irs.ATTEMPTS
    with pytest.raises(FilingUnavailableError, match="HTTP 503") as raised:
        client.get_full_filing(EIN, 2023)
    assert not isinstance(raised.value, ValueError)
    assert len(sleeps) == irs.ATTEMPTS - 1
    client.get_full_filing(EIN, 2023, as_json=True)


def test_a_server_that_ignores_the_range_is_not_read(site, client, sleeps):
    class Unreadable(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("read the body of a whole batch")

    add_return(site, JUNE_2024)
    serve = site.handle_request

    def ignore_range(request):
        if request.method == "GET" and request.url.path.endswith(".zip"):
            return httpx.Response(200, stream=Unreadable())
        return serve(request)

    site.handle_request = ignore_range
    with pytest.raises(FilingUnavailableError, match="instead of a byte range"):
        client.get_full_filing(EIN, 2023)


@pytest.mark.parametrize("same_size", [False, True])
def test_reissued_zip_is_noticed(site, client, tmp_path, same_size):
    """A saved directory points at the wrong bytes once the IRS replaces a zip."""
    second = "202401549349300102"
    entries = [entry(JUNE_2024), entry(second, period="2022-12")]
    add_returns(site, 2024, entries)
    client.get_full_filing(EIN, 2023, as_json=True)
    files = {f"{e[0][3]}_public.xml": e[2] for e in reversed(entries)}
    if same_size:
        files = {f"2024_TEOS_XML_06A/{name}": xml for name, xml in files.items()}
    else:
        files["202401539349300999_public.xml"] = b"<x/>"
    before = len(site.files["/2024/2024_TEOS_XML_06A.zip"])
    site.add_zip("2024_TEOS_XML_06A", files)
    assert (len(site.files["/2024/2024_TEOS_XML_06A.zip"]) == before) is same_size
    assert name_of(client.get_full_filing(EIN, 2022, as_json=True)) == second


def test_return_added_to_a_zip_after_its_directory_was_saved(site, tmp_path):
    add_return(site, JUNE_2024)
    cache = str(tmp_path)
    first = ProPublicaClient(cache, http_client=site.client())
    first.get_full_filing(EIN, 2023, as_json=True)
    new = "202401549349300102"
    add_returns(site, 2024, [entry(JUNE_2024), entry(new, period="2022-12")])
    client = ProPublicaClient(cache, http_client=site.client())
    client.download_irs_indices([2024], refresh=True)
    assert name_of(client.get_full_filing(EIN, 2022, as_json=True)) == new


def test_unreadable_directory_cache_is_rebuilt(site, client, tmp_path):
    entries = [entry(JUNE_2024), entry("202401549349300102", period="2022-12")]
    add_returns(site, 2024, entries)
    client.get_full_filing(EIN, 2023, as_json=True)
    (saved,) = (tmp_path / "irs_zip_directories").rglob("*.sqlite")
    saved.write_bytes(b"not a database, and long enough to be looked at as one")
    client.get_full_filing(EIN, 2022, as_json=True)
    assert sqlite3.connect(saved).execute(
        "SELECT count(*) FROM members"
    ).fetchone() == (2,)


@pytest.mark.parametrize(
    "poison",
    [
        b"",
        return_xml()[:120],
        b"<Error><Code>AccessDenied</Code></Error>",
        b"<html><body>Sorry</body></html>",
        b"<Return>nothing here</Return>",
        return_xml(ein="131624100"),
        return_xml(period="2022-12"),
        return_xml(form="990T"),
    ],
)
def test_poisoned_cache_file_is_fetched_again(site, client, tmp_path, poison):
    add_return(site, JUNE_2024)
    path = tmp_path / "irs_returns" / f"{JUNE_2024}.xml"
    path.parent.mkdir()
    path.write_bytes(poison)
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == JUNE_2024
    assert JUNE_2024.encode() in path.read_bytes()


@pytest.mark.parametrize("content", [b"<Error/>", return_xml(ein="131624100")])
def test_wrong_file_in_the_zip_is_neither_returned_nor_cached(
    site, client, tmp_path, content
):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A")])
    site.add_zip("2024_TEOS_XML_06A", {f"{JUNE_2024}_public.xml": content})
    with pytest.raises(FilingUnavailableError, match=JUNE_2024):
        client.get_full_filing(EIN, 2023)
    assert not (tmp_path / "irs_returns").exists()


def test_member_name_is_never_used_as_a_path(site, client, tmp_path):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A")])
    site.add_zip("2024_TEOS_XML_06A", {f"../../{JUNE_2024}_evil.xml": return_xml()})
    client.get_full_filing(EIN, 2023, as_json=True)
    saved = tmp_path / "irs_returns" / f"{JUNE_2024}.xml"
    assert list(tmp_path.rglob("*.xml")) == [saved]
    assert not list(tmp_path.parent.rglob("*_evil.xml"))


@pytest.mark.parametrize("batch", ["../../evil", "2024/x", "x?y"])
def test_odd_batch_id_is_ignored(site, client, batch):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, batch)])
    site.add_zip("2024_TEOS_XML_06A", {f"{JUNE_2024}_public.xml": return_xml()})
    client.get_full_filing(EIN, 2023, as_json=True)
    assert not any("evil" in path or "x" == path[-1] for path in site.paths())


# --- One submission by its object ID


def test_get_filing_by_object_id(site, client):
    superseded, latest = JUNE_2024, "202403009349300102"
    add_returns(site, 2024, [entry(superseded), entry(latest)])
    parsed = client.get_filing_by_object_id(superseded, as_json=True)
    assert name_of(parsed) == superseded


def test_get_filing_by_object_id_with_its_location_needs_no_index(site, client):
    add_return(site, JUNE_2024)
    parsed = client.get_filing_by_object_id(
        JUNE_2024, as_json=True, index_year=2024, batch_id="2024_TEOS_XML_06A"
    )
    assert name_of(parsed) == JUNE_2024
    assert not any(path.endswith(".csv") for path in site.paths())


def test_get_filing_by_unknown_object_id(client):
    with pytest.raises(FilingNotFoundError, match=JUNE_2024):
        client.get_filing_by_object_id(JUNE_2024)
    with pytest.raises(ValueError, match="object ID"):
        client.get_filing_by_object_id("../../etc/passwd")


# --- The index files


def index_file(tmp_path, year=2024):
    return tmp_path / "irs_indices" / f"index_{year}.csv"


def test_index_frame_the_studies_read(site, client):
    site.add_index(
        2024,
        [
            (EIN, 202312, "990PF", JUNE_2024, "2024_TEOS_XML_06A"),
            # Some sources drop the leading zero; it should be restored
            ("10000002", 202312, "990", "202401539349300102", "2024_TEOS_XML_06A"),
        ],
    )
    index = client._get_index_data(2024)
    assert list(index.columns) == [
        *("RETURN_ID", "FILING_TYPE", "EIN", "TAX_PERIOD", "SUB_DATE"),
        *("TAXPAYER_NAME", "RETURN_TYPE", "DLN", "OBJECT_ID", "XML_BATCH_ID"),
    ]
    assert list(index.EIN) == [EIN, "010000002"]
    assert list(index.OBJECT_ID) == [JUNE_2024, "202401539349300102"]
    assert index.TAX_PERIOD.dtype == int
    assert "XML_BATCH_ID" not in client._get_index_data(2023)
    assert client._get_index_data(2031).empty


GOOD_INDEX = FakeIrs()
GOOD_INDEX.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A")] * 2)
GOOD_INDEX = GOOD_INDEX.files["/2024/index_2024.csv"]


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"<html><title>Maintenance</title></html>",
        b"EIN,NAME\n1,2\n",
        GOOD_INDEX[:-55],
        GOOD_INDEX[:-2],
        GOOD_INDEX[:-30] + b"\r\n",
    ],
)
def test_what_is_not_an_index_is_never_saved(site, client, tmp_path, body):
    site.files["/2024/index_2024.csv"] = body
    with pytest.raises(IndexUnavailableError):
        client.download_irs_indices([2024])
    assert list(index_file(tmp_path).parent.glob("*")) == []
    site.files["/2024/index_2024.csv"] = GOOD_INDEX
    assert len(client._get_index_data(2024)) == 2


@pytest.mark.parametrize("trouble", [500, 403, 404, 418, httpx.ConnectError("down")])
def test_failed_index_download_raises(site, client, tmp_path, sleeps, trouble):
    site.trouble["/2024/index_2024.csv"] = [trouble] * irs.ATTEMPTS
    with pytest.raises(IndexUnavailableError, match="2024"):
        client.get_full_filing(EIN, 2023)
    assert not index_file(tmp_path).exists()


@pytest.mark.parametrize("body", [b"<html></html>", GOOD_INDEX[:-55]])
def test_bad_index_saved_by_an_earlier_version(site, client, tmp_path, body):
    index_file(tmp_path).parent.mkdir()
    index_file(tmp_path).write_bytes(body)
    with pytest.raises(IndexUnavailableError, match=r"\[2024\], refresh=True"):
        client._get_index_data(2024)
    site.files["/2024/index_2024.csv"] = GOOD_INDEX
    client.download_irs_indices([2024], refresh=True)
    assert len(client._get_index_data(2024)) == 2


def test_indices_are_only_refreshed_on_request(site, client, tmp_path):
    client.download_irs_indices([2024])
    before = index_file(tmp_path).read_bytes()
    with pytest.raises(FilingNotFoundError):
        client.get_full_filing(EIN, 2023)
    add_return(site, JUNE_2024)

    client.download_irs_indices([2024])
    with pytest.raises(FilingNotFoundError):
        client.get_full_filing(EIN, 2023)
    assert index_file(tmp_path).read_bytes() == before

    client.download_irs_indices([2024], refresh=True)
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == JUNE_2024


def test_failed_refresh_keeps_the_old_file(site, client, tmp_path, sleeps):
    site.files["/2024/index_2024.csv"] = GOOD_INDEX
    client.download_irs_indices([2024])
    site.files["/2024/index_2024.csv"] = b"<html></html>"
    with pytest.raises(IndexUnavailableError):
        client.download_irs_indices([2024], refresh=True)
    assert index_file(tmp_path).read_bytes() == GOOD_INDEX


def test_read_only_index_is_not_refreshed(site, client, tmp_path):
    client.download_irs_indices([2024])
    index_file(tmp_path).chmod(0o444)
    with pytest.raises(PermissionError, match="read-only"):
        client.download_irs_indices([2024], refresh=True)


def test_download_defaults_to_every_year_the_irs_serves(site, client):
    for year in range(2017, 2022):
        site.add_index(year)
    client.download_irs_indices()
    assert list(client.index_snapshots()) == list(range(2017, 2026))
    assert site.paths() == [f"/{y}/index_{y}.csv" for y in range(2017, 2026)]


def test_sample_is_repeatable_and_names_the_index(site, client):
    rows = [(EIN, 202312, "990", str(202401539349300000 + n), "") for n in range(50)]
    site.add_index(2024, rows)
    site.add_index(2023, [(EIN, 202212, "990", "202301539349300101")])
    first = client.sample_from_irs_indices(20, years=[2023, 2024], random_state=1)
    second = client.sample_from_irs_indices(20, years=[2023, 2024], random_state=1)
    assert list(first.OBJECT_ID) == list(second.OBJECT_ID)
    assert list(first.OBJECT_ID) != sorted(first.OBJECT_ID)
    assert (first.OBJECT_ID.str[:4] == first.INDEX_YEAR.astype(str)).all()
    with pytest.raises(IndexUnavailableError, match="2031"):
        client.sample_from_irs_indices(1, years=[2024, 2031])


def test_requests_carry_nothing_about_the_user(site, client):
    add_return(site, JUNE_2024)
    client.get_full_filing(EIN, 2023, as_json=True)
    for sent in site.requests:
        assert sent.headers["user-agent"].startswith("python-httpx/")
    assert EIN not in json.dumps([str(r.url) for r in site.requests])


def test_a_return_with_a_namespace_prefix_on_every_element_is_a_return():
    """Seen in real returns: <irs:Return xmlns:irs="http://www.irs.gov/efile">."""
    plain = b"<Return><ReturnHeader><TaxYr>2024</TaxYr></ReturnHeader></Return>"
    prefixed = (
        b'<irs:Return xmlns:irs="http://www.irs.gov/efile"><irs:ReturnHeader>'
        b"<irs:TaxYr>2024</irs:TaxYr></irs:ReturnHeader></irs:Return>"
    )
    assert irs.parse_return(prefixed) is not None
    assert irs.parse_return(prefixed)["Return"]["ReturnHeader"]["TaxYr"] == "2024"
    assert irs.parse_return(plain)["Return"]["ReturnHeader"]["TaxYr"] == "2024"
    assert irs.parse_return(b"<Error><Code>AccessDenied</Code></Error>") is None
    assert irs.parse_return(b"not xml") is None


def test_not_found_for_a_year_no_index_covers_yet(client):
    with pytest.raises(FilingNotFoundError, match="No index file covers 2031 yet"):
        client.get_full_filing(EIN, 2031)


# --- Found by an independent review of the above

EARLIER_ID, LATER_ID = "202403099349300101", "202403199349300102"  # days 309, 319


def test_copies_days_apart_are_ordered_by_their_own_timestamps(site, client):
    # The day in an object ID can trail the return's own timestamp by a week or
    # two, so here the copy with the earlier ID was in fact sent last
    sent_last = entry(EARLIER_ID, ts="2024-11-04T10:00:00-06:00")
    sent_first = entry(LATER_ID, ts="2024-11-02T10:00:00-06:00")
    add_returns(site, 2024, [sent_last, sent_first])
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == EARLIER_ID


def test_copies_months_apart_are_ordered_by_object_id_alone(site, client):
    # Day 153 and day 319: the first is not even fetched
    original = entry(JUNE_2024, ts="2024-12-30T10:00:00-06:00")
    amended = entry(LATER_ID, batch="2024_TEOS_XML_11A")
    add_returns(site, 2024, [original, amended])
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == LATER_ID
    assert "/2024/2024_TEOS_XML_06A.zip" not in site.paths("GET")


def test_earlier_copy_that_cannot_be_read_does_not_block_the_latest(site, client):
    site.add_index(
        2024,
        [
            (EIN, 202312, "990", EARLIER_ID, "2024_TEOS_XML_10A"),
            (EIN, 202312, "990", LATER_ID, "2024_TEOS_XML_11A"),
        ],
    )
    site.add_zip("2024_TEOS_XML_11A", {f"{LATER_ID}_public.xml": return_xml()})
    assert client.get_full_filing(EIN, 2023, as_json=True)


def test_latest_copy_without_a_timestamp_stands_on_its_object_id(site, client):
    add_returns(site, 2024, [entry(EARLIER_ID), entry(LATER_ID, ts=None)])
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == LATER_ID


@pytest.mark.parametrize("types", [None, ("990", "990T"), ("990T", "990EZ", "990")])
def test_a_990_and_a_990t_are_not_versions_of_one_return(site, client, types):
    entries = [entry(JUNE_2024), entry("202403009339300102", form="990T")]
    add_returns(site, 2024, entries)
    with pytest.raises(AmbiguousFilingError, match="990 and 990T"):
        client.get_full_filing(EIN, 2023, return_types=types)
    assert len(client.find_filings(EIN, 2023, return_types=types)) == 2


def test_cache_that_cannot_be_written_still_gives_the_return(site, client, tmp_path):
    second = "202401549349300102"
    add_returns(site, 2024, [entry(JUNE_2024), entry(second, period="2022-12")])
    client.download_irs_indices([2022, 2023, 2024, 2025])
    folders = [tmp_path / "irs_returns", tmp_path / "irs_zip_directories"]
    for folder in folders:
        folder.mkdir(exist_ok=True)
        folder.chmod(0o500)
    try:
        with pytest.warns(UserWarning, match="could not be saved"):
            parsed = client.get_full_filing(EIN, 2023, as_json=True)
        assert name_of(parsed) == JUNE_2024
        # The directory is kept for the session, so the next return from that
        # zip costs one request
        site.requests.clear()
        with pytest.warns(UserWarning, match="could not be saved"):
            assert name_of(client.get_full_filing(EIN, 2022, as_json=True)) == second
        assert site.paths() == ["/2024/2024_TEOS_XML_06A.zip"]
    finally:
        for folder in folders:
            folder.chmod(0o700)
    assert not list(folders[0].iterdir()) and not list(folders[1].iterdir())


def test_damaged_zip_does_not_hide_a_return_in_another(site, client):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_05A")])
    site.add_zip("2024_TEOS_XML_05A", b"this is not a zip file " * 50)
    site.add_zip("2024_TEOS_XML_06A", {f"{JUNE_2024}_public.xml": return_xml()})
    assert client.get_full_filing(EIN, 2023, as_json=True)


def test_damaged_zip_is_named_when_no_other_has_the_return(site, client):
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_05A")])
    site.add_zip("2024_TEOS_XML_05A", b"this is not a zip file " * 50)
    with pytest.raises(FilingUnavailableError, match="BadZipFile") as raised:
        client.get_full_filing(EIN, 2023)
    assert isinstance(raised.value.__cause__, zipfile.BadZipFile)


def test_index_row_whose_period_is_a_bare_year(site, client):
    # Seen in the real indices: TAX_PERIOD 2019 instead of 201912
    site.add_index(2024, [(EIN, 2023, "990", JUNE_2024, "2024_TEOS_XML_06A")])
    site.add_zip("2024_TEOS_XML_06A", {f"{JUNE_2024}_public.xml": return_xml()})
    assert list(client.find_filings(EIN, 2023).TAX_PERIOD) == [2023]
    assert client.get_full_filing(EIN, 2023, as_json=True)
    assert client.find_filings(EIN, 2023, 12).empty


def test_member_larger_than_one_range_request_is_read_whole(site, client, monkeypatch):
    monkeypatch.setattr(irs, "_RANGE_CHUNK", 1000)
    long_name = "".join(random.Random(1).choices("ABCDEFGHIJ ", k=6000)).strip()
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A")])
    # The return comes first and the padding pushes it out of the zip's tail,
    # which is read in one piece
    files = {
        f"{JUNE_2024}_public.xml": return_xml(name=long_name),
        "202401539349300100_public.xml": random.Random(0).randbytes(200_000),
    }
    site.add_zip("2024_TEOS_XML_06A", files, zipfile.ZIP_STORED)
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == long_name
    spans = [
        re.fullmatch(r"bytes=(\d+)-(\d+)", r.headers["range"])
        for r in site.requests
        if r.method == "GET" and "zip" in r.url.path
    ]
    pieces = [s for s in spans if int(s[1]) < 7000]
    assert len(pieces) >= 6 and all(int(s[2]) - int(s[1]) < 1000 for s in pieces)


def test_member_whose_name_is_longer_than_the_header_allowance(site, client):
    folder = "/".join(["a_very_long_folder_name"] * 60)
    site.add_index(2024, [(EIN, 202312, "990", JUNE_2024, "2024_TEOS_XML_06A")])
    files = {f"{folder}/{JUNE_2024}_public.xml": return_xml(name="DEEP")}
    site.add_zip("2024_TEOS_XML_06A", files, zipfile.ZIP_STORED)
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == "DEEP"


def test_earlier_copy_without_a_timestamp_is_not_the_latest(site, client):
    add_returns(site, 2024, [entry(EARLIER_ID, ts=None), entry(LATER_ID)])
    assert name_of(client.get_full_filing(EIN, 2023, as_json=True)) == LATER_ID
