import abc
import datetime
from collections import deque

import networkx as nx

from nonprofit_networks.response_types import Form990PartVIISectionAGrp_, FullFiling
from .propublica_sdk import ProPublicaClient
from .utils import normalize_ein

Ein = str

THIS_YEAR = datetime.datetime.now().year


class NetworkBuilder(abc.ABC):
    def get_graph(self): ...


class NetworkXNetworkBuilder(NetworkBuilder):
    graph: nx.MultiDiGraph

    def get_graph(self):
        return self.graph


class GrantmakerNetworkBuilder(NetworkXNetworkBuilder):
    def __init__(
        self, client: ProPublicaClient, existing_graph: nx.MultiDiGraph | None = None
    ):
        self.client = client
        # An empty graph is falsy, so check for None explicitly
        self.graph = existing_graph if existing_graph is not None else nx.MultiDiGraph()
        # (ein, year) -> the most remaining depth that org has been expanded at
        self._expanded: dict[tuple[Ein, int], int] = {}
        # (ein, year) pairs whose filing could not be fetched
        self._unavailable: set[tuple[Ein, int]] = set()

    def build_network(self, ein: Ein, depth: int, year: int = THIS_YEAR - 1):
        self._build_network(normalize_ein(ein), depth, year)

    def _add_organization(self, ein: Ein, filing: FullFiling):
        self.graph.add_node(
            ein, filing=filing, name=filing.get_name(), __labels__=set(["Organization"])
        )

    def _build_network(self, ein: Ein, depth: int, year: int = THIS_YEAR - 1):
        if depth == 0:
            return
        filing = self.client.get_full_filing(ein, year)
        self._add_organization(ein, filing)

        # Breadth-first, so each org is first expanded from its shortest path
        # to the root. Each org's grant edges are only ever added once.
        queue: deque[tuple[Ein, int, FullFiling | None]] = deque([(ein, depth, filing)])
        while queue:
            ein, depth, filing = queue.popleft()
            previous_depth = self._expanded.get((ein, year))
            if depth == 0 or (previous_depth is not None and previous_depth >= depth):
                continue
            if filing is None:
                try:
                    filing = self.client.get_full_filing(ein, year)
                except Exception:
                    self._unavailable.add((ein, year))
                    continue
                self._add_organization(ein, filing)
            self._expanded[(ein, year)] = depth

            for grant in filing.get_grant_recipients():
                if not grant.RecipientEIN or not isinstance(grant.RecipientEIN, str):
                    continue
                try:
                    recipient_ein = normalize_ein(grant.RecipientEIN)
                except ValueError:
                    continue
                if (recipient_ein, year) in self._unavailable:
                    continue
                recipient_filing = None
                if recipient_ein not in self.graph:
                    try:
                        recipient_filing = self.client.get_full_filing(
                            recipient_ein, year
                        )
                    except Exception:
                        self._unavailable.add((recipient_ein, year))
                        continue
                    self._add_organization(recipient_ein, recipient_filing)
                # Already expanded at a shallower depth: its edges are in the
                # graph, but its recipients still need the extra depth
                if previous_depth is None:
                    self.graph.add_edge(
                        ein,
                        recipient_ein,
                        grant=grant,
                        amount=grant.CashGrantAmt,
                        memo=grant.PurposeOfGrantTxt,
                        __labels__=set(["GrantFunded"]),
                    )
                queue.append((recipient_ein, depth - 1, recipient_filing))


class StaffNetworkBuilder(NetworkXNetworkBuilder):
    def __init__(
        self,
        client: ProPublicaClient,
        existing_graph: nx.MultiDiGraph | None = None,
        organization_subset: list[Ein] | None = None,
    ):
        self.client = client
        # An empty graph is falsy, so check for None explicitly
        self.graph = existing_graph if existing_graph is not None else nx.MultiDiGraph()
        self.organization_subset = [
            normalize_ein(ein) for ein in organization_subset or []
        ]

    def build_network(self):
        # For every org in the network (or the subset if provided),
        # get the staff and add them to the graph
        organization_subset = self.organization_subset or [
            ein
            for ein in self.graph.nodes()
            if "Organization" in self.graph.nodes[ein].get("__labels__", set())
        ]

        # The vertices will have a `filing` attribute that contains the full filing
        for ein_node_id in organization_subset:
            filing = self.graph.nodes[ein_node_id].get("filing")
            if filing is None:
                # Orgs added from people search results have no filing
                continue
            staff: list[Form990PartVIISectionAGrp_] = filing.get_compensations()
            for staff_member in staff:
                name = staff_member.PersonNm
                if not name:
                    continue

                # Add the staff member to the graph
                self.graph.add_node(
                    name,
                    filing=filing,
                    name=name,
                    __labels__=set(["Person"]),
                )
                # Add an edge from the organization to the staff member
                if not self.graph.has_edge(ein_node_id, name):
                    self.graph.add_edge(
                        ein_node_id,
                        name,
                        __labels__=set(["StaffMember"]),
                    )

                # Search the staff member and see if they have other organizations
                # self.client.search_people(name, nonprofit_ein=ein_node_id)
                search_results = self.client.search_people(name)
                name_words = name.lower().split()
                for result in search_results:
                    # Check if the result is legit. state is the same prob
                    # and also each word in the name.lower() is also in the
                    # result name
                    # if result.state != filing.get_state():
                    #     continue
                    if not all(word in result.name.lower() for word in name_words):
                        self.client._debug(f"Skipping {result.name} --- {name}")
                        continue
                    if not result.nonprofit_ein:
                        continue
                    try:
                        result_ein = normalize_ein(result.nonprofit_ein)
                    except ValueError:
                        continue
                    # The org we found this person through is already linked
                    if result_ein == ein_node_id:
                        continue
                    # Add the result to the graph, unless it's already there
                    if result_ein not in self.graph:
                        self.graph.add_node(
                            result_ein,
                            name=result.nonprofit,
                            __labels__=set(["Organization"]),
                        )
                    # Add an edge from the staff member to the result, even if
                    # the org was already in the graph: those are the links
                    # between orgs that share people
                    if not self.graph.has_edge(name, result_ein):
                        self.graph.add_edge(
                            name,
                            result_ein,
                            __labels__=set(["StaffMember"]),
                        )
