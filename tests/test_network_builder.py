# Offline tests for the network builders, using a fake client

import itertools
from collections import Counter
from types import SimpleNamespace

import httpx
import networkx as nx
import pytest
from pydantic import TypeAdapter, ValidationError

from nonprofit_networks import network_builder
from nonprofit_networks.errors import (
    AmbiguousFilingError,
    FilingNotFoundError,
    FilingUnavailableError,
    IndexUnavailableError,
    SourceBlockedError,
)
from nonprofit_networks.network_builder import (
    GrantmakerNetworkBuilder,
    StaffNetworkBuilder,
)
from nonprofit_networks.propublica_sdk import Person

A, B, C, D = "100000001", "200000002", "300000003", "400000004"
MISSING = "500000005"
LEADING_ZERO = "042103580"
YEAR = 2023


class LibraryRow(SimpleNamespace):
    """A grant row with a recipient name, as the library's own rows have."""

    def get_recipient_name(self):
        return self.name


def row(ein, cash=1000.0, noncash=None, memo="Support", name=None):
    return LibraryRow(
        RecipientEIN=ein,
        CashGrantAmt=cash,
        NonCashAssistanceAmt=noncash,
        PurposeOfGrantTxt=memo,
        name=name,
    )


class FakeFiling:
    """Just enough of FullFiling for the network builders."""

    def __init__(self, name, grants=(), staff=()):
        self.name = name
        self.grants = [row(g) if isinstance(g, str) else g for g in grants]
        self.staff = [
            SimpleNamespace(PersonNm=s) if isinstance(s, str) else s for s in staff
        ]

    def get_name(self):
        return self.name

    def get_grant_recipients(self):
        return self.grants

    def get_compensations(self):
        return self.staff


class FakeClient:
    """
    Serves `filings`, keyed by EIN or (EIN, year). An exception is raised
    instead of returned, and a missing filing raises as the real client does.
    """

    def __init__(self, filings, people=None):
        self.filings = filings
        self.people = people or {}
        self.fetches = Counter()
        self.searches = []

    def get_full_filing(self, ein, year, month=None):
        self.fetches[(ein, year)] += 1
        filing = self.filings.get((ein, year), self.filings.get(ein))
        if filing is None:
            raise FilingNotFoundError(f"No filing for {ein} in {year}")
        if isinstance(filing, Exception):
            raise filing
        return filing

    def search_people(self, name):
        self.searches.append(name)
        results = self.people.get(name, [])
        if isinstance(results, Exception):
            raise results
        return results


def build(filings, *calls, **options):
    """A builder after build_network(root, depth, year) for each of `calls`."""
    builder = GrantmakerNetworkBuilder(FakeClient(filings), **options)
    for root, depth, year in calls:
        builder.build_network(root, depth=depth, year=year)
    return builder


def edge_counts(graph):
    return Counter((u, v) for u, v in graph.edges())


def amounts(graph):
    """{(funder, recipient, key): amount}"""
    return {(u, v, k): d["amount"] for u, v, k, d in graph.edges(keys=True, data=True)}


def snapshot(graph):
    """Everything about a graph except the order things were added in."""
    return (
        {n: (d["name"], d["filing"], d["filing_year"]) for n, d in graph.nodes.items()},
        {edge: (d["grant"], d["year"], d["amount"]) for edge, d in graph.edges.items()},
    )


# --- GrantmakerNetworkBuilder: which organizations are reached


def test_org_reached_by_two_paths_gets_its_edges_once():
    builder = build(
        {
            A: FakeFiling("A", [B, C]),
            B: FakeFiling("B", [C]),
            C: FakeFiling("C", [D]),
            D: FakeFiling("D"),
        },
        (A, 3, YEAR),
    )

    assert edge_counts(builder.graph) == {(A, B): 1, (A, C): 1, (B, C): 1, (C, D): 1}
    assert set(builder.client.fetches.values()) == {1}


def test_repeated_grants_to_one_recipient_expand_it_once():
    builder = build(
        {A: FakeFiling("A", [B, B]), B: FakeFiling("B", [C]), C: FakeFiling("C")},
        (A, 2, YEAR),
    )

    # Two separate grants from A to B, but B's own grant is only added once
    assert edge_counts(builder.graph) == {(A, B): 2, (B, C): 1}


def test_depth_one_adds_recipients_without_expanding_them():
    builder = build(
        {A: FakeFiling("A", [B]), B: FakeFiling("B", [C]), C: FakeFiling("C")},
        (A, 1, YEAR),
    )

    assert set(builder.graph.nodes) == {A, B}
    assert builder.client.fetches == {(A, YEAR): 1, (B, YEAR): 1}


