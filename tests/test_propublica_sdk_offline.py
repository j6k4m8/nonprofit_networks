# Offline tests for ProPublicaClient. httpx.get is replaced with a fake, and
# every test uses its own cache directory, so nothing touches the network or
# ~/.propublica_sdk_files.

import os
import subprocess
import sys
import zipfile
from io import BytesIO

import httpx
import pytest

from nonprofit_networks import propublica_sdk
from nonprofit_networks.propublica_sdk import ProPublicaClient

BATCH_ID = "2024_TEOS_XML_01A"
OBJECT_ID = "202400000000000001"
FILING_XML = "<Return><ReturnHeader><TaxYr>2023</TaxYr></ReturnHeader></Return>"
INDEX_HEADER = (
    "RETURN_ID,FILING_TYPE,EIN,TAX_PERIOD,SUB_DATE,TAXPAYER_NAME,"
    "RETURN_TYPE,DLN,OBJECT_ID,XML_BATCH_ID"
)


def fake_get(monkeypatch, respond):
    """Replace httpx.get with `respond(url, params)` and record each call."""
    calls = []

    def get(url, params=None, **kwargs):
        calls.append((url, params))
        return respond(url, params)

    monkeypatch.setattr(httpx, "get", get)
    return calls


def response(url, status_code=200, **kwargs):
    return httpx.Response(status_code, request=httpx.Request("GET", url), **kwargs)


def no_network(url, params):
    pytest.fail(f"Unexpected request to {url}")


def zip_bytes(files):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buffer.getvalue()


def batch_dir(cache_dir, year=2024):
    return os.path.join(cache_dir, "xml_files", str(year), BATCH_ID)


def write_cached_zip(cache_dir, content):
    os.makedirs(batch_dir(cache_dir), exist_ok=True)
    zip_path = os.path.join(batch_dir(cache_dir), f"{BATCH_ID}.zip")
    with open(zip_path, "wb") as f:
        f.write(content)
    return zip_path


def write_index(cache_dir, year, rows):
    index_dir = os.path.join(cache_dir, "irs_indices")
    os.makedirs(index_dir, exist_ok=True)
    with open(os.path.join(index_dir, f"index_{year}.csv"), "w") as f:
        f.write("\n".join([INDEX_HEADER, *rows]) + "\n")


def test_init_downloading_indices_does_not_crash(tmp_path, monkeypatch):
    calls = fake_get(monkeypatch, lambda url, params: response(url, 404))
    ProPublicaClient(cache_directory=str(tmp_path), download_xml_indices=True)
    assert calls


def test_cache_path_is_stable_across_processes(tmp_path):
    code = (
        "from nonprofit_networks import ProPublicaClient; "
        f"client = ProPublicaClient(cache_directory={str(tmp_path)!r}); "
        "print(client._get_cache_path('search.json', {'q': 'propublica', 'page': 0}))"
    )
    paths = {
        subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2")
    }
    assert len(paths) == 1


def test_get_filings_is_cached(tmp_path, monkeypatch):
    data = {
        "filings_with_data": [
            {
                "tax_prd_yr": 2023,
                "tax_prd": 202312,
                "formtype": 0,
                "updated": "2024-06-01T00:00:00Z",
            }
        ]
    }
    calls = fake_get(monkeypatch, lambda url, params: response(url, json=data))
    client = ProPublicaClient(cache_directory=str(tmp_path))

    first = client.get_filings("131624100")
    second = client.get_filings("131624100")

    assert len(calls) == 1
    assert first == second
    assert first[0].tax_prd == 202312


def test_index_keeps_leading_zeros(tmp_path, monkeypatch):
    fake_get(monkeypatch, no_network)
    write_index(
        tmp_path,
        2024,
        [
            f"1,EFILE,046000001,202312,2024,EXAMPLE TRUST,990PF,1,{OBJECT_ID},{BATCH_ID}",
            # Some sources drop the leading zero; it should be restored
            f"2,EFILE,10000002,202312,2024,EXAMPLE FUND,990,2,202400000000000002,{BATCH_ID}",
        ],
    )
    client = ProPublicaClient(cache_directory=str(tmp_path))

    index = client._get_index_data(2024)

    assert list(index.EIN) == ["046000001", "010000002"]
    assert list(index.OBJECT_ID) == [OBJECT_ID, "202400000000000002"]


