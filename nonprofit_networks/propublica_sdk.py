# propublica_sdk.py

import csv
import hashlib
import json
import os
import re
import warnings
from collections.abc import Iterable
from contextlib import suppress
from datetime import datetime
from typing import Any, Dict, List, Optional, Union

import httpx
import numpy as np
import pandas as pd
from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, field_validator

from .errors import (
    AmbiguousFilingError,
    FilingNotFoundError,
    FilingUnavailableError,
    IndexUnavailableError,
    SourceBlockedError,
)
from .irs import (
    FIRST_INDEX_YEAR,
    IRS_XML_BASE_URL,
    BatchZips,
    atomic_path,
    is_missing,
    parse_return,
    request,
    submission_key,
)
from .response_types import FullFiling
from .utils import normalize_ein

_DEFAULT_CONFIG_PATH = os.path.expanduser(
    "~/.propublica_sdk_files/nonprofit-explorer/cache"
)

FORM_TYPES = ("990", "990EZ", "990PF", "990T")
# A Form 990-T (unrelated business income) covers the same tax period as the
# filer's Form 990 but has no grants, officers or balance sheet
DEFAULT_RETURN_TYPES = ("990", "990EZ", "990PF")
# Index files before 2021 split the forms by the kind of filer. The document
# numbers show which form each one is: 93492 is the 990-EZ series, and so on.
_OLD_RETURN_TYPES = {"990O": "990", "990EO": "990EZ", "990PR": "990PF"}

_INDEX_COLUMNS = [
    "RETURN_ID",
    "FILING_TYPE",
    "EIN",
    "TAX_PERIOD",
    "SUB_DATE",
    "TAXPAYER_NAME",
    "RETURN_TYPE",
    "DLN",
    "OBJECT_ID",
]


# A corrected return is usually sent within days of the first, and the day in
# an object ID can be up to two weeks later than the return's own timestamp,
# so copies this close together are ordered by that timestamp instead
_RESUBMISSION_WINDOW_DAYS = 20


def _current_year() -> int:
    return datetime.now().year


def _write_atomically(path: str, content: bytes) -> None:
    with atomic_path(path) as tmp_path, open(tmp_path, "wb") as f:
        f.write(content)


def _index_problem(path: str) -> str | None:
    """Why a file is not a complete IRS index, or None if it is one."""
    with open(path, "rb") as f:
        header = f.readline().decode("utf-8", errors="replace").strip()
        if header.split(",")[: len(_INDEX_COLUMNS)] != _INDEX_COLUMNS:
            return f"it starts with {header[:60]!r} instead of the index header"
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 65536))
        tail = f.read()
    last_row = tail.decode("utf-8", errors="replace").splitlines()[-1]
    if not tail.endswith(b"\n") or len(next(csv.reader([last_row]))) != len(
        header.split(",")
    ):
        return "it is cut off in the middle of a row"
    return None


def _is_challenge(response: httpx.Response) -> bool:
    """Whether a website answered with a bot check instead of its content."""
    return (
        response.status_code == 403
        or "cf-mitigated" in response.headers
        or "<title>Just a moment" in response.text
    )


def _same_text(a: str | None, b: str | None) -> bool:
    return (a or "").strip().casefold() == (b or "").strip().casefold()


class Organization(BaseModel):
    # Nine digits, so that it compares equal to EINs from every other source
    ein: str
    name: str
    city: Optional[str] = None
    state: Optional[str] = None
    ntee_code: Optional[str] = None
    score: Optional[float] = None

    @field_validator("ein", mode="before")
    @classmethod
    def _nine_digits(cls, v):
        # ProPublica sends a number, which has lost its leading zeros. That can
        # be more than the one that normalize_ein restores (EIN 000883682).
        digits = str(v).strip().replace("-", "")
        if not re.fullmatch(r"[0-9]{1,9}", digits):
            raise ValueError(f"Invalid EIN: {v!r}")
        return digits.zfill(9)


class Filing(BaseModel):
    """
    One filing as ProPublica lists it. The fields ProPublica adds for filings
    it has extracted (totrevenue, totfuncexpns, totassetsend, ...) are kept as
    attributes under its names; filings it only has as a PDF don't have them.
    """

    model_config = ConfigDict(extra="allow")

    tax_prd_yr: int
    tax_prd: int
    pdf_url: Optional[str] = None
    formtype: Optional[int] = None
    formtype_str: Optional[str] = None
    updated: Optional[str] = None