def test_depth_is_measured_along_the_shortest_path():
    # C is two grants away through B, but also funded by A directly
    builder = build(
        {
            A: FakeFiling("A", [B, C]),
            B: FakeFiling("B", [C]),
            C: FakeFiling("C", [D]),
            D: FakeFiling("D", [MISSING]),
        },
        (A, 2, YEAR),
    )

    assert edge_counts(builder.graph) == {(A, B): 1, (A, C): 1, (B, C): 1, (C, D): 1}


def test_long_path_found_first_does_not_cut_a_short_one():
    # D is two grants from A through B, and three through C and MISSING
    far, farther = "600000006", "700000007"
    builder = build(
        {
            A: FakeFiling("A", [B, C]),
            B: FakeFiling("B", [D]),
            C: FakeFiling("C", [MISSING]),
            MISSING: FakeFiling("Not missing here", [D]),
            D: FakeFiling("D", [far]),
            far: FakeFiling("Far", [farther]),
        },
        (A, 4, YEAR),
    )

    assert builder.graph.has_edge(far, farther)


def test_int_root_and_padded_recipient_ein_are_one_node():
    # The root comes in as an int without its leading zero (as from the
    # ProPublica search API), and B grants back to it using the padded EIN
    builder = build(
        {LEADING_ZERO: FakeFiling("Root", [B]), B: FakeFiling("B", [LEADING_ZERO])},
        (int(LEADING_ZERO), 3, YEAR),
    )

    assert set(builder.graph.nodes) == {LEADING_ZERO, B}
    assert edge_counts(builder.graph) == {(LEADING_ZERO, B): 1, (B, LEADING_ZERO): 1}


def test_unpadded_recipient_ein_is_normalized():
    builder = build(
        {A: FakeFiling("A", [LEADING_ZERO.lstrip("0")]), LEADING_ZERO: FakeFiling("Z")},
        (A, 1, YEAR),
    )

    assert set(builder.graph.nodes) == {A, LEADING_ZERO}


def test_deeper_rebuild_extends_without_duplicating_edges():
    builder = build(
        {A: FakeFiling("A", [B]), B: FakeFiling("B", [C]), C: FakeFiling("C")},
        (A, 1, YEAR),
        (A, 2, YEAR),
    )

    assert edge_counts(builder.graph) == {(A, B): 1, (B, C): 1}
    assert set(builder.client.fetches.values()) == {1}


def test_repeated_call_fetches_nothing_again():
    builder = build(
        {A: FakeFiling("A", [B]), B: FakeFiling("B")}, (A, 1, YEAR), (A, 1, YEAR)
    )

    assert builder.client.fetches == {(A, YEAR): 1, (B, YEAR): 1}


@pytest.mark.parametrize("depth", [0, -1])
def test_depth_below_one_is_rejected(depth):
    builder = GrantmakerNetworkBuilder(FakeClient({A: FakeFiling("A", [B])}))
    with pytest.raises(ValueError, match="depth must be at least 1"):
        builder.build_network(A, depth=depth, year=YEAR)

    assert len(builder.graph) == 0
    assert not builder.client.fetches


def test_default_year_is_last_year_when_called(monkeypatch):
    class Date(network_builder.datetime.date):
        @classmethod
        def today(cls):
            return cls(2031, 1, 1)

    monkeypatch.setattr(network_builder.datetime, "date", Date)
    builder = GrantmakerNetworkBuilder(FakeClient({A: FakeFiling("A")}))
    builder.build_network(A, depth=1)

    assert builder.client.fetches == {(A, 2030): 1}


# --- GrantmakerNetworkBuilder: what edges and nodes carry


def test_edge_carries_the_whole_grant():
    grant = row(B, cash=208.5, noncash=131.25, memo="Securities")
    builder = build({A: FakeFiling("A", [grant]), B: FakeFiling("B")}, (A, 1, YEAR))

    assert list(builder.graph.edges(keys=True, data=True)) == [
        (
            A,
            B,
            (YEAR, 0),
            {
                "grant": grant,
                "year": YEAR,
                "cash": 208.5,
                "noncash": 131.25,
                "amount": 339.75,
                "memo": "Securities",
                "__labels__": {"GrantFunded"},
            },
        )
    ]


def test_grants_to_one_recipient_are_parallel_edges_keyed_by_row():
    grants = [row(B, 100.0), row("N/A", 5.0), row(C, 30.0), row(B, 20.0)]
    builder = build({A: FakeFiling("A", grants)}, (A, 1, YEAR))

    # The key is the position among all of the funder's rows, skipped or not
    assert amounts(builder.graph) == {
        (A, B, (YEAR, 0)): 100.0,
        (A, C, (YEAR, 2)): 30.0,
        (A, B, (YEAR, 3)): 20.0,
    }


