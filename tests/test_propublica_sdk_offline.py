# Offline tests for the ProPublica half of ProPublicaClient: search, filings and
# people. A fake transport answers, and every test uses its own cache directory,
# so nothing touches the network or ~/.propublica_sdk_files. The IRS half is in
# test_irs.py.

import os
import subprocess
import sys

import httpx
import pytest

from nonprofit_networks.errors import SourceBlockedError
from nonprofit_networks.propublica_sdk import Organization, ProPublicaClient

FILING = {
    "tax_prd_yr": 2023,
    "tax_prd": 202312,
    "formtype": 0,
    "updated": "2024-06-01T00:00:00Z",
}


def make_client(cache_dir, respond):
    """A client whose requests are answered by `respond(request)`, and its calls."""
    calls = []

    def handler(request):
        calls.append(request)
        return respond(request)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    return ProPublicaClient(str(cache_dir), http_client=http_client), calls


def test_init_downloading_indices_does_not_crash(tmp_path):
    missing = httpx.Response(302, headers={"location": "https://www.irs.gov/404"})
    calls = []
    transport = httpx.MockTransport(lambda request: calls.append(request) or missing)
    with pytest.warns(UserWarning, match="no longer serves"):
        ProPublicaClient(
            str(tmp_path),
            download_xml_indices=True,
            http_client=httpx.Client(transport=transport),
        )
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


# --- get_filings


def filings_client(tmp_path, **data):
    return make_client(tmp_path, lambda request: httpx.Response(200, json=data))


def test_get_filings_is_cached_under_the_normalized_ein(tmp_path):
    client, calls = filings_client(tmp_path, filings_with_data=[FILING])
    answers = [client.get_filings(e) for e in ("061741162", "06-1741162", 61741162)]
    assert [str(call.url) for call in calls] == [
        f"{client.BASE_URL}/organizations/061741162.json"
    ]
    assert answers[0] == answers[1] == answers[2]
    assert answers[0][0].tax_prd == 202312
    client.get_filings("061741162", refresh=True)
    assert len(calls) == 2


def test_get_filings_keeps_pdf_only_filings_and_financial_fields(tmp_path):
    pdf_only = {
        "tax_prd": 202412,
        "tax_prd_yr": 2024,
        "formtype": 0,
        "formtype_str": "990",
        "pdf_url": "https://example.org/2024.pdf",
    }
    client, _ = filings_client(
        tmp_path,
        filings_with_data=[{**FILING, "totrevenue": 158252948, "totliabend": 5}],
        filings_without_data=[pdf_only, {"tax_prd": 200912, "tax_prd_yr": 2009}],
    )
    filings = client.get_filings("522166327")
    assert [filing.tax_prd for filing in filings] == [202412, 202312, 200912]
    assert filings[0].formtype_str == "990"
    assert (filings[1].totrevenue, filings[1].totliabend) == (158252948, 5)


@pytest.mark.parametrize(
    "content", [b"", b'{"filings_with_data": [{"tax', b"[1]", b"\xff"]
)
def test_unreadable_api_cache_is_fetched_again(tmp_path, content):
    client, calls = filings_client(tmp_path, filings_with_data=[FILING])
    client.get_filings("131624100")
    (saved,) = tmp_path.glob("organizations_131624100*")
    saved.write_bytes(content)
    assert len(client.get_filings("131624100")) == 1
    assert len(client.get_filings("131624100")) == 1
    assert len(calls) == 2


