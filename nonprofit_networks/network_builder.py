import abc
import datetime
import math
import operator
import re
from collections import deque
from typing import Any, NamedTuple

import httpx
import networkx as nx

from .errors import FilingUnavailableError, NonprofitNetworksError
from .propublica_sdk import ProPublicaClient
from .response_types import FullFiling
from .utils import normalize_ein

Ein = str

# What a client may raise when a return can't be had. Anything else (an
# AttributeError, a TypeError) is a bug and propagates. pydantic's
# ValidationError is a ValueError.
_EXPECTED_ERRORS = (NonprofitNetworksError, ValueError, LookupError, httpx.HTTPError)
# Of those, the ones that asking again won't change: no such return
# (FilingNotFoundError), or one that can't be read. The others are retried.
_PERMANENT_ERRORS = (ValueError, LookupError)
# After this many requests in a row have failed for want of a connection, a
# build stops asking: each further one would wait out its retries too
_GIVE_UP_AFTER = 5

_FILING = "filing"
_NAME_SEARCH = "name search"


class SkippedGrant(NamedTuple):
    """A grant the funder reported that could not become an edge."""

    funder: Ein
    year: int
    grant: Any
    reason: str


class GrantCoverage(NamedTuple):
    """
    How much of what a funder says it paid in grants is in the graph.

    A return itemizes only some grants by recipient. A Form 990 lists those
    over $5,000 to domestic organizations; its grants to individuals and
    abroad, and every grant of a Form 990-EZ filer, are reported as totals
    and can't become edges.
    """

    # The return's own total of grants paid; None if it doesn't give one
    reported: float | None
    # The amounts of the funder's grant edges for the year
    in_graph: float
    # The amounts of its rows in `skipped_grants`
    skipped: float

    @property
    def unlisted(self) -> float | None:
        """
        What the funder reported paying but did not itemize by recipient.
        Roughly: filers total and itemize on different schedules, so a small
        difference either way is normal.
        """
        if self.reported is None:
            return None
        return self.reported - self.in_graph - self.skipped


class SkippedStaff(NamedTuple):
    """A Part VII row, or a people search result, that could not become an edge."""

    organization: Ein
    row: Any
    reason: str


class NetworkBuilder(abc.ABC):
    def get_graph(self): ...


class NetworkXNetworkBuilder(NetworkBuilder):
    graph: nx.MultiDiGraph

    def __init__(self, existing_graph: nx.MultiDiGraph | None = None):
        # An empty graph is falsy, so check for None explicitly
        if existing_graph is None:
            existing_graph = nx.MultiDiGraph()
        if not (existing_graph.is_multigraph() and existing_graph.is_directed()):
            # Any other graph would keep one grant per pair and lose the rest
            raise ValueError("existing_graph must be a networkx.MultiDiGraph")
        self.graph = existing_graph

    def get_graph(self):
        return self.graph


def _is_grant(edge: dict) -> bool:
    return "GrantFunded" in edge.get("__labels__", ())


def _amount(grant, field: str) -> float:
    """A grant row's amount; 0.0 if the row doesn't have one."""
    value = getattr(grant, field, None)
    if value is None or value == "":
        return 0.0
    try:
        amount = float(value)
    except (ValueError, TypeError, OverflowError):
        amount = math.nan
    if not math.isfinite(amount):
        raise ValueError(f"{field} is not a number: {value!r}")
    return amount


def _is_outage(error: Exception) -> bool:
    """Whether an error means the source could not be reached at all."""
    return isinstance(error, httpx.HTTPError) or isinstance(
        error.__cause__, httpx.HTTPError
    )


def _recipient_name(grant) -> str | None:
    get_name = getattr(grant, "get_recipient_name", None)
    return get_name() if get_name else None