def test_row_without_optional_attributes():
    grant = SimpleNamespace(RecipientEIN=B, CashGrantAmt=10.0, PurposeOfGrantTxt=None)
    bare = SimpleNamespace(RecipientEIN=C)
    builder = build({A: FakeFiling("A", [grant, bare])}, (A, 1, YEAR))

    edge = builder.graph.edges[A, B, (YEAR, 0)]
    assert (edge["cash"], edge["noncash"], edge["amount"]) == (10.0, 0.0, 10.0)
    assert edge["memo"] is None
    assert builder.graph.edges[A, C, (YEAR, 1)]["amount"] == 0.0
    assert builder.graph.nodes[B]["name"] is None


def test_amounts_given_as_text_become_numbers():
    grants = [row(B, cash="1500", noncash="25.5"), row(C, cash="", noncash="7")]
    builder = build({A: FakeFiling("A", grants)}, (A, 1, YEAR))

    assert amounts(builder.graph) == {
        (A, B, (YEAR, 0)): 1525.5,
        (A, C, (YEAR, 1)): 7.0,
    }


def test_node_takes_name_and_filing_from_the_recipients_return():
    filing = FakeFiling("B, as B files it")
    builder = build(
        {A: FakeFiling("A", [row(B, name="B, as A calls it")]), B: filing}, (A, 1, YEAR)
    )

    assert builder.graph.nodes[B] == {
        "name": "B, as B files it",
        "filing": filing,
        "filing_year": YEAR,
        "__labels__": {"Organization"},
    }


def test_later_grants_do_not_rename_an_org_with_a_return():
    filings = {
        A: FakeFiling("A", [B]),
        B: FakeFiling("B"),
        C: FakeFiling("C", [row(B, name="B, as C calls it")]),
    }
    builder = build(filings, (A, 1, YEAR), (C, 1, YEAR))

    assert builder.graph.nodes[B]["name"] == "B"


def test_fetch_leaves_false_only_fetches_what_it_expands():
    filings = {
        A: FakeFiling("A", [row(B, name="B Inc")]),
        B: FakeFiling("B", [row(C, name="C Inc")]),
        C: FakeFiling("C"),
    }
    builder = build(filings, (A, 2, YEAR), fetch_leaves=False)

    assert builder.client.fetches == {(A, YEAR): 1, (B, YEAR): 1}
    assert edge_counts(builder.graph) == {(A, B): 1, (B, C): 1}
    assert builder.graph.nodes[B]["name"] == "B"
    assert builder.graph.nodes[C]["name"] == "C Inc"
    assert builder.graph.nodes[C]["filing"] is None
    assert builder.unavailable == {}


# --- GrantmakerNetworkBuilder: nothing is dropped silently


def test_unavailable_recipient_keeps_its_grants_and_is_fetched_once():
    builder = build(
        {
            A: FakeFiling("A", [row(MISSING, 7.0, name="Church"), B, MISSING]),
            B: FakeFiling("B", [MISSING]),
        },
        (A, 2, YEAR),
        (A, 2, YEAR),
    )

    assert builder.client.fetches[(MISSING, YEAR)] == 1
    assert edge_counts(builder.graph) == {(A, MISSING): 2, (A, B): 1, (B, MISSING): 1}
    assert builder.graph.edges[A, MISSING, (YEAR, 0)]["amount"] == 7.0
    assert builder.graph.nodes[MISSING] == {
        "name": "Church",
        "filing": None,
        "filing_year": None,
        "__labels__": {"Organization"},
    }
    assert list(builder.unavailable) == [(MISSING, YEAR)]
    assert isinstance(builder.unavailable[(MISSING, YEAR)], FilingNotFoundError)
    assert builder.skipped_grants == []


def test_grants_without_a_usable_recipient_are_recorded():
    grants = [
        row(None, 1.0),
        row("", 2.0),
        row("N/A", 3.0),
        row("000000000", 4.0),
        row(B, "215,000"),
        row(B, 5.0, noncash="nan"),
        row(B, float("inf")),
        row(B, 6.0),
    ]
    builder = build({A: FakeFiling("A", grants)}, (A, 1, YEAR), (A, 2, YEAR))

    assert builder.skipped_grants == [
        (A, YEAR, grants[0], "No EIN"),
        (A, YEAR, grants[1], "No EIN"),
        (A, YEAR, grants[2], "Invalid EIN: 'N/A'"),
        (A, YEAR, grants[3], "Placeholder EIN: '000000000'"),
        (A, YEAR, grants[4], "CashGrantAmt is not a number: '215,000'"),
        (A, YEAR, grants[5], "NonCashAssistanceAmt is not a number: 'nan'"),
        (A, YEAR, grants[6], "CashGrantAmt is not a number: inf"),
    ]
    assert builder.skipped_grants[0].reason == "No EIN"
    assert set(builder.graph.nodes) == {A, B}
    assert amounts(builder.graph) == {(A, B, (YEAR, 7)): 6.0}


class ReportingFiling(FakeFiling):
    """A filing that also gives its own total of grants paid, as FullFiling does."""

    def __init__(self, name, grants=(), grants_paid=None):
        super().__init__(name, grants)
        self.grants_paid = grants_paid

    def get_grants_paid(self):
        return self.grants_paid


