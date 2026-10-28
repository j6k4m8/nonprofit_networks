# propublica_sdk.py

import os
import json
import hashlib
import time
import httpx
import re
import zipfile
import pandas as pd
from io import BytesIO
from datetime import datetime
import xml.parsers.expat
from typing import Optional, Dict, Any, List, Union
from pydantic import BaseModel
import xmltodict
from bs4 import BeautifulSoup  # Import BeautifulSoup
from .response_types import FullFiling
from .utils import normalize_ein

_DEFAULT_CONFIG_PATH = os.path.expanduser(
    "~/.propublica_sdk_files/nonprofit-explorer/cache"
)


def _write_atomically(path: str, content: bytes) -> None:
    """
    Write to a temporary file and then rename it into place, so that an
    interrupted download never leaves a truncated file in the cache.
    """
    tmp_path = f"{path}.part"
    with open(tmp_path, "wb") as f:
        f.write(content)
    os.replace(tmp_path, path)


class Organization(BaseModel):
    ein: int
    name: str
    city: Optional[str] = None
    state: Optional[str] = None
    ntee_code: Optional[str] = None
    score: Optional[float] = None


class Filing(BaseModel):
    tax_prd_yr: int
    tax_prd: int
    pdf_url: Optional[str] = None
    formtype: int
    updated: str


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
    IRS_BASE_URL = "https://apps.irs.gov/pub/epostcard/990/xml"

    def __init__(
        self,
        cache_directory: Optional[str] = None,
        download_xml_indices: bool = False,
        debug: bool = False,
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
        """
        self.cache_directory = cache_directory or _DEFAULT_CONFIG_PATH
        os.makedirs(self.cache_directory, exist_ok=True)
        self._index_cache = {}  # Cache for loaded indices
        # Set before downloading, which logs through self._debug
        self.debug = debug
        if download_xml_indices:
            self.download_irs_indices()

    def _debug(self, *args, **kwargs):
        if self.debug:
            print(*args, **kwargs)

    def sample_from_irs_indices(
        self, count: int, years: Optional[List[int]] = None
    ) -> pd.DataFrame:
        """
        Sample a specified number of records from the IRS indices.

        Args:
            count: The number of records to sample.
            years: Optional list of years to sample from. If None, samples from all available years.

        Returns:
            A DataFrame containing the sampled records.
        """
        if years is None:
            current_year = datetime.now().year
            years = range(2019, current_year + 1)

        index_data = pd.concat(
            [self._get_index_data(year) for year in years], ignore_index=True
        )
        return index_data.sample(n=count)

    def download_irs_indices(self, years: Optional[List[int]] = None) -> None:
        """
        Downloads IRS index files if they don't exist in the cache.

        Args:
            years: Optional list of years to download. If None, checks from current year back to 2019.
        """
        if years is None:
            current_year = datetime.now().year
            years = range(2019, current_year + 1)

        index_dir = os.path.join(self.cache_directory, "irs_indices")
        os.makedirs(index_dir, exist_ok=True)

        for year in years:
            index_file = os.path.join(index_dir, f"index_{year}.csv")
            if not os.path.exists(index_file):
                try:
                    url = f"{self.IRS_BASE_URL}/{year}/index_{year}.csv"
                    self._debug(f"Downloading IRS index for {year} at {url}")
                    response = httpx.get(url)
                    if response.status_code == 200:
                        _write_atomically(index_file, response.content)
                except httpx.RequestError:
                    self._debug(f"Failed to download IRS index for {year}")
                    # Skip if the file doesn't exist (e.g., future year)
                    continue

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
        url = f"https://projects.propublica.org/nonprofits/name_search/index?q={query}&page={page}"
        self._debug(f"Scraping people from {url}")
        response = httpx.get(url)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")
        people = []

        # Example parsing logic (adjust based on actual HTML structure)
        for person in soup.select(".result-row"):
            name = person.select_one(".result-item__hed").text.strip()
            city = (
                person.select_one(".nowrap.text-sub").text.strip()
                if person.select_one(".nowrap.text-sub")
                else None
            )
            city_year = str(city).split("•")
            city = city_year[0] if len(city_year) > 0 else None
            if len(city_year) > 1:
                year = city_year[1].strip()
                if year.isdigit():
                    city = city_year[0].strip()
                    year = int(year.strip())
                else:
                    year = None
            else:
                year = None

            city, state = city.split(",") if city else (None, None)
            city = city.strip() if city else None
            state = state.strip() if state else None

            title = person.select_one(".margin-right")
            if title:
                at = title.select_one("a")
                title = title.text.strip().split("at\n")[0].strip()
                if at:
                    np = at.text.strip().split("\n")[0].strip()
                    np_url = at["href"]
                    np_url = (
                        str(np_url)
                        if str(np_url).startswith("http")
                        else ("https://projects.propublica.org" + str(np_url))
                    )
                    np_ein = np_url.split("organizations/")[-1]
                else:
                    np = None
                    np_ein = None
            else:
                title = None
                np = None
                np_ein = None

            people.append(
                Person(
                    name=name,
                    year=year,
                    city=city,
                    state=state,
                    title=title,
                    nonprofit=np,
                    nonprofit_ein=np_ein,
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
    ) -> List[Person]:
        """
        Search for people in the ProPublica database.

        Args:
            query (str): The search query string.
            state (str, optional): The state to filter results by.
            city (str, optional): The city to filter results by.
            nonprofit_ein (str, optional): The EIN of the nonprofit to filter results by.

        Returns:
            List[Person]: A list of Person objects containing the search results.
        """
        # Depagination:
        page = 1
        people = []
        while True:
            results = self._scrape_people_page(query, page)
            if not results:
                break
            people.extend(results)
            page += 1

        # Filter by state, city, and nonprofit EIN if provided
        if state:
            people = [person for person in people if person.state == state]
        if city:
            people = [person for person in people if person.city == city]
        if nonprofit_ein:
            people = [
                person for person in people if person.nonprofit_ein == nonprofit_ein
            ]
        if year:
            people = [person for person in people if person.year == year]

        return people

    def _get_index_data(self, year: int) -> pd.DataFrame:
        """
        Get the index data for a specific year, loading from cache if available.
        """
        if year in self._index_cache:
            return self._index_cache[year]

        index_file = os.path.join(
            self.cache_directory, "irs_indices", f"index_{year}.csv"
        )
        if not os.path.exists(index_file):
            self._debug(f"Index file not found for {year}, downloading...")
            self.download_irs_indices([year])

        if os.path.exists(index_file):
            # Read IDs as strings so EINs keep their leading zeros
            df = pd.read_csv(index_file, dtype={"EIN": str, "OBJECT_ID": str})
            df["EIN"] = df["EIN"].str.zfill(9)
            df["TAX_PERIOD"] = df["TAX_PERIOD"].astype(int)
            self._index_cache[year] = df
            return df
        return pd.DataFrame()  # Return empty DataFrame if file doesn't exist

    def _normalized_ein_pattern(self, ein: str | int, hyphenate: bool = False) -> str:
        """Normalize EIN pattern to XXXXXXXXX or XX-XXXXXXX format."""
        ein = normalize_ein(ein)
        if hyphenate:
            return f"{ein[:2]}-{ein[2:]}"
        return ein

    def _download_xml_batch(
        self, year: int, object_id: str, batch_id: Optional[str] = None
    ) -> Optional[str]:
        """
        Downloads and extracts an XML batch file if it doesn't exist in cache.
        Will retry failed downloads and attempt to repair corrupted zip files.

        Args:
            year: The year of the filing
            object_id: The object ID of the filing
            batch_id: Optional batch ID to download a specific XML file batch

        Returns:
            Path to the extracted directory or specific XML file if object_id is provided
        """
        batch_id = batch_id.upper() if batch_id else None
        if not batch_id:
            raise ValueError("batch_id is required to download XML files for now")

        batch_dir = os.path.join(self.cache_directory, "xml_files", str(year), batch_id)
        # Check if the file already exists
        if object_id:
            extracted_file = os.path.join(batch_dir, f"{object_id}.xml")
            self._debug(f"Checking for existing XML file at {extracted_file}")
            if os.path.exists(extracted_file):
                return extracted_file
            self._debug(f"XML file not found at {extracted_file}")
            # Try also the version suffixed with _public.xml
            extracted_file = os.path.join(batch_dir, f"{object_id}_public.xml")
            if os.path.exists(extracted_file):
                return extracted_file
            self._debug(f"XML file not found at {extracted_file}")

        # See if the zip file already exists
        zip_file = os.path.join(batch_dir, f"{batch_id}.zip")
        if os.path.exists(zip_file):
            self._debug(f"Found existing ZIP file at {zip_file}")
            try:
                with zipfile.ZipFile(zip_file) as zf:
                    if object_id:
                        # Downloading the batch again won't add a missing filing
                        return self._extract_filing(zf, batch_dir, object_id)
                    return batch_dir
            except zipfile.BadZipFile:
                self._debug(f"ZIP file at {zip_file} is corrupt, downloading again")
                os.remove(zip_file)

        # Use longer timeout for large zip files
        timeout = httpx.Timeout(30.0, connect=30.0, read=None)

        # Try multiple times with exponential backoff
        max_retries = 5
        for attempt in range(max_retries):
            try:
                # Calculate backoff delay: 2^attempt seconds (1, 2, 4, 8, 16)
                if attempt > 0:
                    time.sleep(min(2 ** (attempt - 1), 16))

                zip_url = f"{self.IRS_BASE_URL}/{year}/{batch_id}.zip"
                self._debug(
                    f"Downloading XML batch from {zip_url} with timeout {timeout}, attempt {attempt + 1}"
                )
                response = httpx.get(zip_url, timeout=timeout, follow_redirects=True)

                if response.status_code == 200:
                    os.makedirs(batch_dir, exist_ok=True)
                    # Opening the zip first means a truncated download raises
                    # BadZipFile and is retried instead of being cached
                    with zipfile.ZipFile(BytesIO(response.content)) as zf:
                        _write_atomically(zip_file, response.content)
                        if object_id:
                            return self._extract_filing(zf, batch_dir, object_id)
                        zf.extractall(batch_dir)
                        return batch_dir
                elif response.status_code in {
                    429,
                    503,
                    502,
                }:  # Rate limit or service unavailable
                    self._debug(
                        f"Received status code {response.status_code}, retrying..."
                    )
                    continue  # Retry with backoff
                else:
                    return None  # Don't retry on other status codes

            except (
                httpx.RequestError,
                zipfile.BadZipFile,
                IOError,
                httpx.TimeoutException,
            ) as e:
                self._debug(f"Failed to download XML batch: {e}")
                if attempt == max_retries - 1:
                    return None
                continue

        return None

    def _extract_filing(
        self, zf: zipfile.ZipFile, batch_dir: str, object_id: str
    ) -> Optional[str]:
        """
        Extract a single filing from an XML batch zip and check that it parses.

        Returns:
            Path to the extracted XML file, or None if the filing is not in the
            batch or does not parse.
        """
        xml_file = next((f for f in zf.namelist() if object_id in f), None)
        if xml_file is None:
            self._debug(f"Filing {object_id} not found in batch")
            return None
        zf.extract(xml_file, batch_dir)
        extracted_file = os.path.join(batch_dir, xml_file)
        try:
            with open(extracted_file, "r", encoding="utf-8") as f:
                xmltodict.parse(f.read())
        except xml.parsers.expat.ExpatError as e:
            # xmltodict raises ExpatError, not ElementTree's ParseError
            self._debug(f"Failed to parse {extracted_file}: {e}")
            # Remove it so the cache check doesn't return it next time
            os.remove(extracted_file)
            return None
        return extracted_file

    def get_full_filing(
        self,
        ein: str,
        year: Union[int, str],
        month: Union[int, str] | None = None,
        as_json: bool = False,
    ) -> FullFiling:
        """
        Get the complete filing data for an organization, including the full XML content.
        Will attempt to download data if not found in cache.

        Args:
            ein: The Employer Identification Number
            year: year (YYYY) to retrieve. Can be provided as string or integer.
            month: month (MM) to retrieve. Can be provided as string or integer.

        Returns:
            Dict containing the parsed XML data
            FullFiling object if as_json is False
        """
        ein = self._normalized_ein_pattern(ein)
        year = int(year) if isinstance(year, str) else year
        month = int(month) if isinstance(month, str) else month

        if year < 2021:
            raise ValueError(
                "Only filings from 2021 and later are available through this API at the moment. In 2021 the IRS switched to a new batch storage system which is currently supported."
            )

        # If month == 12, maybe we can get it from the propublica API...
        # First try the cache
        if month is None:
            self._debug(
                "Month not provided, trying to get XML file from ProPublica API"
            )
            cache_dir = os.path.join(
                self.cache_directory, "nonprofits", "download-xml", str(year)
            )
            cache_file = os.path.join(cache_dir, f"{ein}-{year}-{month}.xml")
            if os.path.exists(cache_file):
                self._debug(f"Found cached XML file at {cache_file}")
                with open(cache_file, "rb") as f:
                    res = xmltodict.parse(f.read())
                    if as_json:
                        return res
                    return FullFiling(**res)
            # If not in cache, try to get it from the propublica API
            self._debug(f"Downloading XML file for EIN {ein} in {year}")

            url = "https://projects.propublica.org/nonprofits/organizations/{}".format(
                ein
            )
            self._debug(f"Getting XML file from {url}")
            response = httpx.get(url)
            # If status is 301, follow the redirect
            if response.status_code == 301:
                url = response.headers["Location"]
                self._debug(f"Following redirect to {url}")
                response = httpx.get(url)
            response.raise_for_status()

            # Find all "a.btn" where href starts with /nonprofits/download-xml
            xml_links = re.findall(
                r'<a class="btn" href="(/nonprofits/download-xml[^"]*)"', response.text
            )

            # Find the link that matches the year and month
            for xml_link in xml_links:
                self._debug(
                    f"Checking if {xml_link} starts with /nonprofits/download-xml?object_id={year}"
                )
                if xml_link.startswith(f"/nonprofits/download-xml?object_id={year}"):
                    xml_url = f"https://projects.propublica.org{xml_link}"
                    self._debug(f"Downloading XML file from {xml_url}")

                    # This is a redirect, so we need to follow it
                    response = httpx.get(xml_url)
                    xml_url = response.headers["Location"]
                    self._debug(f"Following redirect to {xml_url}")

                    response = httpx.get(xml_url)
                    res = xmltodict.parse(response.text)
                    # Save to cache at {cache}/nonprofits/download-xml/{year}/{ein}-{year}-{month}.xml
                    cache_dir = os.path.join(
                        self.cache_directory, "nonprofits", "download-xml", str(year)
                    )
                    os.makedirs(cache_dir, exist_ok=True)
                    cache_file = os.path.join(cache_dir, f"{ein}-{year}-{month}.xml")
                    self._debug(f"Saving XML file to cache at {cache_file}")
                    _write_atomically(cache_file, response.content)

                    if as_json:
                        return res
                    return FullFiling(**res)

            # Without a month there is no tax period to look up in the IRS index
            raise ValueError(
                f"No filing processed in {year} found on ProPublica for EIN {ein}. "
                "Pass month= to look it up by tax period in the IRS index instead."
            )

        # Get the index data for the year
        # IRS index data is listed the year after the filings
        index_data = self._get_index_data(year + 1)
        if index_data.empty:
            raise ValueError(f"No index data found for {year}")

        # Filter by EIN, year, and month:
        filings = index_data[
            (index_data.TAX_PERIOD == int(f"{year}{month:02d}"))
            & (index_data.EIN == ein)
        ]
        if filings.empty:
            available_qtrs = index_data[(index_data.EIN == ein)]
            raise ValueError(
                f"No filings found for EIN {ein} in {year}-{month:02d}. Available quarters: {available_qtrs.TAX_PERIOD.unique()}"
            )

        # Get the first filing object ID
        object_id = filings.iloc[0]["OBJECT_ID"]
        # There may also be XML_BATCH_ID, if the column exists:
        batch_id = filings.iloc[0].get("XML_BATCH_ID")

        # Download the XML file
        extracted_file = self._download_xml_batch(year + 1, object_id, batch_id)

        if extracted_file:
            with open(extracted_file, "r", encoding="utf-8") as f:
                results = xmltodict.parse(f.read())
                if as_json:
                    return results
                return FullFiling(**results)
        raise KeyError(
            f"Failed to download XML file for EIN {ein} in {year}-{month:02d}"
        )

    def _get_cache_path(self, endpoint: str, params: Dict[str, Any]) -> str:
        # hash() of a str changes between Python processes, so use a stable digest
        params_digest = hashlib.sha256(
            json.dumps(params, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        # Endpoints like "organizations/{ein}.json" contain slashes
        safe_endpoint = endpoint.replace("/", "_")
        filename = f"{safe_endpoint}_{params_digest}.json"
        return (
            os.path.join(self.cache_directory, filename)
            if self.cache_directory
            else filename
        )

    def _get(self, endpoint: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if self.cache_directory:
            cache_path = self._get_cache_path(endpoint, params)
            if os.path.exists(cache_path):
                with open(cache_path, "r") as f:
                    return json.load(f)

        response = httpx.get(f"{self.BASE_URL}/{endpoint}", params=params)
        response.raise_for_status()
        data = response.json()

        if self.cache_directory:
            with open(cache_path, "w") as f:
                json.dump(data, f)

        return data

    def _paginated_search(self, query: str, page: int = 0) -> SearchResponse:
        """
        Search for a query in the ProPublica database.

        Args:
            query (str): The search query string.
            page (int, optional): The page number of results to retrieve. Defaults to 0.

        Returns:
            SearchResponse: An object containing the search results.
        """
        params = {"q": query, "page": page}
        try:
            data = self._get("search.json", params)
        except httpx.HTTPStatusError as e:
            # The API answers a search with no results with a 404, but the body
            # is still a normal (empty) search response
            if e.response.status_code != 404:
                raise
            data = e.response.json()
        return SearchResponse(**data)

    def search(
        self, query: str, state: str | None = None, city: str | None = None
    ) -> SearchResponse:
        """
        Search for a query in the ProPublica database.

        Args:
            query (str): The search query string.

        Returns:
            SearchResponse: An object containing the search results.
        """
        # Depagination:
        page = 0
        results = self._paginated_search(query, page)
        # cur_page counts from 0, so the last page is num_pages - 1
        while results.cur_page + 1 < results.num_pages:
            page += 1
            next_results = self._paginated_search(query, page)
            results.organizations.extend(next_results.organizations)
            results.cur_page = next_results.cur_page

        # Filter by state and city if provided
        if state:
            results.organizations = [
                org for org in results.organizations if org.state == state
            ]
        if city:
            results.organizations = [
                org for org in results.organizations if org.city == city
            ]

        return results

    def get_filings(self, ein: str) -> list[Filing]:
        """
        Get a list of tax filings for an organization by EIN.

        Args:
            ein (str): The Employer Identification Number of the organization

        Returns:
            list[Filing]: A list of Filing objects containing information about each tax filing
        """
        params = {}
        data = self._get(f"organizations/{ein}.json", params)
        filings = data.get("filings_with_data", [])
        return [Filing(**filing) for filing in filings]
