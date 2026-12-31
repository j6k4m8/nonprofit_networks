# test_propublica_sdk.py
#
# Tests against the real IRS and ProPublica sites: pytest --run-network

import pytest

from nonprofit_networks.errors import SourceBlockedError
from nonprofit_networks.propublica_sdk import ProPublicaClient, SearchResponse

pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    # Shared, because the IRS index files are 50 to 90 MB each
    return ProPublicaClient(cache_directory=str(tmp_path_factory.mktemp("cache")))


def test_search_with_cache(tmp_path):
    client = ProPublicaClient(cache_directory=str(tmp_path))
    response = client.search(query="propublica")
    assert isinstance(response, SearchResponse)
    assert response.total_results > 0
    assert len(response.organizations) == response.total_results

    # Check if cache file is created
    assert list(tmp_path.glob("search.json_*"))
    # Perform the search again to ensure it uses the cache
    assert client.search(query="propublica") == response


def test_get_filings(tmp_path):
    client = ProPublicaClient(cache_directory=str(tmp_path))
    filings = client.get_filings("52-2166327")
    assert {202312, 202412} <= {filing.tax_prd for filing in filings}
    assert next(f for f in filings if f.tax_prd == 202312).totrevenue == 158252948


def test_search_people_is_blocked(tmp_path):
    # If this fails, ProPublica lets scripts in again: check that the selectors
    # in _scrape_people_page still match its pages
    client = ProPublicaClient(cache_directory=str(tmp_path))
    with pytest.raises(SourceBlockedError):
        client.search_people("Smith")


def test_get_full_filing_by_year(client):
    filing = client.get_full_filing("522166327", 2023)
    header = filing.Return.ReturnHeader
    assert header.ReturnTypeCd == "990"
    assert header.TaxPeriodEndDt == "2023-12-31"


def test_get_full_filing_is_the_990_and_not_the_990t(client):
    filing = client.get_full_filing("581493949", 2023, 12, as_json=True)["Return"]
    assert filing["ReturnHeader"]["ReturnTypeCd"] == "990"
    assert len(filing["ReturnData"]["IRS990ScheduleI"]["RecipientTable"]) == 14557

    unrelated_income = client.get_full_filing(
        "581493949", 2023, 12, as_json=True, return_types="990T"
    )
    assert unrelated_income["Return"]["ReturnHeader"]["ReturnTypeCd"] == "990T"


def test_get_full_filing_submitted_twice_on_one_day(client):
    # 202333179349303063 was submitted that morning, and sorts after it as text
    latest = client.get_full_filing("581493949", 2022, as_json=True)
    timestamp = latest["Return"]["ReturnHeader"]["ReturnTs"]
    assert timestamp == "2023-11-13T18:16:52-06:00"


def test_unpublished_index_is_skipped(client):
    assert client._get_index_data(2016).empty