def test_coverage_says_how_much_of_the_reported_grants_is_in_the_graph():
    # 5,000 reported; 1,200 to B and 300 with no EIN are listed; the rest
    # (grants abroad, to individuals, small ones) is only in the total
    funder = ReportingFiling(
        "A", [row(B, cash=1000.0, noncash=200.0), row(None, cash=300.0)], 5000.0
    )
    builder = build({A: funder, B: FakeFiling("B", [C])}, (A, 2, YEAR))

    coverage = builder.coverage[(A, YEAR)]
    assert coverage == (5000.0, 1200.0, 300.0)
    assert coverage.unlisted == 3500.0
    # B's return doesn't give a total, so nothing can be said about it
    assert builder.coverage[(B, YEAR)] == (None, 1000.0, 0.0)
    assert builder.coverage[(B, YEAR)].unlisted is None
    assert (C, YEAR) not in builder.coverage


def test_funder_that_itemizes_nothing_still_has_its_total_recorded():
    # A Form 990-EZ filer: grants paid, but no list of recipients
    builder = build({A: ReportingFiling("A", [], 102_235.0)}, (A, 1, YEAR))

    assert builder.graph.number_of_edges() == 0
    assert builder.coverage[(A, YEAR)].unlisted == 102_235.0


def test_grant_under_the_funders_own_ein_is_not_a_grant_to_itself():
    own = row(A, cash=700.0, name="County Health Department")
    builder = build({A: FakeFiling("A", [own, B])}, (A, 1, YEAR))

    assert edge_counts(builder.graph) == {(A, B): 1}
    assert [(s.grant, s.reason) for s in builder.skipped_grants] == [
        (own, "Recipient EIN is the funder's own")
    ]
    assert builder.coverage[(A, YEAR)] == (None, 1000.0, 700.0)


def test_skipped_grants_of_every_funder_are_kept():
    filings = {
        A: FakeFiling("A", [B, row(None, cash=1.0)]),
        B: FakeFiling("B", [row(None, cash=2.0), row("12", cash=3.0)]),
    }
    builder = build(filings, (A, 2, YEAR))

    assert [(s.funder, s.grant.CashGrantAmt) for s in builder.skipped_grants] == [
        (A, 1.0),
        (B, 2.0),
        (B, 3.0),
    ]


def test_leaves_are_fetched_by_default_unless_every_return_is_a_download(tmp_path):
    from nonprofit_networks.propublica_sdk import ProPublicaClient

    assert GrantmakerNetworkBuilder(FakeClient({})).fetch_leaves is True
    real = ProPublicaClient(cache_directory=str(tmp_path))
    assert GrantmakerNetworkBuilder(real).fetch_leaves is False
    assert GrantmakerNetworkBuilder(real, fetch_leaves=True).fetch_leaves is True


def test_month_picks_the_starting_organizations_return_only():
    class MonthClient(FakeClient):
        def __init__(self, filings):
            super().__init__(filings)
            self.months = []

        def get_full_filing(self, ein, year, month=None):
            self.months.append((ein, month))
            if ein == A and month is None:
                raise AmbiguousFilingError("two periods; pass month=")
            return super().get_full_filing(ein, year)

    client = MonthClient({A: FakeFiling("A", [B]), B: FakeFiling("B")})
    builder = GrantmakerNetworkBuilder(client)
    with pytest.raises(AmbiguousFilingError):
        builder.build_network(A, depth=1, year=YEAR)

    builder.build_network(A, depth=1, year=YEAR, month=6)
    assert client.months[1:] == [(A, 6), (B, None)]
    assert edge_counts(builder.graph) == {(A, B): 1}


def outage():
    return httpx.ConnectError("no route to host")


def unreachable(listed=False):
    """What the real client raises when a download fails."""
    error = FilingUnavailableError("Could not fetch return from the IRS")
    if not listed:
        error.__cause__ = outage()
    return error


def test_build_stops_asking_once_the_source_cannot_be_reached():
    recipients = [f"6000000{n:02d}" for n in range(12)]
    filings = {A: FakeFiling("A", recipients)}
    filings.update({ein: unreachable() for ein in recipients})
    client = FakeClient(filings)
    builder = GrantmakerNetworkBuilder(client)
    builder.build_network(A, depth=2, year=YEAR)

    asked = [ein for ein in recipients if client.fetches[(ein, YEAR)]]
    assert asked == recipients[:5]
    assert len(builder.graph.edges) == 12
    assert set(builder.unavailable) == {(ein, YEAR) for ein in recipients}
    assert "Not asked for" in str(builder.unavailable[(recipients[11], YEAR)])

    # Back up: the next call asks for all of them again
    for ein in recipients:
        client.filings[ein] = FakeFiling(ein)
    builder.build_network(A, depth=2, year=YEAR)
    assert builder.unavailable == {}
    assert all(client.fetches[(ein, YEAR)] >= 1 for ein in recipients)


