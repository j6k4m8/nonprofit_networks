# Offline tests for the network builders, using a fake client

from collections import Counter
from types import SimpleNamespace

import networkx as nx

from nonprofit_networks.network_builder import (
    GrantmakerNetworkBuilder,
    StaffNetworkBuilder,
)
from nonprofit_networks.propublica_sdk import Person

A, B, C, D = "111111111", "222222222", "333333333", "444444444"
MISSING = "999999999"
LEADING_ZERO = "042103580"


class FakeFiling:
    """Just enough of FullFiling for the network builders."""

    def __init__(self, name, recipient_eins=(), staff=()):
        self.name = name
        self.recipient_eins = list(recipient_eins)
        self.staff = list(staff)

    def get_name(self):
        return self.name

    def get_grant_recipients(self):
        return [
            SimpleNamespace(
                RecipientEIN=ein, CashGrantAmt=1000.0, PurposeOfGrantTxt="Support"
            )
            for ein in self.recipient_eins
        ]

    def get_compensations(self):
        return [SimpleNamespace(PersonNm=name) for name in self.staff]


class FakeClient:
    def __init__(self, filings, people=None):
        self.filings = filings
        self.people = people or {}
        self.fetches = Counter()

    def get_full_filing(self, ein, year, month=None):
        self.fetches[ein] += 1
        if ein not in self.filings:
            raise ValueError(f"No filing for {ein}")
        return self.filings[ein]

    def search_people(self, name):
        return self.people.get(name, [])

    def _debug(self, *args, **kwargs):
        pass


def edge_counts(graph):
    return Counter((u, v) for u, v in graph.edges())


def test_org_reached_by_two_paths_gets_its_edges_once():
    client = FakeClient(
        {
            A: FakeFiling("A", [B, C]),
            B: FakeFiling("B", [C]),
            C: FakeFiling("C", [D]),
            D: FakeFiling("D"),
        }
    )
    builder = GrantmakerNetworkBuilder(client)
    builder.build_network(A, depth=3, year=2023)

    assert edge_counts(builder.graph) == {(A, B): 1, (A, C): 1, (B, C): 1, (C, D): 1}


def test_repeated_grants_to_one_recipient_expand_it_once():
    client = FakeClient(
        {A: FakeFiling("A", [B, B]), B: FakeFiling("B", [C]), C: FakeFiling("C")}
    )
    builder = GrantmakerNetworkBuilder(client)
    builder.build_network(A, depth=2, year=2023)

    # Two separate grants from A to B, but B's own grant is only added once
    assert edge_counts(builder.graph) == {(A, B): 2, (B, C): 1}


def test_depth_one_adds_recipients_without_expanding_them():
    client = FakeClient(
        {A: FakeFiling("A", [B]), B: FakeFiling("B", [C]), C: FakeFiling("C")}
    )
    builder = GrantmakerNetworkBuilder(client)
    builder.build_network(A, depth=1, year=2023)

    assert set(builder.graph.nodes) == {A, B}
    assert client.fetches[C] == 0


def test_int_root_and_padded_recipient_ein_are_one_node():
    # The root comes in as an int without its leading zero (as from the
    # ProPublica search API), and B grants back to it using the padded EIN
    client = FakeClient(
        {
            LEADING_ZERO: FakeFiling("Root", [B]),
            B: FakeFiling("B", [LEADING_ZERO]),
        }
    )
    builder = GrantmakerNetworkBuilder(client)
    builder.build_network(int(LEADING_ZERO), depth=3, year=2023)

    assert set(builder.graph.nodes) == {LEADING_ZERO, B}
    assert edge_counts(builder.graph) == {(LEADING_ZERO, B): 1, (B, LEADING_ZERO): 1}


def test_unpadded_recipient_ein_is_normalized():
    client = FakeClient(
        {A: FakeFiling("A", [LEADING_ZERO.lstrip("0")]), LEADING_ZERO: FakeFiling("Z")}
    )
    builder = GrantmakerNetworkBuilder(client)
    builder.build_network(A, depth=1, year=2023)

    assert set(builder.graph.nodes) == {A, LEADING_ZERO}