@pytest.mark.parametrize("ein", ["046000001", "04-6000001", 46000001])
def test_get_full_filing_finds_leading_zero_ein(tmp_path, monkeypatch, ein):
    fake_get(monkeypatch, no_network)
    write_index(
        tmp_path,
        2024,
        [f"1,EFILE,046000001,202312,2024,EXAMPLE TRUST,990PF,1,{OBJECT_ID},{BATCH_ID}"],
    )
    write_cached_zip(tmp_path, zip_bytes({f"{OBJECT_ID}_public.xml": FILING_XML}))
    client = ProPublicaClient(cache_directory=str(tmp_path))

    filing = client.get_full_filing(ein, 2023, 12, as_json=True)

    assert filing["Return"]["ReturnHeader"]["TaxYr"] == "2023"


def test_filing_missing_from_cached_zip_is_not_downloaded_again(tmp_path, monkeypatch):
    calls = fake_get(monkeypatch, no_network)
    write_cached_zip(tmp_path, zip_bytes({"202400000000000099.xml": FILING_XML}))
    client = ProPublicaClient(cache_directory=str(tmp_path))

    assert client._download_xml_batch(2024, OBJECT_ID, BATCH_ID) is None
    assert calls == []


def test_corrupt_cached_zip_is_downloaded_again(tmp_path, monkeypatch):
    good_zip = zip_bytes({f"{OBJECT_ID}_public.xml": FILING_XML})
    calls = fake_get(monkeypatch, lambda url, params: response(url, content=good_zip))
    zip_path = write_cached_zip(tmp_path, b"not a zip file")
    client = ProPublicaClient(cache_directory=str(tmp_path))

    extracted = client._download_xml_batch(2024, OBJECT_ID, BATCH_ID)

    assert extracted and os.path.exists(extracted)
    assert len(calls) == 1
    assert zipfile.is_zipfile(zip_path)


def test_truncated_download_is_retried_and_not_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(propublica_sdk.time, "sleep", lambda seconds: None)
    good_zip = zip_bytes({f"{OBJECT_ID}_public.xml": FILING_XML})
    bodies = iter([good_zip[: len(good_zip) // 2], good_zip])
    calls = fake_get(
        monkeypatch, lambda url, params: response(url, content=next(bodies))
    )
    client = ProPublicaClient(cache_directory=str(tmp_path))

    extracted = client._download_xml_batch(2024, OBJECT_ID, BATCH_ID)

    assert extracted and os.path.exists(extracted)
    assert len(calls) == 2
    zip_path = os.path.join(batch_dir(tmp_path), f"{BATCH_ID}.zip")
    assert zipfile.is_zipfile(zip_path)
    assert not os.path.exists(f"{zip_path}.part")


def test_unparseable_filing_returns_none(tmp_path, monkeypatch):
    fake_get(monkeypatch, no_network)
    write_cached_zip(
        tmp_path, zip_bytes({f"{OBJECT_ID}_public.xml": "<Return><Unclosed>"})
    )
    client = ProPublicaClient(cache_directory=str(tmp_path))

    assert client._download_xml_batch(2024, OBJECT_ID, BATCH_ID) is None
    # The bad file is removed so the next call doesn't return it from cache
    assert not os.path.exists(
        os.path.join(batch_dir(tmp_path), f"{OBJECT_ID}_public.xml")
    )


def test_no_month_and_no_propublica_match_raises_value_error(tmp_path, monkeypatch):
    calls = fake_get(
        monkeypatch,
        lambda url, params: response(url, text="<html><body>No XML</body></html>"),
    )
    client = ProPublicaClient(cache_directory=str(tmp_path))

    with pytest.raises(ValueError, match="month="):
        client.get_full_filing("131624100", 2023)

    # It should not fall through to downloading an IRS index
    assert all("propublica.org" in url for url, _ in calls)


def test_search_with_no_results_returns_empty_response(tmp_path, monkeypatch):
    # The real API answers a search with no results with a 404 and this body
    body = {
        "total_results": 0,
        "organizations": [],
        "num_pages": 0,
        "cur_page": 0,
        "per_page": 25,
        "search_query": "zzqxq",
    }
    fake_get(monkeypatch, lambda url, params: response(url, 404, json=body))
    client = ProPublicaClient(cache_directory=str(tmp_path))

    results = client.search("zzqxq")

    assert results.total_results == 0
    assert results.organizations == []


def test_search_requests_each_page_once(tmp_path, monkeypatch):
    def respond(url, params):
        page = params["page"]
        return response(
            url,
            json={
                "total_results": 2,
                "organizations": [{"ein": 100000000 + page, "name": f"Org {page}"}],
                "num_pages": 2,
                "cur_page": page,
                "per_page": 1,
                "search_query": params["q"],
            },
        )

    calls = fake_get(monkeypatch, respond)
    client = ProPublicaClient(cache_directory=str(tmp_path))

    results = client.search("example")

    assert [params["page"] for _, params in calls] == [0, 1]
    assert [org.name for org in results.organizations] == ["Org 0", "Org 1"]