@pytest.mark.parametrize(
    "error",
    [
        lambda: FilingNotFoundError("not listed"),
        lambda: unreachable(listed=True),
    ],
    ids=["not found", "listed but in no zip"],
)
def test_answers_that_are_not_outages_do_not_stop_a_build(error):
    recipients = [f"6000000{n:02d}" for n in range(12)]
    filings = {A: FakeFiling("A", recipients)}
    filings.update({ein: error() for ein in recipients})
    client = FakeClient(filings)
    GrantmakerNetworkBuilder(client).build_network(A, depth=2, year=YEAR)

    assert all(client.fetches[(ein, YEAR)] == 1 for ein in recipients)


def test_a_success_between_outages_starts_the_count_again():
    recipients = [f"6000000{n:02d}" for n in range(12)]
    filings = {A: FakeFiling("A", recipients)}
    filings.update({ein: outage() for ein in recipients})
    filings[recipients[3]] = FakeFiling("fine")
    client = FakeClient(filings)
    GrantmakerNetworkBuilder(client).build_network(A, depth=2, year=YEAR)

    asked = [ein for ein in recipients if client.fetches[(ein, YEAR)]]
    assert asked == recipients[:9]


def validation_error():
    try:
        TypeAdapter(int).validate_python("x")
    except ValidationError as error:
        return error


@pytest.mark.parametrize(
    "error, retried",
    [
        (FilingNotFoundError("none"), False),
        (AmbiguousFilingError("two"), False),
        (validation_error(), False),
        (KeyError("Return"), False),
        (FilingUnavailableError("IRS is down"), True),
        (IndexUnavailableError("IRS is down"), True),
        (httpx.ReadTimeout("timed out"), True),
    ],
    ids=lambda value: type(value).__name__,
)
@pytest.mark.parametrize("depth", [1, 2])
def test_only_temporary_failures_are_retried(error, retried, depth):
    filings = {
        A: FakeFiling("A", [B, C]),
        B: error,
        C: FakeFiling("C", [B]),
        D: FakeFiling("D"),
    }
    builder = build(filings, (A, depth, YEAR))

    # One attempt per call, however many grants lead there
    assert builder.client.fetches[(B, YEAR)] == 1
    assert builder.unavailable == {(B, YEAR): error}
    assert builder.graph.has_edge(A, B)
    assert builder.graph.nodes[B]["filing"] is None

    filings[B] = FakeFiling("B", [D])
    builder.build_network(A, depth=depth, year=YEAR)

    assert builder.client.fetches[(B, YEAR)] == (2 if retried else 1)
    assert builder.unavailable == ({} if retried else {(B, YEAR): error})
    assert builder.graph.nodes[B]["name"] == ("B" if retried else None)
    assert builder.graph.has_edge(B, D) == (retried and depth == 2)
    assert builder.graph.number_of_edges(A, B) == 1


@pytest.mark.parametrize("error", [AttributeError("bug"), TypeError("bug")])
def test_programming_errors_propagate(error):
    with pytest.raises(type(error), match="bug"):
        build({A: FakeFiling("A", [B]), B: error}, (A, 1, YEAR))


def test_failure_of_the_root_is_raised():
    builder = GrantmakerNetworkBuilder(FakeClient({}))
    with pytest.raises(FilingNotFoundError):
        builder.build_network(A, depth=1, year=YEAR)

    assert len(builder.graph) == 0


def test_root_that_failed_as_a_recipient_is_asked_for_again():
    builder = build({A: FakeFiling("A", [MISSING])}, (A, 1, YEAR))
    with pytest.raises(FilingNotFoundError):
        builder.build_network(MISSING, depth=1, year=YEAR)

    builder.client.filings[MISSING] = FakeFiling("Found", [C])
    builder.build_network(MISSING, depth=1, year=YEAR)

    assert (MISSING, YEAR) not in builder.unavailable
    assert builder.graph.nodes[MISSING]["name"] == "Found"
    assert builder.graph.has_edge(MISSING, C)


def test_recipient_whose_grants_cannot_be_read_is_recorded():
    class Unreadable(FakeFiling):
        def get_grant_recipients(self):
            raise ValueError("no Schedule I")

    filings = {A: FakeFiling("A", [B, C]), B: Unreadable("B"), C: FakeFiling("C", [D])}
    builder = build(filings, (A, 2, YEAR))

    assert str(builder.unavailable[(B, YEAR)]) == "no Schedule I"
    assert edge_counts(builder.graph) == {(A, B): 1, (A, C): 1, (C, D): 1}
    with pytest.raises(ValueError, match="no Schedule I"):
        builder.build_network(B, depth=1, year=YEAR)