class GrantmakerNetworkBuilder(NetworkXNetworkBuilder):
    """
    Follows grants outward from a funder.

    Nodes are organizations, keyed by nine-digit EIN, with:

    - ``name``: from the organization's own return, else from the grant rows
      that name it (the latest year's), else None
    - ``filing`` and ``filing_year``: its return for the latest year this graph
      was built for, or None if no return could be had
    - ``__labels__``: ``{"Organization"}``

    Every row of a funder's grant list (``get_grant_recipients``) that names
    a recipient EIN is one edge, whether or not the recipient has a return of
    its own. Edges are keyed by ``(year, position of the row in the funder's
    grant list)``, so several grants to one recipient are parallel edges and
    the same grant is never added twice. They have ``grant`` (the row),
    ``year``, ``cash``, ``noncash``, ``amount`` (cash plus non-cash), ``memo``
    and ``__labels__``.

    What the graph is missing is recorded in:

    - ``coverage``: ``(ein, year)`` to a ``GrantCoverage``, for each funder
      whose grants were added: what its return says it paid in all, how much
      of that is in the graph, and how much it did not itemize by recipient.
      A Form 990 itemizes only grants over $5,000 to domestic organizations,
      and a Form 990-EZ none, so this can be most of the money.
    - ``skipped_grants``: the listed grants that are not in the graph, because
      the row has no usable recipient EIN (a Form 990-PF never gives one, so
      a private foundation's grants are all here), names the funder itself, or
      has an amount that is not a number.
    - ``unavailable``: ``(ein, year)`` to the exception, for each recipient
      whose return could not be used. It is still a node, but the grants it
      made itself are not in the graph.
    """

    def __init__(
        self,
        client: ProPublicaClient,
        existing_graph: nx.MultiDiGraph | None = None,
        *,
        fetch_leaves: bool | None = None,
    ):
        """
        Args:
            client: Anything with ``get_full_filing(ein, year)``.
            existing_graph: A graph to add to, in place.
            fetch_leaves: Whether to also fetch the returns of the outermost
                recipients, whose own grants aren't followed. Without them
                those nodes have no ``filing`` and are named as their funder
                named them. With them, a depth-2 build from a large funder
                asks for tens of thousands of returns. By default they are
                fetched unless the client is a ProPublicaClient, for which
                every return is a download.
        """
        super().__init__(existing_graph)
        for funder, recipient, key, edge in self.graph.edges(keys=True, data=True):
            keyed_by_year = isinstance(key, tuple) and key[0] == edge.get("year")
            if _is_grant(edge) and not keyed_by_year:
                raise ValueError(
                    f"existing_graph has a grant edge {funder} -> {recipient} "
                    f"keyed {key!r}, not by year and row, so its grants would "
                    "be counted twice; rebuild it with this version"
                )
        self.client = client
        if fetch_leaves is None:
            fetch_leaves = not isinstance(client, ProPublicaClient)
        self.fetch_leaves = fetch_leaves
        self.coverage: dict[tuple[Ein, int], GrantCoverage] = {}
        self.unavailable: dict[tuple[Ein, int], Exception] = {}
        self.skipped_grants: list[SkippedGrant] = []
        self._outages_in_a_row = 0
        # (ein, year) pairs whose return is, or was, a node's `filing`
        self._fetched: set[tuple[Ein, int]] = set()
        # (ein, year) -> recipients, for the orgs whose grants are in the graph
        self._recipients: dict[tuple[Ein, int], list[Ein]] = {}

    def build_network(
        self,
        ein: Ein,
        depth: int,
        year: int | None = None,
        month: int | None = None,
    ):
        """
        Add the grants of an organization, and of those it funds, to the graph.

        Args:
            ein: The funder to start from.
            depth: How many grants away from it to go; 1 is its own grants.
            year: The year whose returns to use, for every organization: the
                calendar year in which the tax period ends, as for
                ``get_full_filing``. Defaults to last year.
            month: The month the starting organization's tax period ends, for
                one that has two periods ending in `year`. A recipient with
                two is recorded in ``unavailable``.

        Raises whatever the client raises if the first organization's return
        can't be fetched. Other failures are recorded in ``unavailable``; those
        that may be temporary are tried again by the next call. When several
        requests in a row fail for want of a connection, the rest of the build
        makes no more.
        """
        root = normalize_ein(ein)
        depth = operator.index(depth)
        if depth < 1:
            raise ValueError(f"depth must be at least 1, not {depth}")
        year = datetime.date.today().year - 1 if year is None else int(year)
        self._outages_in_a_row = 0

        if (root, year) not in self._recipients:
            self._add_grants(root, year, self._fetch(root, year, month))

        # Breadth-first, so each org is reached by its shortest path from the
        # root and only has to be visited once
        queue: deque[tuple[Ein, int]] = deque([(root, depth)])
        seen = {root}
        while queue:
            funder, depth = queue.popleft()
            if not self._expand(funder, year):
                continue
            for recipient in self._recipients[(funder, year)]:
                if recipient in seen:
                    continue
                seen.add(recipient)
                if depth > 1:
                    queue.append((recipient, depth - 1))
                elif self.fetch_leaves and (recipient, year) not in self._fetched:
                    self._try_fetch(recipient, year)

    def _expand(self, ein: Ein, year: int) -> bool:
        """Add an organization's grants to the graph; False if it can't be done."""
        if (ein, year) in self._recipients:
            return True
        node = self.graph.nodes[ein]
        if (ein, year) in self._fetched and node["filing_year"] == year:
            filing = node["filing"]
        else:
            filing = self._try_fetch(ein, year)
        if filing is None:
            return False
        try:
            self._add_grants(ein, year, filing)
        except _EXPECTED_ERRORS as error:
            self.unavailable[(ein, year)] = error
            return False
        return True

    def _try_fetch(self, ein: Ein, year: int) -> FullFiling | None:
        if isinstance(self.unavailable.get((ein, year)), _PERMANENT_ERRORS):
            return None
        if self._outages_in_a_row >= _GIVE_UP_AFTER:
            self.unavailable[(ein, year)] = FilingUnavailableError(
                f"Not asked for: the last {_GIVE_UP_AFTER} requests failed. "
                "Call build_network again once the source can be reached."
            )
            return None
        try:
            filing = self._fetch(ein, year)
        except _EXPECTED_ERRORS as error:
            self.unavailable[(ein, year)] = error
            self._outages_in_a_row = (
                self._outages_in_a_row + 1 if _is_outage(error) else 0
            )
            return None
        self._outages_in_a_row = 0
        return filing

    def _fetch(self, ein: Ein, year: int, month: int | None = None) -> FullFiling:
        if month is None:
            filing = self.client.get_full_filing(ein, year)
        else:
            filing = self.client.get_full_filing(ein, year, month)
        name = filing.get_name()
        self.unavailable.pop((ein, year), None)
        self._fetched.add((ein, year))

        self._add_organization(ein)
        node = self.graph.nodes[ein]
        # The latest year wins, whichever order the years are built in
        if node["filing"] is None or (node.get("filing_year") or 0) <= year:
            node.update(filing=filing, filing_year=year, name=name or node["name"])
        return filing

    def _add_organization(self, ein: Ein):
        node = self.graph.nodes.get(ein, {})
        self.graph.add_node(
            ein,
            filing=node.get("filing"),
            filing_year=node.get("filing_year"),
            name=node.get("name"),
            __labels__=set(node.get("__labels__", ())) | {"Organization"},
        )

    def _add_grants(self, ein: Ein, year: int, filing: FullFiling):
        edges: dict[tuple[Ein, tuple[int, int]], dict] = {}
        skipped = []
        for row, grant in enumerate(filing.get_grant_recipients()):
            try:
                recipient_ein = getattr(grant, "RecipientEIN", None)
                if recipient_ein is None or recipient_ein == "":
                    raise ValueError("No EIN")
                recipient = normalize_ein(recipient_ein)
                if recipient == ein:
                    # Filers do this for recipients that have no EIN of their
                    # own; the money did not go back to the funder
                    raise ValueError("Recipient EIN is the funder's own")
                cash = _amount(grant, "CashGrantAmt")
                noncash = _amount(grant, "NonCashAssistanceAmt")
            except ValueError as error:
                skipped.append(SkippedGrant(ein, year, grant, str(error)))
                continue
            edges[(recipient, (year, row))] = dict(
                grant=grant,
                year=year,
                cash=cash,
                noncash=noncash,
                amount=cash + noncash,
                memo=getattr(grant, "PurposeOfGrantTxt", None),
                __labels__=set(["GrantFunded"]),
            )

        # An existing graph may have been built from another version of this
        # return (an amended one, say). One return's grants replace the other's
        # instead of mixing with them.
        self.graph.remove_edges_from(
            [
                (ein, recipient, key)
                for _, recipient, key, edge in self.graph.out_edges(
                    ein, keys=True, data=True
                )
                if _is_grant(edge)
                and edge["year"] == year
                and (recipient, key) not in edges
            ]
        )
        for (recipient, key), attributes in edges.items():
            if recipient not in self.graph:
                self._add_organization(recipient)
            self.graph.add_edge(ein, recipient, key=key, **attributes)

        recipients = list(dict.fromkeys(recipient for recipient, _ in edges))
        for recipient in recipients:
            self._name_from_grants(recipient)
        self.skipped_grants.extend(skipped)
        self._recipients[(ein, year)] = recipients

        get_grants_paid = getattr(filing, "get_grants_paid", None)
        self.coverage[(ein, year)] = GrantCoverage(
            reported=get_grants_paid() if get_grants_paid else None,
            in_graph=sum(edge["amount"] for edge in edges.values()),
            skipped=sum(self._skipped_amount(s.grant) for s in skipped),
        )

    @staticmethod
    def _skipped_amount(grant) -> float:
        try:
            return _amount(grant, "CashGrantAmt") + _amount(
                grant, "NonCashAssistanceAmt"
            )
        except ValueError:
            return 0.0

    def _name_from_grants(self, ein: Ein):
        """
        Name an organization that has no return as its funders do.

        They can differ, so the choice doesn't depend on which came first: the
        latest year's name, then the one from the funder with the lowest EIN.
        """
        node = self.graph.nodes[ein]
        if node.get("filing") is not None:
            return
        grants = sorted(
            (
                (-key[0], funder, key[1], edge["grant"])
                for funder, _, key, edge in self.graph.in_edges(
                    ein, keys=True, data=True
                )
                if _is_grant(edge)
            ),
            key=lambda grant: grant[:3],
        )
        names = (_recipient_name(grant) for *_, grant in grants)
        node["name"] = next(filter(None, names), node.get("name"))