class SearchResponse(BaseModel):
    total_results: int
    organizations: list[Organization]
    num_pages: int
    cur_page: int
    per_page: int
    search_query: Optional[str] = None


# Define a new Pydantic model for the scraped data
class Person(BaseModel):
    name: str
    year: Optional[int | str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    title: Optional[str] = None
    nonprofit: Optional[str] = None
    nonprofit_ein: Optional[str] = None


class ProPublicaClient:
    BASE_URL = "https://projects.propublica.org/nonprofits/api/v2"
    PEOPLE_SEARCH_URL = "https://projects.propublica.org/nonprofits/name_search/index"
    IRS_BASE_URL = IRS_XML_BASE_URL

    def __init__(
        self,
        cache_directory: Optional[str] = None,
        download_xml_indices: bool = False,
        debug: bool = False,
        http_client: Optional[httpx.Client] = None,
    ):
        """
        Initializes the ProPublica SDK instance.

        Arguments:
            cache_directory (Optional[str]): The directory path where cache files will be stored.
                                          If not provided, defaults to ~/.propublica_sdk_files/nonprofit-explorer/cache.
                                          The directory will be created if it does not exist.
            download_xml_indices (bool): Whether to download IRS XML indices during initialization.
                                      If False, indices can be downloaded later using download_irs_indices().
            debug (bool): Whether to enable debug mode for the SDK.
            http_client (Optional[httpx.Client]): The client to send every request with, for example
                                      one with a proxy, or with a fake transport in tests.
        """
        self.cache_directory = cache_directory or _DEFAULT_CONFIG_PATH
        os.makedirs(self.cache_directory, exist_ok=True)
        # Set before downloading, which logs through self._debug
        self.debug = debug
        self._http = http_client or httpx.Client(
            timeout=httpx.Timeout(30.0, read=120.0)
        )
        # year -> (file version, index, row numbers sorted by EIN, those EINs)
        self._index_cache = {}
        self._unpublished_years: set[int] = set()
        self._zips = BatchZips(
            self._http,
            os.path.join(self.cache_directory, "irs_zip_directories"),
            self.IRS_BASE_URL,
            self._debug,
        )
        if download_xml_indices:
            self.download_irs_indices()

    def _debug(self, *args, **kwargs):
        if self.debug:
            print(*args, **kwargs)

    def sample_from_irs_indices(
        self,
        count: int,
        years: Optional[Iterable[int]] = None,
        random_state: Any = None,
    ) -> pd.DataFrame:
        """
        Sample a specified number of records from the IRS indices.

        Args:
            count: The number of records to sample.
            years: Optional list of years to sample from. If None, samples from all available years.
            random_state: Seed for the sample, as in pandas.DataFrame.sample.

        Returns:
            A DataFrame containing the sampled records, with the index each came
            from in INDEX_YEAR.

        Raises:
            IndexUnavailableError: The IRS has no index for one of `years`.
        """
        frames = []
        for year in self._index_years() if years is None else years:
            index = self._get_index_data(year)
            if not index.empty:
                frames.append(index.assign(INDEX_YEAR=int(year)))
            elif years is not None:
                raise IndexUnavailableError(f"The IRS has no index for {year}")
        return pd.concat(frames, ignore_index=True).sample(
            n=count, random_state=random_state
        )

    @staticmethod
    def _index_years(first: int = FIRST_INDEX_YEAR) -> range:
        return range(max(first, FIRST_INDEX_YEAR), _current_year() + 1)

    def _index_path(self, year: int) -> str:
        return os.path.join(
            self.cache_directory, "irs_indices", f"index_{int(year)}.csv"
        )

    def download_irs_indices(
        self, years: Optional[Iterable[int]] = None, refresh: bool = False
    ) -> None:
        """
        Downloads IRS index files.

        The IRS adds to the current year's index all year. Files already in the
        cache are nevertheless left alone unless `refresh` is set, so that a
        project keeps working from one snapshot; index_snapshots() gives the
        date of each.

        Args:
            years: Optional list of years to download. If None, every year from 2017, the first the IRS serves.
            refresh: Download again the files that are already in the cache.

        Raises:
            IndexUnavailableError: A file could not be downloaded or is not an
                index. A year the IRS has not published is skipped instead.
            PermissionError: `refresh` is set for a file that is read-only.
        """
        for year in map(int, self._index_years() if years is None else years):
            path = self._index_path(year)
            if os.path.exists(path):
                if not refresh:
                    continue
                if not os.access(path, os.W_OK):
                    raise PermissionError(
                        f"{path} is read-only, so it was not refreshed"
                    )
            self._download_index(year, path)

    def _download_index(self, year: int, path: str) -> None:
        url = f"{self.IRS_BASE_URL}/{year}/index_{year}.csv"
        self._debug(f"Downloading IRS index for {year} at {url}")

        def save(response: httpx.Response) -> bool:
            # A plain 404 is not how the IRS says that an index doesn't exist
            if is_missing(response) and (
                response.is_redirect or year >= _current_year()
            ):
                return False
            if response.status_code != 200:
                raise IndexUnavailableError(f"HTTP {response.status_code} for {url}")
            with atomic_path(path) as tmp_path:
                with open(tmp_path, "wb") as f:
                    for chunk in response.iter_bytes():
                        f.write(chunk)
                if problem := _index_problem(tmp_path):
                    raise IndexUnavailableError(
                        f"{url} did not return an IRS index: {problem}"
                    )
            return True

        try:
            published = request(self._http, "GET", url, save)
        except httpx.HTTPError as e:
            raise IndexUnavailableError(
                f"Could not download the {year} IRS index: {type(e).__name__}: {e}"
            ) from e
        if published:
            self._unpublished_years.discard(year)
            return
        self._unpublished_years.add(year)
        if FIRST_INDEX_YEAR <= year < _current_year():
            warnings.warn(
                f"The IRS no longer serves an index for {year}: returns released "
                "that year can't be found",
                stacklevel=3,
            )

    def index_snapshots(self) -> Dict[int, datetime]:
        """
        When each IRS index file in the cache was downloaded (its modification
        time), by year. Returns released after that date are not in it.
        """
        folder = os.path.join(self.cache_directory, "irs_indices")
        names = os.listdir(folder) if os.path.isdir(folder) else []
        return {
            int(match[1]): datetime.fromtimestamp(
                os.path.getmtime(os.path.join(folder, match[0]))
            ).astimezone()
            for name in sorted(names)
            if (match := re.fullmatch(r"index_(\d{4})\.csv", name))
        }

    def _scrape_people_page(self, query: str, page: int = 1) -> List[Person]:
        """
        Scrape people from the ProPublica website using BeautifulSoup.

        TODO: Horrible. Horrible horrible. BS4 BS. Terrible HTML parsing.
        I would love if someone could figure out a better way to do this.

        Args:
            query (str): The search query string.

        Returns:
            List[Person]: A list of Person objects containing the scraped data.
        """
        self._debug(f"Scraping people for {query!r}, page {page}")
        response = self._http.get(
            self.PEOPLE_SEARCH_URL,
            params={"q": query, "page": page},
            follow_redirects=True,
        )
        if _is_challenge(response):
            raise SourceBlockedError(
                "ProPublica's website refuses automated requests "
                f"(HTTP {response.status_code}), so people can't be searched. "
                "Its API has no people search."
            )
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")
        people = []

        # Example parsing logic (adjust based on actual HTML structure)
        for person in soup.select(".result-row"):
            name = person.select_one(".result-item__hed")
            if name is None:
                warnings.warn(
                    f"Skipped a people search result without a name: {query!r}"
                )
                continue
            name = name.text.strip()

            # "City, ST • 2023"; either half may be absent
            place = person.select_one(".nowrap.text-sub")
            place, _, year = (place.text if place else "").partition("•")
            year = int(year) if year.strip().isdecimal() else None
            city, state, *_ = [part.strip() or None for part in place.split(",")] + [
                None
            ]

            title = person.select_one(".margin-right")
            nonprofit = nonprofit_ein = None
            if title:
                link = title.select_one("a")
                title = title.text.strip().split("at\n")[0].strip()
                if link:
                    nonprofit = link.text.strip().split("\n")[0].strip()
                    ein = re.search(r"organizations/(\d{1,9})(?!\d)", link["href"])
                    nonprofit_ein = ein[1].zfill(9) if ein else None

            people.append(
                Person(
                    name=name,
                    year=year,
                    city=city,
                    state=state,
                    title=title,
                    nonprofit=nonprofit,
                    nonprofit_ein=nonprofit_ein,
                )
            )

        return people

    def search_people(
        self,
        query: str,
        state: str | None = None,
        city: str | None = None,
        nonprofit_ein: str | None = None,
        year: int | None = None,
        max_pages: int = 40,
    ) -> List[Person]:
        """
        Search for people in the ProPublica database.

        Args:
            query (str): The search query string.
            state (str, optional): The state to filter results by.
            city (str, optional): The city to filter results by.
            nonprofit_ein (str, optional): The EIN of the nonprofit to filter results by.
            year (int, optional): The year to filter results by.
            max_pages (int): Pages of results to read at most; warns if there are more.

        Returns:
            List[Person]: A list of Person objects containing the search results.

        Raises:
            SourceBlockedError: ProPublica's website refused the request.
        """
        if nonprofit_ein is not None:
            nonprofit_ein = normalize_ein(nonprofit_ein)

        people: List[Person] = []
        previous = None
        for page in range(1, max_pages + 1):
            results = self._scrape_people_page(query, page)
            # Past the end a site may repeat its last page
            if not results or results == previous:
                break
            people.extend(results)
            previous = results
        else:
            warnings.warn(
                f"Stopped after {max_pages} pages of people named {query!r}; "
                "there may be more (max_pages=)",
                stacklevel=2,
            )

        # Filter by state, city, and nonprofit EIN if provided
        return [
            person
            for person in people
            if (not state or _same_text(person.state, state))
            and (not city or _same_text(person.city, city))
            and (nonprofit_ein is None or person.nonprofit_ein == nonprofit_ein)
            and (not year or person.year == int(year))
        ]

    def _load_index(self, year: int) -> tuple | None:
        """The _index_cache entry for a year, or None if the IRS has no index."""
        year = int(year)
        path = self._index_path(year)
        if not os.path.exists(path):
            if year in self._unpublished_years:
                return None
            self._debug(f"Index file not found for {year}, downloading...")
            self.download_irs_indices([year])
            if not os.path.exists(path):
                return None

        stat = os.stat(path)
        version = (stat.st_mtime_ns, stat.st_size)
        cached = self._index_cache.get(year)
        if cached and cached[0] == version:
            return cached

        problem = _index_problem(path)
        if problem is None:
            try:
                # Read IDs as strings so EINs keep their leading zeros, and the
                # form so that "990" is never a number
                df = pd.read_csv(
                    path, dtype={"EIN": str, "OBJECT_ID": str, "RETURN_TYPE": str}
                )
                df["EIN"] = df["EIN"].str.zfill(9)
                df["TAX_PERIOD"] = df["TAX_PERIOD"].astype(int)
                eins = df["EIN"].astype(int).to_numpy()
            except ValueError as e:
                problem = str(e)
        if problem is not None:
            raise IndexUnavailableError(
                f"{path} is not a complete IRS index: {problem}. Download it again "
                f"with download_irs_indices([{year}], refresh=True)"
            )
        order = np.argsort(eins, kind="stable")
        self._index_cache[year] = (version, df, order, eins[order])
        return self._index_cache[year]

    def _get_index_data(self, year: int) -> pd.DataFrame:
        """
        Get the index data for a specific year, loading from cache if available.
        Empty if the IRS has not published an index for that year.
        """
        entry = self._load_index(year)
        return pd.DataFrame() if entry is None else entry[1]

    def find_filings(
        self,
        ein: Union[str, int],
        year: Union[int, str, None] = None,
        month: Union[int, str, None] = None,
        return_types: Union[str, Iterable[str], None] = DEFAULT_RETURN_TYPES,
    ) -> pd.DataFrame:
        """
        Find an organization's returns in the IRS index.

        Args:
            ein: The Employer Identification Number
            year: The calendar year in which the tax period ends. If None, every year.
            month: The month in which the tax period ends.
            return_types: The forms to include, out of "990", "990EZ", "990PF" and
                "990T". If None, all of them.

        Returns:
            The matching index rows, oldest submission first (see submission_key),
            with the year of the index each is in as INDEX_YEAR. RETURN_TYPE uses
            the four names above also for years in which the index has others.
        """
        ein = normalize_ein(ein)
        year, month = self._check_period(year, month)
        return_types = self._check_return_types(return_types)

        found = self._index_rows(ein, year or FIRST_INDEX_YEAR)
        keep = found.RETURN_TYPE.isin(return_types)
        if year is not None:
            # A few index rows give the period as a bare year
            bare_year = found.TAX_PERIOD < 10000
            keep &= (found.TAX_PERIOD // 100).where(
                ~bare_year, found.TAX_PERIOD
            ) == year
        if month is not None:
            keep &= found.TAX_PERIOD % 100 == month
        found = found[keep]
        order = sorted(
            found.index, key=lambda i: (*submission_key(found.OBJECT_ID[i]), i)
        )
        return found.loc[order].reset_index(drop=True)

    def _index_rows(self, ein: str, first_year: int) -> pd.DataFrame:
        """
        Every row for an EIN in the indices from `first_year` to today. A return
        is released in the year its period ends (13%), the next year (82%) or
        later (5%).
        """
        frames = []
        for year in self._index_years(first_year):
            entry = self._load_index(year)
            if entry is None:
                continue
            _, index, order, sorted_eins = entry
            start, end = np.searchsorted(sorted_eins, [int(ein), int(ein) + 1])
            if start < end:
                frames.append(index.iloc[order[start:end]].assign(INDEX_YEAR=year))
        if not frames:
            return pd.DataFrame(columns=[*_INDEX_COLUMNS, "XML_BATCH_ID", "INDEX_YEAR"])
        found = pd.concat(frames, ignore_index=True)
        if "XML_BATCH_ID" not in found:
            found["XML_BATCH_ID"] = None
        found["RETURN_TYPE"] = found.RETURN_TYPE.replace(_OLD_RETURN_TYPES)
        return found

    @staticmethod
    def _check_period(year, month) -> tuple[int | None, int | None]:
        year = None if year is None else int(year)
        month = None if month is None else int(month)
        if month is not None:
            if year is None:
                raise ValueError("month needs a year")
            if not 1 <= month <= 12:
                raise ValueError(f"month must be 1 to 12, not {month}")
        if year is not None and not 1900 <= year <= 2100:
            raise ValueError(f"year must be a four-digit year, not {year}")
        return year, month

    @staticmethod
    def _check_return_types(return_types) -> tuple[str, ...]:
        if return_types is None:
            return FORM_TYPES
        if isinstance(return_types, str):
            return_types = (return_types,)
        return_types = tuple(return_types)
        if not return_types or not set(return_types) <= set(FORM_TYPES):
            raise ValueError(
                f"return_types must be among {FORM_TYPES}, not {return_types}"
            )
        return return_types

    def get_full_filing(
        self,
        ein: Union[str, int],
        year: Union[int, str],
        month: Union[int, str, None] = None,
        as_json: bool = False,
        *,
        return_types: Union[str, Iterable[str], None] = DEFAULT_RETURN_TYPES,
    ) -> Union[FullFiling, Dict[str, Any]]:
        """
        Get the complete filing data for an organization, including the full XML content.
        Looks the return up in the IRS index and downloads it if it is not in the cache.
        If the return was filed more than once (amended), the latest submission is returned.

        Args:
            ein: The Employer Identification Number
            year: The calendar year (YYYY) in which the tax period ends. A calendar-year
                filer's 2023 return covers January to December 2023; for a fiscal year
                from July 2022 to June 2023 it is also 2023.
            month: The month (MM) in which the tax period ends. Only needed if the
                organization has several tax periods ending in that year.
            as_json: Return the parsed XML as a dict instead of a FullFiling.
            return_types: The forms to accept, out of "990", "990EZ", "990PF" and "990T".

        Returns:
            FullFiling object
            Dict containing the parsed XML data if as_json is True

        Raises:
            FilingNotFoundError: The index lists no such return.
            AmbiguousFilingError: Several tax periods end in that year; pass `month`.
            FilingUnavailableError: The index lists the return, but it can't be fetched.
            IndexUnavailableError: An index file could not be downloaded.
        """
        ein = normalize_ein(ein)
        year, month = self._check_period(year, month)
        if year is None:
            raise ValueError("year is required")
        return_types = self._check_return_types(return_types)

        filings = self.find_filings(ein, year, month, return_types)
        if filings.empty:
            raise FilingNotFoundError(
                self._not_found_message(ein, year, month, return_types)
            )
        periods = sorted(filings.TAX_PERIOD.unique())
        if len(periods) > 1:
            listed = ", ".join(self._format_period(p) for p in periods)
            raise AmbiguousFilingError(
                f"EIN {ein} has {len(periods)} tax periods ending in {year}: {listed}. "
                "Pass month= to pick one."
            )
        forms = sorted(set(filings.RETURN_TYPE))
        if "990T" in forms and len(forms) > 1:
            # Not two versions of one return, so "the latest" would be arbitrary
            raise AmbiguousFilingError(
                f"EIN {ein} filed Forms {' and '.join(forms)} for "
                f"{self._format_period(periods[0])}, and a Form 990-T is a separate "
                "return. Pass return_types= to pick one."
            )
        parsed = self._load_latest(filings)
        return parsed if as_json else FullFiling(**parsed)

    def get_filing_by_object_id(
        self,
        object_id: str,
        as_json: bool = False,
        *,
        index_year: Optional[int] = None,
        batch_id: Optional[str] = None,
    ) -> Union[FullFiling, Dict[str, Any]]:
        """
        Get one specific submission, for callers that keep their own list of returns.

        Args:
            object_id: The IRS object ID (18 digits)
            as_json: Return the parsed XML as a dict instead of a FullFiling.
            index_year: The year of the index that lists it. If None, the indices are
                searched for it, unless the return is in the cache.
            batch_id: The XML_BATCH_ID in that index, if known. Saves some requests.

        Raises:
            FilingNotFoundError: No index lists this object ID.
            FilingUnavailableError: The return can't be fetched.
        """
        object_id = str(object_id)
        submitted_year, _ = submission_key(object_id)
        parsed = self._read_saved_return(object_id)
        if parsed is None and index_year is not None:
            parsed = self._fetch_return(object_id, int(index_year), batch_id)
        elif parsed is None:
            parsed = self._load_return(self._find_object_id(object_id, submitted_year))
        return parsed if as_json else FullFiling(**parsed)

    def _find_object_id(self, object_id: str, submitted_year: int) -> pd.Series:
        for year in self._index_years(submitted_year):
            index = self._get_index_data(year)
            if not index.empty:
                rows = index[index.OBJECT_ID == object_id]
                if not rows.empty:
                    return rows.assign(INDEX_YEAR=year).iloc[0]
        raise FilingNotFoundError(
            f"No IRS index lists object ID {object_id}. "
            + self._searched_message(submitted_year)
        )

    def _load_latest(self, filings: pd.DataFrame) -> Dict[str, Any]:
        """The parsed XML of the last submission among rows from find_filings."""
        keys = [submission_key(object_id) for object_id in filings.OBJECT_ID]
        newest = keys[-1]
        same_day = filings[[key == newest for key in keys]]

        def days(key: tuple[int, int]) -> int:
            return key[0] * 366 + key[1]

        close = filings[
            [days(newest) - days(key) <= _RESUBMISSION_WINDOW_DAYS for key in keys]
        ]
        if len(close) == 1:
            return self._load_return(close.iloc[0])

        # Only the returns' own timestamps tell which of these came last
        candidates = []
        for _, row in close.iloc[::-1].iterrows():
            is_newest = submission_key(row.OBJECT_ID) == newest
            try:
                parsed = self._load_return(row)
            except FilingUnavailableError:
                if is_newest:
                    raise
                # An earlier copy that can't be read can't be compared
                continue
            header = parsed["Return"].get("ReturnHeader") or {}
            try:
                submitted = datetime.fromisoformat(header["ReturnTs"]).timestamp()
            except (KeyError, TypeError, ValueError):
                if not is_newest:
                    continue
                if len(same_day) > 1:
                    raise AmbiguousFilingError(
                        f"EIN {row.EIN} submitted {len(same_day)} returns for "
                        f"{self._format_period(row.TAX_PERIOD)} on the same day and "
                        f"{row.OBJECT_ID} has no usable ReturnTs. Pick one with "
                        f"get_filing_by_object_id: {', '.join(same_day.OBJECT_ID)}"
                    ) from None
                # Nothing to compare it by, so the object ID's day stands
                return parsed
            # Two copies sent in the same second are told apart by nothing else
            candidates.append(
                (submitted, submission_key(row.OBJECT_ID), row.OBJECT_ID, parsed)
            )
        return max(candidates, key=lambda candidate: candidate[:3])[3]

    @staticmethod
    def _format_period(period: int) -> str:
        if period < 10000:
            return str(period)
        return f"{period // 100}-{period % 100:02d}"

    def _not_found_message(self, ein, year, month, return_types) -> str:
        period = str(year) if month is None else f"{year}-{month:02d}"
        rows = self._index_rows(ein, year)
        listed = ", ".join(
            f"{self._format_period(period)} (Form {form})"
            for period, form in sorted(
                set(zip(rows.TAX_PERIOD, rows.RETURN_TYPE)), reverse=True
            )
        )
        return (
            f"The IRS indices list no Form {' / '.join(return_types)} for EIN {ein} "
            f"with a tax period ending in {period}. For this EIN the index files "
            f"from {year} on list: {listed or 'no return at all'}. "
            + self._searched_message(year)
        )

    def _searched_message(self, first_year: int) -> str:
        """Which index files a search from `first_year` on covers, and their dates."""
        years = self._index_years(first_year)
        if not years:
            return (
                f"No index file covers {first_year} yet: the IRS releases a return "
                "in the year its tax period ends, or later."
            )
        snapshots = self.index_snapshots()
        searched = [
            f"{year} (downloaded {snapshots[year]:%Y-%m-%d})"
            for year in years
            if year in snapshots
        ]
        message = f"Index files searched: {', '.join(searched) or 'none'}."
        if missing := [str(year) for year in years if year not in snapshots]:
            message += f" The IRS has not published: {', '.join(missing)}."
        if first_year < FIRST_INDEX_YEAR:
            message += (
                f" Returns released before {FIRST_INDEX_YEAR} are not available "
                "from the IRS."
            )
        if first_year in (2018, 2019, 2020):
            message += (
                " The IRS indices also leave out some 250,000 returns submitted "
                "in 2020."
            )
        if searched:
            message += (
                " Returns released after those dates are found once you refresh: "
                f"download_irs_indices([{max(y for y in years if y in snapshots)}], "
                "refresh=True)."
            )
        return message

    def _saved_return_path(self, object_id: str) -> str:
        return os.path.join(self.cache_directory, "irs_returns", f"{object_id}.xml")

    @staticmethod
    def _header_mismatch(parsed: Dict[str, Any], row: pd.Series) -> str | None:
        """How a return's own header contradicts its index row, or None."""
        header = parsed["Return"].get("ReturnHeader")
        header = header if isinstance(header, dict) else {}
        filer = header.get("Filer")
        found = {
            "EIN": filer.get("EIN") if isinstance(filer, dict) else None,
            "tax period": str(header.get("TaxPeriodEndDt") or "").replace("-", "")[:6],
            "form": header.get("ReturnTypeCd"),
        }
        listed = {
            "EIN": row.EIN,
            "tax period": str(row.TAX_PERIOD),
            "form": _OLD_RETURN_TYPES.get(row.RETURN_TYPE, row.RETURN_TYPE),
        }
        if not re.fullmatch(r"\d{4}(0[1-9]|1[0-2])", listed["tax period"]):
            # A few index rows give a bare year or a month that doesn't exist
            del listed["tax period"]
        for field, value in found.items():
            if value and field in listed and value != listed[field]:
                return f"its {field} is {value}, the index says {listed[field]}"
        return None

    def _read_saved_return(
        self, object_id: str, row: Optional[pd.Series] = None
    ) -> Dict[str, Any] | None:
        """The parsed return from the cache, or None if it has to be fetched."""
        path = self._saved_return_path(object_id)
        if not os.path.exists(path):
            return None
        with open(path, "rb") as f:
            parsed = parse_return(f.read())
        if parsed is None:
            problem = "it is not a return"
        else:
            problem = None if row is None else self._header_mismatch(parsed, row)
        if problem:
            self._debug(f"Discarding {path}: {problem}")
            return None
        return parsed

    def _load_return(self, row: pd.Series) -> Dict[str, Any]:
        """The parsed XML of the return in one index row."""
        parsed = self._read_saved_return(row.OBJECT_ID, row)
        if parsed is None:
            parsed = self._fetch_return(
                row.OBJECT_ID, int(row.INDEX_YEAR), row.get("XML_BATCH_ID"), row
            )
        return parsed

    def _fetch_return(
        self,
        object_id: str,
        index_year: int,
        batch_id: Optional[str] = None,
        row: Optional[pd.Series] = None,
    ) -> Dict[str, Any]:
        """Fetch a return from the IRS and save it in the cache."""
        content = self._zips.fetch(object_id, index_year, batch_id)
        parsed = parse_return(content)
        if parsed is None:
            raise FilingUnavailableError(
                f"The IRS file for return {object_id} does not parse as a return"
            )
        if row is not None and (problem := self._header_mismatch(parsed, row)):
            raise FilingUnavailableError(
                f"The IRS file for return {object_id} is not the one listed: {problem}"
            )
        try:
            _write_atomically(self._saved_return_path(object_id), content)
        except OSError as e:
            # A read-only or full cache costs speed, not the return
            warnings.warn(
                f"Return {object_id} could not be saved in the cache ({e}); "
                "it will be fetched again next time",
                stacklevel=2,
            )
        return parsed

    def _get_cache_path(self, endpoint: str, params: Dict[str, Any]) -> str:
        # hash() of a str changes between Python processes, so use a stable digest
        params_digest = hashlib.sha256(
            json.dumps(params, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        # Endpoints like "organizations/{ein}.json" contain slashes
        safe_endpoint = endpoint.replace("/", "_")
        filename = f"{safe_endpoint}_{params_digest}.json"
        return os.path.join(self.cache_directory, filename)

    def _get(
        self, endpoint: str, params: Dict[str, Any], refresh: bool = False
    ) -> Dict[str, Any]:
        cache_path = self._get_cache_path(endpoint, params)
        if not refresh and os.path.exists(cache_path):
            # An interrupted write by an earlier version leaves half a file
            with suppress(ValueError), open(cache_path, "rb") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
            self._debug(f"Discarding unreadable cache file {cache_path}")

        response = self._http.get(f"{self.BASE_URL}/{endpoint}", params=params)
        if response.status_code == 403:
            raise SourceBlockedError(f"ProPublica's API refused {response.url}")
        response.raise_for_status()
        data = response.json()
        _write_atomically(cache_path, json.dumps(data).encode("utf-8"))
        return data

    def _paginated_search(
        self, query: str, page: int = 0, refresh: bool = False
    ) -> SearchResponse:
        """
        Search for a query in the ProPublica database.

        Args:
            query (str): The search query string.
            page (int, optional): The page number of results to retrieve. Defaults to 0.
            refresh (bool, optional): Ask again even if the answer is in the cache.

        Returns:
            SearchResponse: An object containing the search results.
        """
        params = {"q": query, "page": page}
        try:
            data = self._get("search.json", params, refresh)
        except httpx.HTTPStatusError as e:
            # The API answers a search with no results with a 404, but the body
            # is still a normal (empty) search response
            try:
                data = e.response.json()
            except ValueError:
                raise e from None
            if e.response.status_code != 404 or "organizations" not in data:
                raise
        return SearchResponse(**data)

    def search(
        self,
        query: str,
        state: str | None = None,
        city: str | None = None,
        refresh: bool = False,
    ) -> SearchResponse:
        """
        Search for a query in the ProPublica database.

        Args:
            query (str): The search query string.
            state (str, optional): Only keep organizations in this state ("VA").
            city (str, optional): Only keep organizations in this city.
            refresh (bool, optional): Ask again even if the answer is in the cache.

        Returns:
            SearchResponse: An object containing the search results. With `state`
                or `city`, total_results counts the organizations that were kept.
        """
        results = self._paginated_search(query, 0, refresh)
        for page in range(1, results.num_pages):
            next_results = self._paginated_search(query, page, refresh)
            results.organizations.extend(next_results.organizations)
            results.cur_page = page

        # Filter by state and city if provided
        if state or city:
            results.organizations = [
                org
                for org in results.organizations
                if (not state or _same_text(org.state, state))
                and (not city or _same_text(org.city, city))
            ]
            results.total_results = len(results.organizations)

        return results

    def get_filings(self, ein: str | int, refresh: bool = False) -> list[Filing]:
        """
        Get a list of tax filings for an organization by EIN.

        Args:
            ein (str): The Employer Identification Number of the organization
            refresh (bool, optional): Ask again even if the answer is in the cache.

        Returns:
            list[Filing]: A list of Filing objects containing information about each
                tax filing, newest tax period first. Filings that ProPublica only
                has as a PDF are included, without its financial fields.
        """
        data = self._get(f"organizations/{normalize_ein(ein)}.json", {}, refresh)
        filings = [
            Filing(**filing)
            for key in ("filings_with_data", "filings_without_data")
            for filing in data.get(key) or []
        ]
        return sorted(filings, key=lambda filing: filing.tax_prd, reverse=True)