# --- GrantmakerNetworkBuilder: several calls, years and builders


def test_each_year_uses_that_years_returns():
    filings = {
        (A, 2022): FakeFiling("A 2022", [row(B, 100.0)]),
        (B, 2022): FakeFiling("B 2022", [row(C, 10.0)]),
        (A, 2023): FakeFiling("A 2023", [row(B, 900.0)]),
        (B, 2023): FakeFiling("B 2023", [row(C, 90.0)]),
        C: FakeFiling("C"),
    }
    builder = build(filings, (A, 2, 2023), (A, 2, 2022))

    assert amounts(builder.graph) == {
        (A, B, (2022, 0)): 100.0,
        (A, B, (2023, 0)): 900.0,
        (B, C, (2022, 0)): 10.0,
        (B, C, (2023, 0)): 90.0,
    }
    assert {k: d["year"] for *_, k, d in builder.graph.edges(keys=True, data=True)} == {
        (2022, 0): 2022,
        (2023, 0): 2023,
    }
    assert builder.client.fetches == {
        (ein, year): 1 for ein in (A, B, C) for year in (2022, 2023)
    }
    # The latest year's return, although 2022 was built last
    assert builder.graph.nodes[B]["name"] == "B 2023"
    assert builder.graph.nodes[B]["filing_year"] == 2023


def test_result_does_not_depend_on_call_order():
    filings = {
        (A, 2022): FakeFiling("A 2022", [row(MISSING, 1.0, name="Old name"), B]),
        (A, 2023): FakeFiling("A 2023", [row(MISSING, 2.0, name="Name by A"), B]),
        (B, 2022): FakeFiling("B 2022", [row(MISSING, 3.0), row(C, 4.0)]),
        (B, 2023): FakeFiling("B 2023", [row(MISSING, 5.0, name="Name by B")]),
        (C, 2022): FakeFiling("C 2022", [row(D, 6.0)]),
        (D, 2022): FakeFiling("D 2022"),
        (D, 2023): FakeFiling("D 2023", [row(C, 7.0)]),
    }
    calls = [(A, 1, 2022), (A, 3, 2022), (B, 1, 2023), (A, 2, 2023), (D, 1, 2023)]
    builders = [build(filings, *order) for order in itertools.permutations(calls)]

    expected = snapshot(builders[0].graph)
    assert expected[0][MISSING] == ("Name by A", None, None)
    assert expected[0][C][0] == "C 2022"
    assert len(expected[1]) == 9
    for builder in builders:
        assert snapshot(builder.graph) == expected
        assert set(builder.unavailable) == set(builders[0].unavailable)


def test_year_given_as_text_is_the_same_year():
    builder = build({A: FakeFiling("A", [B])}, (A, 1, 2023), (A, 1, "2023"))

    assert amounts(builder.graph) == {(A, B, (2023, 0)): 1000.0}
    assert builder.client.fetches == {(A, 2023): 1, (B, 2023): 1}


def test_empty_existing_graph_is_filled_in_place():
    graph = nx.MultiDiGraph()
    builder = build(
        {A: FakeFiling("A", [B]), B: FakeFiling("B")},
        (A, 1, YEAR),
        existing_graph=graph,
    )

    assert builder.graph is graph
    assert builder.get_graph() is graph
    assert set(graph.nodes) == {A, B}


def test_second_builder_on_the_same_graph_adds_nothing_twice():
    filings = {A: FakeFiling("A", [row(B, 500.0), row(C, 300.0)]), B: FakeFiling("B")}
    graph = build(filings, (A, 1, YEAR)).graph
    before = snapshot(graph)
    build(filings, (A, 2, YEAR), existing_graph=graph)

    assert snapshot(graph) == before
    assert sum(amounts(graph).values()) == 800.0


def test_another_version_of_a_return_replaces_the_first():
    # An amended return with a grant inserted at the top moves every row down
    old, other_year = [row(B, 500.0), row(D, 9.0)], [row(D, 1.0)]
    graph = build(
        {(A, 2022): FakeFiling("A", other_year), (A, 2023): FakeFiling("A", old)},
        (A, 1, 2022),
        (A, 1, 2023),
    ).graph
    amended = [row(C, 300.0), row(B, 500.0)]
    build({A: FakeFiling("A", amended)}, (A, 1, 2023), existing_graph=graph)

    assert amounts(graph) == {
        (A, D, (2022, 0)): 1.0,
        (A, C, (2023, 0)): 300.0,
        (A, B, (2023, 1)): 500.0,
    }


def test_existing_graph_with_unkeyed_grants_is_rejected():
    graph = nx.MultiDiGraph()
    graph.add_edge(A, B, amount=5.0, __labels__=set(["GrantFunded"]))
    with pytest.raises(ValueError, match="counted twice"):
        GrantmakerNetworkBuilder(FakeClient({}), existing_graph=graph)