def test_interrupted_api_cache_write_leaves_nothing(tmp_path, monkeypatch):
    client, calls = filings_client(tmp_path, filings_with_data=[FILING])

    def fail(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(os, "replace", fail)
        client.get_filings("131624100")
    assert list(tmp_path.iterdir()) == []


# --- search


def search_page(organizations, page=0, num_pages=1, query="example"):
    return {
        "total_results": len(organizations) * num_pages,
        "organizations": organizations,
        "num_pages": num_pages,
        "cur_page": page,
        "per_page": 25,
        "search_query": query,
    }


def test_search_with_no_results_returns_empty_response(tmp_path):
    # The real API answers a search with no results with a 404 and this body
    body = search_page([], num_pages=0)
    client, _ = make_client(tmp_path, lambda r: httpx.Response(404, json=body))
    results = client.search("zzqxq")
    assert results.total_results == 0
    assert results.organizations == []


@pytest.mark.parametrize("answer", [{"text": "<html>Not found</html>"}, {"json": {}}])
def test_a_404_that_is_no_search_response_raises(tmp_path, answer):
    client, _ = make_client(tmp_path, lambda r: httpx.Response(404, **answer))
    with pytest.raises(httpx.HTTPStatusError):
        client.search("example")


@pytest.mark.parametrize("honest_cur_page", [True, False])
def test_search_requests_each_page_once(tmp_path, honest_cur_page):
    def respond(request):
        page = int(request.url.params["page"])
        orgs = [{"ein": 100000000 + page, "name": f"Org {page}"}]
        cur_page = page if honest_cur_page else 0
        return httpx.Response(200, json=search_page(orgs, cur_page, num_pages=3))

    client, calls = make_client(tmp_path, respond)
    results = client.search("example")
    assert [call.url.params["page"] for call in calls] == ["0", "1", "2"]
    assert [org.name for org in results.organizations] == ["Org 0", "Org 1", "Org 2"]


@pytest.mark.parametrize(
    "filters, names",
    [
        ({}, ["A", "B", "C", "D"]),
        ({"state": "va"}, ["A", "B"]),
        ({"state": "VA", "city": "ALEXANDRIA"}, ["A"]),
        ({"city": " alexandria "}, ["A", "C"]),
        ({"state": "TX"}, []),
    ],
)
def test_search_filters_ignore_case(tmp_path, filters, names):
    orgs = [
        {"ein": 1, "name": "A", "city": "Alexandria", "state": "VA"},
        {"ein": 2, "name": "B", "city": "Richmond", "state": "VA"},
        {"ein": 3, "name": "C", "city": "Alexandria", "state": "LA"},
        {"ein": 4, "name": "D", "city": None, "state": None},
    ]
    client, _ = make_client(
        tmp_path, lambda r: httpx.Response(200, json=search_page(orgs))
    )
    results = client.search("example", **filters)
    assert [org.name for org in results.organizations] == names
    assert results.total_results == len(names)


@pytest.mark.parametrize("ein", [61741162, "61741162", "06-1741162", "061741162"])
def test_organization_ein_is_a_nine_digit_string(ein):
    assert Organization(ein=ein, name="X").ein == "061741162"


def test_organization_ein_with_several_leading_zeros():
    assert Organization(ein=883682, name="X").ein == "000883682"
    with pytest.raises(ValueError):
        Organization(ein="12-34567890", name="X")


def test_api_refusal_is_not_cached(tmp_path):
    client, _ = make_client(tmp_path, lambda r: httpx.Response(403, text="no"))
    with pytest.raises(SourceBlockedError):
        client.get_filings("131624100")
    assert list(tmp_path.iterdir()) == []


# --- search_people. The HTML is made up from the selectors the scraper uses.


def person_row(name="Jane Doe", where="Charlotte, NC • 2023", href="61741162"):
    where = f'<span class="nowrap text-sub">{where}</span>' if where else ""
    return (
        f'<div class="result-row"><div class="result-item__hed">{name}</div>{where}'
        '<div class="margin-right">Pastor at\n'
        f'<a href="/nonprofits/organizations/{href}">Some Org</a></div></div>'
    )


def people_client(tmp_path, *pages):
    def respond(request):
        page = int(request.url.params["page"])
        rows = pages[page - 1] if page <= len(pages) else []
        return httpx.Response(200, text=f"<html>{''.join(rows)}</html>")

    return make_client(tmp_path, respond)


def test_people_query_is_sent_as_a_parameter(tmp_path):
    client, calls = people_client(tmp_path)
    client.search_people("Tom & Mary Smith #2")
    assert dict(calls[0].url.params) == {"q": "Tom & Mary Smith #2", "page": "1"}


def test_people_rows_are_parsed(tmp_path):
    client, _ = people_client(tmp_path, [person_row()])
    (person,) = client.search_people("Jane Doe")
    assert person.model_dump() == {
        "name": "Jane Doe",
        "year": 2023,
        "city": "Charlotte",
        "state": "NC",
        "title": "Pastor",
        "nonprofit": "Some Org",
        "nonprofit_ein": "061741162",
    }


@pytest.mark.parametrize(
    "where, expected",
    [
        (None, (None, None, None)),
        ("", (None, None, None)),
        ("Charlotte", ("Charlotte", None, None)),
        ("Washington, DC, USA • 2023", ("Washington", "DC", 2023)),
        ("Toronto • n/a", ("Toronto", None, None)),
        ("• 2021", (None, None, 2021)),
    ],
)
def test_people_row_without_city_and_state(tmp_path, where, expected):
    client, _ = people_client(tmp_path, [person_row(where=where), person_row()])
    first, second = client.search_people("Jane Doe")
    assert (first.city, first.state, first.year) == expected
    assert second.city == "Charlotte"


def test_people_row_without_a_name_is_reported(tmp_path):
    client, _ = people_client(
        tmp_path, ['<div class="result-row"></div>', person_row()]
    )
    with pytest.warns(UserWarning, match="without a name"):
        assert len(client.search_people("Jane Doe")) == 1


@pytest.mark.parametrize(
    "filters, count",
    [
        ({"nonprofit_ein": "061741162"}, 1),
        ({"nonprofit_ein": "06-1741162"}, 1),
        ({"nonprofit_ein": 61741162}, 1),
        ({"nonprofit_ein": "131624100"}, 1),
        ({"nonprofit_ein": "133238657"}, 0),
        ({"state": "nc"}, 1),
        ({"city": "CHARLOTTE"}, 1),
        ({"state": "NV", "city": "Charlotte"}, 0),
        ({"year": 2023}, 1),
        ({"year": "2021"}, 1),
    ],
)
def test_people_filters(tmp_path, filters, count):
    other = person_row(where="Reno, NV • 2021", href="131624100")
    client, _ = people_client(tmp_path, [person_row(), other])
    assert len(client.search_people("Jane Doe", **filters)) == count


def test_people_paging_stops_when_a_page_repeats(tmp_path):
    def respond(request):
        page = min(int(request.url.params["page"]), 3)
        return httpx.Response(200, text=person_row(name=f"Jane {page}"))

    client, calls = make_client(tmp_path, respond)
    assert [p.name for p in client.search_people("Jane")] == [
        *("Jane 1", "Jane 2", "Jane 3")
    ]
    assert len(calls) == 4


def test_people_paging_is_bounded_and_says_so(tmp_path):
    def respond(request):
        return httpx.Response(200, text=person_row(name=request.url.params["page"]))

    client, calls = make_client(tmp_path, respond)
    with pytest.warns(UserWarning, match="Stopped after 5 pages"):
        assert len(client.search_people("Jane", max_pages=5)) == 5
    assert len(calls) == 5


@pytest.mark.parametrize(
    "answer",
    [
        {"status_code": 403},
        {"status_code": 503, "headers": {"cf-mitigated": "challenge"}},
        {"status_code": 200, "text": "<title>Just a moment...</title>"},
    ],
)
def test_people_search_that_is_refused_says_so(tmp_path, answer):
    client, _ = make_client(tmp_path, lambda r: httpx.Response(**answer))
    with pytest.raises(SourceBlockedError, match="refuses automated requests"):
        client.search_people("Jane Doe")


def test_other_people_search_errors_are_not_called_blocked(tmp_path):
    client, _ = make_client(tmp_path, lambda r: httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        client.search_people("Jane Doe")
