# Nonprofit Networks

This codebase is a collection of tools to analyze and understand nonprofit organizations in the United States.

[![Run on colab](https://img.shields.io/badge/Run_on-Colab-Red?style=for-the-badge&logo=google)](https://colab.research.google.com/github/j6k4m8/nonprofit_networks/blob/main/docs/Example-Grassroots.ipynb) [![Static Badge](https://img.shields.io/badge/No_nazis_allowed-yay-green?style=for-the-badge)](https://github.com/j6k4m8/nonprofit_networks/blob/main/LICENSE#L9)

This codebase is separated into three components:

## Nonprofit Search

With huge thanks to [ProPublica](https://www.propublica.org/) for their [Nonprofit Explorer API](https://projects.propublica.org/nonprofits/api/), which provides the search.

```python
from nonprofit_networks import ProPublicaClient

client = ProPublicaClient()
org = client.search("donors trust", state="VA", city="Alexandria").organizations[0]
```

`org.ein` is a nine-digit string (`"522166327"`). The `state` and `city` filters ignore case.

## Nonprofit Filing Details

Returns come from the IRS's own e-file release, not from ProPublica: the client looks the return up in the IRS index and fetches that one return out of the IRS batch zip.

```python
filing = client.get_full_filing(org.ein, 2023)

for comp in filing.get_compensations():
    print(
        f"{comp.get_name():<30} {comp.TitleTxt:<30} "
        f"${comp.ReportableCompFromOrgAmt or 0:>10,.2f} (plus ${comp.OtherCompensationAmt or 0:>10,.2f})"
    )
```

```
Kimberly O Dennis              Chair                          $      0.00 (plus $      0.00)
James Piereson                 Vice Chair                     $      0.00 (plus $      0.00)
Thomas E Beach                 Director                       $      0.00 (plus $      0.00)
George GH Coates Jr            Director                       $      0.00 (plus $      0.00)
Lawson R Bader                 President and CEO              $393,490.00 (plus $ 72,461.00)
Jeffrey C Zysik                CFO, COO and Treasurer         $305,587.00 (plus $ 60,430.00)
Peter A Lipsett                Vice President / Secretary     $227,897.00 (plus $ 54,136.00)
Stephen M Johnson              CTO                            $181,250.00 (plus $ 39,742.00)
Gregory P Conko                Vice President of Programs     $225,392.00 (plus $ 46,106.00)
Lukas C Dwelly                 Philanthropic Advisor          $179,667.00 (plus $ 40,346.00)
Stephanie L Giovanetti         Philanthropic Advisor          $156,175.00 (plus $ 23,164.00)
Christopher D Renner           Controller                     $161,704.00 (plus $ 41,228.00)
Elia J Peterson                Assistant Controller           $115,569.00 (plus $ 25,044.00)
```

```python
filing.get_net_assets()
```

> **$1,289,047,383.00**

### Which return you get

- **`year` is the calendar year in which the tax period ends.** `get_full_filing(ein, 2023)` is the return for calendar 2023, or for a fiscal year ending any time in 2023. Pass `month` only when an organization has two tax periods ending in the same year (the call raises `AmbiguousFilingError` and names them).
- **Forms 990, 990-EZ and 990-PF** are returned by default. A Form 990-T (unrelated business income) covers the same period as the filer's Form 990 and is only returned if you ask: `return_types="990T"`.
- **The latest submission wins.** If a return was amended, you get the amended one.
- `filing.form_type()`, `filing.get_tax_year()` and `filing.get_tax_period_end()` say what came back.

### What a filing can tell you

The getters work for Forms 990, 990-EZ and 990-PF. Where a form has no such part they return an empty list or `None`. Amounts are `float`, or `None` when the filer left the line blank.

| Method                                   | Description                                                                                                         |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `get_name`, `get_ein`                    | The filer                                                                                                           |
| `get_compensations`                      | Officers, directors, trustees and key or highest-paid employees. Use `row.get_name()`: a trustee can be a company   |
| `get_contractor_compensation`            | The highest-paid independent contractors                                                                            |
| `get_grant_recipients`                   | Schedule I Part II for a 990 (domestic organizations, over $5,000); every grant paid during the year for a 990-PF   |
| `get_grants_approved_for_future_payment` | 990-PF grants approved but not yet paid                                                                             |
| `get_grants_to_individuals`              | Schedule I Part III (classes of grants, not named people)                                                           |
| `get_foreign_grants`, `get_foreign_grants_to_individuals` | Schedule F                                                                                         |
| `get_grants_paid`                        | The return's own total of grants paid, which is usually more than the itemized rows add up to                       |
| `get_total_revexp`                       | Total revenue and total expenses                                                                                    |
| `get_net_assets`                         | Net assets or fund balances at the end of the year                                                                  |
| `get_rent_income`                        | Rental properties on a 990-T                                                                                        |
| `get_disregarded_entities`               | Schedule R disregarded entities                                                                                     |
| `get_related_tax_exempt_orgs`            | Schedule R related tax-exempt organizations                                                                         |
| `get_transactions_related_orgs`          | Schedule R transactions with related organizations                                                                  |

A grant row has `RecipientEIN` (may be `None`; a 990-PF never gives one), `CashGrantAmt`, `NonCashAssistanceAmt`, `PurposeOfGrantTxt` and `get_recipient_name()`. For a Form 990, `get_grant_recipients` is not every dollar the organization gave away: grants of $5,000 or less, grants to individuals and grants abroad are reported elsewhere on the return.

Elements the models do not name are still there: `filing.Return.ReturnData.IRS990.PYTotalRevenueAmt`.

### Where the data comes from, and how fresh it is

- The first lookup for a year downloads the IRS index files from that year to the current one (70 to 95 MB each) into the cache directory (`~/.propublica_sdk_files/nonprofit-explorer/cache` unless you pass `cache_directory=`). Each return is then fetched with HTTP Range requests and cached as `irs_returns/{object_id}.xml`.
- **Index files are a snapshot.** The IRS adds to the current year's index all year, but a file already in the cache is never downloaded again on its own, so that a project keeps working from the same data. `client.index_snapshots()` gives each file's date, and `client.download_irs_indices([2026], refresh=True)` fetches a new copy.
- `client.find_filings(ein, year)` lists what the indices have for an organization. Without a year it covers every index since 2017, which is about 720 MB to download the first time. `client.get_filing_by_object_id(object_id)` fetches one specific submission, and `nonprofit_networks.submission_key(object_id)` orders submissions (object IDs do not sort by date as text).

Errors are specific, and all derive from `NonprofitNetworksError`:

| Exception                | Meaning                                                                                                   |
| ------------------------ | --------------------------------------------------------------------------------------------------------- |
| `FilingNotFoundError`    | The index lists no such return. The message says what it does list, and the date of each index searched   |
| `AmbiguousFilingError`   | Several tax periods end in that year; pass `month`                                                        |
| `FilingUnavailableError` | The return is listed but could not be fetched. Possibly temporary                                         |
| `IndexUnavailableError`  | An index file could not be downloaded, or is not an index                                                 |
| `SourceBlockedError`     | ProPublica refused an automated request                                                                   |

Known gaps in what the IRS publishes, which this library cannot fill:

- Index files start in 2017.
- About 254,000 returns submitted in 2020 are in the zips but in no index, so they cannot be looked up by EIN.
- About 152,000 rows of the 2017 index and 12,000 of the 2018 index point at returns that are in no zip.
- Paper-filed returns are not here at all, and churches do not file.

## Network Traversal

### Grantmakers

This tool makes it easy to traverse the network of grantmaking organizations:

```python
from collections import Counter

from nonprofit_networks import GrantmakerNetworkBuilder, ProPublicaClient

client = ProPublicaClient()
org = client.search("donors trust", state="VA", city="Alexandria").organizations[0]

grant_net = GrantmakerNetworkBuilder(client)
grant_net.build_network(org.ein, depth=1, year=2023)
graph = grant_net.graph

received = Counter()
for funder, recipient, grant in graph.edges(data=True):
    received[recipient] += grant["amount"]

for ein, amount in received.most_common(5):
    print(f"${amount:>14,.0f}  {graph.nodes[ein]['name']}")
```

```
$   100,650,000  Dechomai Asset Trust
$    25,000,000  Legion of Christ
$    10,510,292  State Policy Network
$     8,102,500  Catholic University of America
$     6,511,000  Consumers' Research Inc
```

- **Nodes** are organizations, keyed by nine-digit EIN, with `name`, `filing` (`None` if the organization's own return could not be had) and `filing_year`.
- **Every itemized grant that names a recipient EIN is one edge**, whether or not the recipient files a return of its own. Edges have `grant` (the row), `year`, `cash`, `noncash`, `amount` (cash plus non-cash) and `memo`. Several grants to one recipient are parallel edges keyed `(year, row)`, so add them up as above instead of reading the first.
- **`depth`** is how many grants away from the starting organization to go. `depth=2` also fetches every recipient's own return and adds its grants: 634 returns for DonorsTrust in 2023.
- **`year`** means the same as in `get_full_filing`, for every organization in the graph. `month` picks the starting organization's return if it has two tax periods ending that year.
- **`fetch_leaves`** says whether to also fetch the returns of the outermost recipients, whose own grants are not followed. With a `ProPublicaClient` the default is not to (for the depth-2 build above that would be some 49,000 more downloads); those nodes are named as their funder named them and have no `filing`.
- Grant networks contain cycles (A funds B, B funds A), so algorithms that need an acyclic graph will refuse them.

### What a grant network leaves out

A return itemizes only part of what a funder gives away, and the builder records the difference instead of hiding it:

```python
grant_net.coverage         # (ein, year) -> reported, in_graph, skipped and .unlisted, for each funder followed
grant_net.skipped_grants   # itemized rows that could not become an edge, each with its reason
grant_net.unavailable      # (ein, year) -> the error, for recipients whose own return could not be used
```

- **`coverage`** compares the return's own total of grants paid with what is in the graph. A Form 990 itemizes by recipient only its grants over $5,000 to domestic organizations; grants abroad, to individuals and small grants are in the total only, and a Form 990-EZ itemizes nothing. World Vision's 2023 return reports $1.26 billion of grants, of which $117 million can be edges: most of the rest went abroad. Always read `coverage[...].unlisted` before describing a network as what a funder gave.
- **`skipped_grants`** holds rows with no usable recipient EIN, rows that give the funder's own EIN as the recipient's, and rows whose amount is not a number. A Form 990-PF never gives recipient EINs, so a private foundation's grants are all here and its network is a single node. For DonorsTrust in 2023, 769 of 779 itemized grants are edges and ten are skipped for want of an EIN.
- **`unavailable`**: a failure that may be temporary is tried again by the next `build_network` call. When several downloads in a row fail for want of a connection, the rest of that build makes no more requests.

You can render these graphs with, for example,

```python
import matplotlib.pyplot as plt
import networkx as nx

top = [ein for ein, _ in received.most_common(25)]
drawn = graph.subgraph([org.ein, *top])
pos = nx.spring_layout(drawn, seed=0)

plt.figure(figsize=(12, 12))
nx.draw_networkx_nodes(drawn, pos, node_size=[max(received[n], 1e6) / 1e5 for n in drawn])
nx.draw_networkx_edges(drawn, pos, alpha=0.4)
nx.draw_networkx_labels(drawn, pos, labels={n: drawn.nodes[n]["name"] for n in drawn}, font_size=8)
plt.show()
```

To save a graph with `nx.write_graphml`, copy it to plain attributes first: nodes and edges hold filing and grant objects.

### People

`StaffNetworkBuilder` adds the people on each organization's return, then asks ProPublica's people search for other organizations that list the same name.

- A return identifies people by name only, so there is one node per person per organization (`person:{ein}:{name}`). An officer that is itself an organization is a `business:{ein}:{name}` node.
- Organization-to-person edges come from a filing (`source="filing"`). Person-to-other-organization edges (`source="name search"`, labelled `NameOnlyMatch`) say only that someone with the same name is listed there. It may be somebody else.
- ProPublica's website currently refuses automated requests, so the search raises `SourceBlockedError`. The builder records it in `search_error`, lists who was not searched in `unsearched_people`, and still adds everyone named on the returns.

## Development

```bash
uv run pytest                 # offline; never touches the network or your home directory
uv run pytest --run-network   # also the tests that talk to the IRS and ProPublica
NONPROFIT_NETWORKS_RETURNS_DIRS=/path/to/xml uv run pytest tests/test_response_types.py
```

The last one parses every `*.xml` IRS return under the folders you name and checks each getter against a separate reading of the XML.