@pytest.mark.parametrize("graph", [nx.DiGraph(), nx.MultiGraph(), nx.Graph()])
def test_existing_graph_must_hold_parallel_directed_edges(graph):
    with pytest.raises(ValueError, match="MultiDiGraph"):
        GrantmakerNetworkBuilder(FakeClient({}), existing_graph=graph)


# --- StaffNetworkBuilder


def person(ein, name):
    return f"person:{ein}:{name}"


JANE = person(A, "jane q doe")


def org_graph(**filings):
    graph = nx.MultiDiGraph()
    for ein, filing in filings.items():
        graph.add_node(
            ein, filing=filing, name=filing.name, __labels__=set(["Organization"])
        )
    return graph


def build_staff(graph, people=None, **options):
    builder = StaffNetworkBuilder(
        FakeClient({}, people), existing_graph=graph, **options
    )
    builder.build_network()
    return builder


def found(name, org, ein, **details):
    return Person(name=name, nonprofit=org, nonprofit_ein=ein, **details)


def test_staff_builder_links_person_to_org_already_in_graph():
    filing = FakeFiling("Org A", staff=["Jane Q Doe"])
    graph = org_graph(**{A: filing, B: FakeFiling("Org B")})
    in_b = [found("Jane Q Doe", "Org B", B, year=y) for y in (2021, 2022)]
    build_staff(graph, {"Jane Q Doe": [*in_b, found("Jane Q Doe", "Org A", A)]})

    assert graph.nodes[JANE] == {
        "filing": filing,
        "name": "Jane Q Doe",
        "organization": A,
        "__labels__": {"Person"},
    }
    assert graph.nodes[B]["filing"].name == "Org B"
    # Org -> person for the filing it came from, person -> the other org
    assert list(graph.edges(data=True)) == [
        (A, JANE, {"source": "filing", "__labels__": {"StaffMember"}}),
        (
            JANE,
            B,
            {"source": "name search", "matches": in_b, "__labels__": {"NameOnlyMatch"}},
        ),
    ]


def test_staff_builder_does_not_merge_namesakes():
    graph = org_graph(
        **{
            A: FakeFiling("Food bank", staff=["John Smith"]),
            B: FakeFiling("Hospital", staff=["John Smith"]),
        }
    )
    builder = build_staff(graph)

    assert edge_counts(graph) == {
        (A, person(A, "john smith")): 1,
        (B, person(B, "john smith")): 1,
    }
    assert not nx.has_path(graph.to_undirected(), A, B)
    # One search serves both
    assert builder.client.searches == ["John Smith"]


def test_staff_builder_merges_spellings_of_a_name_on_one_return():
    staff = ["JOHN Q SMITH", "John Q. Smith", "Mary O'Brien", "MARY OBRIEN"]
    graph = org_graph(**{A: FakeFiling("Org A", staff=staff)})
    build_staff(graph)

    assert edge_counts(graph) == {
        (A, person(A, "john q smith")): 1,
        (A, person(A, "mary obrien")): 1,
    }
    assert graph.nodes[person(A, "john q smith")]["name"] == "JOHN Q SMITH"


def test_staff_builder_person_named_like_an_ein_leaves_that_org_alone():
    graph = org_graph(**{A: FakeFiling("Org A", staff=[B]), B: FakeFiling("Org B")})
    build_staff(graph)

    assert graph.nodes[B]["name"] == "Org B"
    assert graph.nodes[B]["__labels__"] == {"Organization"}
    assert graph.has_edge(A, person(A, B))


@pytest.mark.parametrize(
    "name, matches",
    [
        ("Dan Li", True),
        ("LI, DAN", True),
        ("Dan K. Li", True),
        ("Daniel Lindqvist", False),
        ("Linda Dannenberg", False),
        ("Dan Smith", False),
    ],
)
def test_staff_builder_matches_whole_words(name, matches):
    graph = org_graph(**{A: FakeFiling("Org A", staff=["Dan Li"])})
    build_staff(graph, {"Dan Li": [found(name, "Org C", C)]})

    assert graph.has_edge(person(A, "dan li"), C) == matches
    assert (C in graph) == matches


def test_staff_builder_adds_orgs_from_people_search():
    graph = org_graph(**{A: FakeFiling("Org A", staff=["Jane Q Doe"])})
    unpadded = LEADING_ZERO.lstrip("0")
    build_staff(graph, {"Jane Q Doe": [found("Jane Q Doe", "Org Z", unpadded)]})

    assert graph.has_edge(JANE, LEADING_ZERO)
    assert graph.nodes[LEADING_ZERO] == {
        "filing": None,
        "name": "Org Z",
        "__labels__": {"Organization"},
    }