def _name_words(name: str) -> list[str]:
    """A name's words, without case or punctuation (O'Brien is one word)."""
    return re.findall(r"\w+", re.sub(r"['’]", "", name).casefold())


def _business_name(row) -> str | None:
    """The name on a row whose officer is an organization."""
    name = getattr(row, "BusinessName", None)
    if name is None or isinstance(name, str):
        return name
    lines = (
        getattr(name, field, None)
        for field in ("BusinessNameLine1Txt", "BusinessNameLine2Txt")
    )
    return " ".join(line for line in lines if line)


class StaffNetworkBuilder(NetworkXNetworkBuilder):
    """
    Adds the people on each organization's return (Part VII), then looks for
    other organizations that list someone of the same name.

    A return identifies people by name only, and names are shared, so there is
    one node per person *per organization*: ``person:{ein}:{name}``, with the
    name in lower case without punctuation in the ID, and as filed in ``name``.
    An officer that is itself an organization (an institutional trustee) is a
    ``business:{ein}:{name}`` node labelled ``Business``; people search doesn't
    cover those.

    There are two kinds of edge, and only the first is a fact from a return:

    - organization to person, ``source="filing"``, labelled ``StaffMember``
    - person to another organization, ``source="name search"``, labelled
      ``NameOnlyMatch``. It says only that ProPublica lists someone whose name
      contains the same words there; it may be somebody else. ``matches`` has
      the search results.

    All the returns are read before the first search. If a search fails, no
    more are made and these say what is missing:

    - ``search_error``: the exception, or None
    - ``unsearched_people``: the IDs of the people not searched for. The next
      ``build_network`` carries on with them.

    Also recorded:

    - ``skipped_organizations``: EIN to reason, for organizations whose staff
      are not in the graph because they are not in it or have no return
    - ``skipped_staff``: Part VII rows without a name, and search results that
      match a name but have no usable EIN
    """

    def __init__(
        self,
        client: ProPublicaClient,
        existing_graph: nx.MultiDiGraph | None = None,
        organization_subset: list[Ein] | None = None,
    ):
        super().__init__(existing_graph)
        self.client = client
        self.organization_subset = (
            None
            if organization_subset is None
            else [normalize_ein(ein) for ein in organization_subset]
        )
        self.search_error: Exception | None = None
        self.unsearched_people: list[str] = []
        self.skipped_organizations: dict[Ein, str] = {}
        self.skipped_staff: list[SkippedStaff] = []
        # Search results by name, so that namesakes and later calls reuse them
        self._search_results: dict[str, list] = {}

    def build_network(self):
        # For every org in the network (or the subset if provided),
        # get the staff and add them to the graph
        organizations = self.organization_subset
        if organizations is None:
            organizations = [
                ein
                for ein, node in self.graph.nodes(data=True)
                if "Organization" in node.get("__labels__", set())
            ]
        self.search_error = None
        self.unsearched_people = []
        self.skipped_organizations = {}
        self.skipped_staff = []

        people: dict[str, Ein] = {}
        for ein in organizations:
            if ein not in self.graph:
                self.skipped_organizations[ein] = "not in the graph"
            elif self.graph.nodes[ein].get("filing") is None:
                self.skipped_organizations[ein] = "no filing"
            else:
                for person in self._add_staff(ein):
                    people[person] = ein

        waiting = deque(people)
        while waiting:
            person = waiting[0]
            try:
                results = self._search(self.graph.nodes[person]["name"])
            except _EXPECTED_ERRORS as error:
                self.search_error = error
                self.unsearched_people = list(waiting)
                break
            self._add_name_matches(person, people[person], results)
            waiting.popleft()

    def _add_staff(self, ein: Ein) -> list[str]:
        """Add the people on an organization's return; returns their node IDs."""
        filing = self.graph.nodes[ein]["filing"]
        people = []
        for row in filing.get_compensations():
            name, kind, label = getattr(row, "PersonNm", None), "person", "Person"
            if not name:
                name, kind, label = _business_name(row), "business", "Business"
            words = _name_words(name or "")
            if not words:
                self.skipped_staff.append(SkippedStaff(ein, row, "No name"))
                continue
            node = f"{kind}:{ein}:{' '.join(words)}"
            # Listed twice on one return (two positions, say) is one person
            if node not in self.graph:
                self.graph.add_node(
                    node,
                    filing=filing,
                    name=name,
                    organization=ein,
                    __labels__=set([label]),
                )
            self.graph.add_edge(
                ein,
                node,
                key=_FILING,
                source=_FILING,
                __labels__=set(["StaffMember"]),
            )
            if kind == "person":
                people.append(node)
        return people

    def _search(self, name: str) -> list:
        key = " ".join(_name_words(name))
        if key not in self._search_results:
            self._search_results[key] = self.client.search_people(name)
        return self._search_results[key]

    def _add_name_matches(self, person: str, ein: Ein, results: list):
        words = set(_name_words(self.graph.nodes[person]["name"]))
        matches: dict[Ein, list] = {}
        for result in results:
            if not words <= set(_name_words(result.name)):
                continue
            try:
                result_ein = normalize_ein(result.nonprofit_ein)
            except ValueError as error:
                self.skipped_staff.append(SkippedStaff(ein, result, str(error)))
                continue
            # The org we found this person through is already linked
            if result_ein != ein:
                matches.setdefault(result_ein, []).append(result)

        for result_ein, found in matches.items():
            # Add an edge even if the org was already in the graph: those are
            # the possible links between orgs that share people
            if result_ein not in self.graph:
                self.graph.add_node(
                    result_ein,
                    filing=None,
                    name=found[0].nonprofit,
                    __labels__=set(["Organization"]),
                )
            self.graph.add_edge(
                person,
                result_ein,
                key=_NAME_SEARCH,
                source=_NAME_SEARCH,
                matches=found,
                __labels__=set(["NameOnlyMatch"]),
            )