def test_empty_existing_graph_is_filled_in_place():
    graph = nx.MultiDiGraph()
    client = FakeClient({A: FakeFiling("A", [B]), B: FakeFiling("B")})
    builder = GrantmakerNetworkBuilder(client, existing_graph=graph)
    builder.build_network(A, depth=1, year=2023)

    assert builder.graph is graph
    assert set(graph.nodes) == {A, B}


def test_unavailable_recipient_is_only_fetched_once():
    client = FakeClient(
        {A: FakeFiling("A", [MISSING, B, MISSING]), B: FakeFiling("B", [MISSING])}
    )
    builder = GrantmakerNetworkBuilder(client)
    builder.build_network(A, depth=2, year=2023)

    assert client.fetches[MISSING] == 1
    assert MISSING not in builder.graph
    assert edge_counts(builder.graph) == {(A, B): 1}


def test_deeper_rebuild_extends_without_duplicating_edges():
    client = FakeClient(
        {A: FakeFiling("A", [B]), B: FakeFiling("B", [C]), C: FakeFiling("C")}
    )
    builder = GrantmakerNetworkBuilder(client)
    builder.build_network(A, depth=1, year=2023)
    builder.build_network(A, depth=2, year=2023)

    assert edge_counts(builder.graph) == {(A, B): 1, (B, C): 1}


def org_graph(**filings):
    graph = nx.MultiDiGraph()
    for ein, filing in filings.items():
        graph.add_node(
            ein, filing=filing, name=filing.name, __labels__=set(["Organization"])
        )
    return graph


def test_staff_builder_links_person_to_org_already_in_graph():
    graph = org_graph(
        **{A: FakeFiling("Org A", staff=["Jane Q Doe"]), B: FakeFiling("Org B")}
    )
    people = {
        "Jane Q Doe": [
            Person(name="Jane Q Doe", nonprofit="Org B", nonprofit_ein=B),
            Person(name="Jane Q Doe", nonprofit="Org A", nonprofit_ein=A),
        ]
    }
    builder = StaffNetworkBuilder(FakeClient({}, people), existing_graph=graph)
    builder.build_network()

    assert graph.nodes["Jane Q Doe"]["name"] == "Jane Q Doe"
    assert "Person" in graph.nodes["Jane Q Doe"]["__labels__"]
    # Org -> person for the filing it came from, person -> the other org
    assert edge_counts(graph) == {(A, "Jane Q Doe"): 1, ("Jane Q Doe", B): 1}


def test_staff_builder_skips_results_for_other_people():
    graph = org_graph(**{A: FakeFiling("Org A", staff=["Jane Q Doe"])})
    people = {
        "Jane Q Doe": [Person(name="John Smith", nonprofit="Org C", nonprofit_ein=C)]
    }
    builder = StaffNetworkBuilder(FakeClient({}, people), existing_graph=graph)
    builder.build_network()

    assert C not in graph


def test_staff_builder_normalizes_eins_from_people_search():
    graph = org_graph(**{A: FakeFiling("Org A", staff=["Jane Q Doe"])})
    people = {
        "Jane Q Doe": [
            Person(
                name="Jane Q Doe",
                nonprofit="Org Z",
                nonprofit_ein=LEADING_ZERO.lstrip("0"),
            )
        ]
    }
    builder = StaffNetworkBuilder(FakeClient({}, people), existing_graph=graph)
    builder.build_network()

    assert graph.has_edge("Jane Q Doe", LEADING_ZERO)


def test_staff_builder_skips_orgs_without_a_filing():
    graph = org_graph(**{A: FakeFiling("Org A", staff=["Jane Q Doe"])})
    graph.add_node(B, name="Org B", __labels__=set(["Organization"]))
    builder = StaffNetworkBuilder(FakeClient({}), existing_graph=graph)
    builder.build_network()

    assert graph.has_edge(A, "Jane Q Doe")


def test_staff_builder_rebuild_adds_no_duplicate_edges():
    graph = org_graph(
        **{A: FakeFiling("Org A", staff=["Jane Q Doe"]), B: FakeFiling("Org B")}
    )
    people = {
        "Jane Q Doe": [Person(name="Jane Q Doe", nonprofit="Org B", nonprofit_ein=B)]
    }
    builder = StaffNetworkBuilder(FakeClient({}, people), existing_graph=graph)
    builder.build_network()
    builder.build_network()

    assert edge_counts(graph) == {(A, "Jane Q Doe"): 1, ("Jane Q Doe", B): 1}