def test_staff_builder_records_matches_without_a_usable_ein():
    graph = org_graph(**{A: FakeFiling("Org A", staff=["Jane Q Doe"])})
    result = found("Jane Q Doe", "Org Z", None)
    builder = build_staff(graph, {"Jane Q Doe": [result]})

    assert builder.skipped_staff == [(A, result, "Invalid EIN: None")]


def test_staff_builder_adds_officers_that_are_organizations():
    trustee = SimpleNamespace(
        PersonNm=None,
        BusinessName=SimpleNamespace(
            BusinessNameLine1Txt="First Bank", BusinessNameLine2Txt="Trust Dept."
        ),
    )
    nameless = SimpleNamespace(PersonNm=None, BusinessName=None)
    graph = org_graph(**{A: FakeFiling("Org A", staff=[trustee, nameless])})
    builder = build_staff(graph)

    node = f"business:{A}:first bank trust dept"
    assert graph.has_edge(A, node)
    assert graph.nodes[node]["name"] == "First Bank Trust Dept."
    assert graph.nodes[node]["__labels__"] == {"Business"}
    assert builder.client.searches == []
    assert builder.skipped_staff == [(A, nameless, "No name")]


def test_staff_builder_reports_orgs_it_has_no_staff_for():
    graph = org_graph(**{A: FakeFiling("Org A", staff=["Jane Q Doe"])})
    graph.add_node(B, name="Org B", filing=None, __labels__=set(["Organization"]))
    subset = [C, B, int(LEADING_ZERO), A]
    builder = build_staff(graph, organization_subset=subset)

    assert graph.has_edge(A, JANE)
    assert builder.skipped_organizations == {
        C: "not in the graph",
        B: "no filing",
        LEADING_ZERO: "not in the graph",
    }
    assert C not in graph


@pytest.mark.parametrize("subset, expected", [([B], {B}), ([], set()), (None, {A, B})])
def test_staff_builder_only_covers_the_subset(subset, expected):
    graph = org_graph(
        **{A: FakeFiling("A", staff=["Jane"]), B: FakeFiling("B", staff=["John"])}
    )
    build_staff(graph, organization_subset=subset)

    assert {org for org, _ in graph.edges()} == expected


@pytest.mark.parametrize(
    "error", [SourceBlockedError("403"), httpx.ReadTimeout("slow"), ValueError("page")]
)
def test_staff_builder_failed_search_keeps_every_filing(error):
    graph = org_graph(
        **{
            A: FakeFiling("Org A", staff=["Ann One", "Bob Two", "Cy Three"]),
            B: FakeFiling("Org B", staff=["Di Four"]),
        }
    )
    people = {"Ann One": [found("Ann One", "Org C", C)], "Bob Two": error}
    builder = build_staff(graph, people)

    ann, bob, cy = (person(A, n) for n in ("ann one", "bob two", "cy three"))
    di = person(B, "di four")
    assert edge_counts(graph) == {
        (A, ann): 1,
        (A, bob): 1,
        (A, cy): 1,
        (B, di): 1,
        (ann, C): 1,
    }
    assert builder.search_error is error
    assert builder.unsearched_people == [bob, cy, di]
    assert builder.client.searches == ["Ann One", "Bob Two"]

    # Once the site answers again, only the missing searches are made
    builder.client.people["Bob Two"] = [found("Bob Two", "Org D", D)]
    builder.build_network()

    assert builder.search_error is None
    assert builder.unsearched_people == []
    assert graph.has_edge(bob, D)
    assert builder.client.searches[2:] == ["Bob Two", "Cy Three", "Di Four"]


def test_staff_builder_programming_error_in_search_propagates():
    graph = org_graph(**{A: FakeFiling("Org A", staff=["Jane Q Doe"])})
    with pytest.raises(TypeError, match="bug"):
        build_staff(graph, {"Jane Q Doe": TypeError("bug")})


def test_staff_builder_rebuild_adds_no_duplicate_edges():
    graph = org_graph(
        **{A: FakeFiling("Org A", staff=["Jane Q Doe"]), B: FakeFiling("Org B")}
    )
    people = {"Jane Q Doe": [found("Jane Q Doe", "Org B", B)]}
    build_staff(graph, people).build_network()
    build_staff(graph, people)

    assert edge_counts(graph) == {(A, JANE): 1, (JANE, B): 1}


def test_staff_builder_on_a_grant_network():
    filings = {
        A: FakeFiling("A", [B, C], staff=["Jane Q Doe"]),
        B: FakeFiling("B", staff=["John Smith"]),
    }
    graph = build(filings, (A, 1, YEAR)).graph
    builder = build_staff(graph)

    assert graph.has_edge(A, JANE)
    assert graph.has_edge(B, person(B, "john smith"))
    assert builder.skipped_organizations == {C: "no filing"}
    # and the grant builder can carry on with a graph that has people in it
    build(filings, (A, 2, YEAR), existing_graph=graph)
    assert graph.has_edge(A, JANE)
    assert graph.number_of_edges(A, B) == 1
