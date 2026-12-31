"""
Fetch single e-filed returns out of the IRS's bulk XML zips.

The IRS publishes e-filed 990s as zip batches of up to 3.7 GB, next to one
index CSV per year of release. The server honors HTTP Range requests for the
zips, so instead of downloading a batch we read its member directory from the
end of the file and then only the bytes of the one return we need.
"""

import contextlib
import io
import os
import re
import sqlite3
import struct
import time
import uuid
import warnings
import zipfile
import zlib
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from typing import Any, NamedTuple
from xml.parsers.expat import ExpatError

import httpx
import inflate64
import xmltodict

from .errors import FilingUnavailableError
from .response_types import without_namespace_prefix

IRS_XML_BASE_URL = "https://apps.irs.gov/pub/epostcard/990/xml"
IRS_DOWNLOADS_PAGE = (
    "https://www.irs.gov/charities-non-profits/form-990-series-downloads"
)
# The IRS answers with its 404 page for any earlier year
FIRST_INDEX_YEAR = 2017

# Zips are named {year}_TEOS_XML_{month}{part} from this year on
_FIRST_MONTHLY_YEAR = 2021

ATTEMPTS = 6
# apps.irs.gov answers 403 for a while after a burst of requests, also for
# files that exist. A file that doesn't exist redirects to a 404 page instead.
RETRY_STATUSES = {403, 408, 429, 500, 502, 503, 504}

_RANGE_CHUNK = 8 * 1024 * 1024
_ZIP_TAIL = 64 * 1024
_DEFLATE64 = 9
_LOCAL_HEADER = struct.Struct("<4s5H3L2H")
# Room for the member's name and extra field, whose length only the local
# header itself gives
_LOCAL_HEADER_SLACK = 1024


def submission_key(object_id: str) -> tuple[int, int]:
    """
    When a return was submitted, as (year, day of the year), from its IRS
    object ID. Sort by this to put submissions in order; the last one replaces
    the others.

    The ID starts with the year (4 digits), a digit that is not part of the
    date, and the day (3 digits), so sorting the IDs themselves gives the wrong
    order. Two returns with equal keys were submitted on the same day: only the
    ReturnTs in their headers tells which came last.
    """
    if not re.fullmatch(r"[0-9]{18}", str(object_id)):
        raise ValueError(f"Not an IRS object ID (18 digits): {object_id!r}")
    object_id = str(object_id)
    return int(object_id[:4]), int(object_id[5:8])


def parse_return(content: bytes) -> dict[str, Any] | None:
    """The return as an xmltodict dict, or None if `content` is not one."""
    try:
        # A few returns carry a prefix on every element (<irs:Return>)
        parsed = without_namespace_prefix(xmltodict.parse(content))
    except (ExpatError, ValueError):
        return None
    return parsed if isinstance(parsed.get("Return"), dict) else None


@contextlib.contextmanager
def atomic_path(path: str) -> Iterator[str]:
    """
    A temporary path to write to, renamed to `path` if the block succeeds and
    deleted if it doesn't, so `path` never holds a partial file. The name is
    unique because two processes may fill the same cache.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = f"{path}.{uuid.uuid4().hex}.part"
    try:
        yield tmp_path
        os.replace(tmp_path, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp_path)


def request(
    client: httpx.Client,
    method: str,
    url: str,
    handle: Callable[[httpx.Response], Any],
    headers: dict[str, str] | None = None,
) -> Any:
    """
    Send a request and return handle(response), retrying network errors
    (also ones while `handle` reads the body) and RETRY_STATUSES with backoff.

    The body is not read before `handle` asks for it: a server that ignores a
    Range header would otherwise send the whole batch.
    """
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(2 ** (attempt - 1))
        try:
            with client.stream(
                method, url, headers=headers, follow_redirects=False
            ) as response:
                if response.status_code not in RETRY_STATUSES:
                    return handle(response)
                error: httpx.HTTPError = httpx.HTTPStatusError(
                    f"HTTP {response.status_code} for {url}",
                    request=response.request,
                    response=response,
                )
        except httpx.RequestError as e:
            error = e
    raise error


def is_missing(response: httpx.Response) -> bool:
    """Whether the IRS says there is no such file."""
    return response.status_code == 404 or (
        response.is_redirect and "404" in response.headers.get("location", "")
    )


class _BatchChanged(Exception):
    """The zip on the server is not the one its saved directory describes."""


class _RemoteZip(io.RawIOBase):
    """A read-only, seekable view of a remote zip, for zipfile to read."""

    def __init__(self, client: httpx.Client, url: str, size: int):
        self.client = client
        self.url = url
        self.size = size
        self.position = 0
        self._tail: bytes | None = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        start = {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.size}
        self.position = max(0, start[whence] + offset)
        return self.position

    def read(self, size: int | None = -1) -> bytes:
        end = self.size if size is None or size < 0 else self.position + size
        end = min(end, self.size)
        if self.position >= end:
            return b""
        # zipfile looks for the end-of-directory records in several small reads
        tail_start = max(0, self.size - _ZIP_TAIL)
        if self.position >= tail_start:
            if self._tail is None:
                self._tail = self._fetch(tail_start, self.size)
            content = self._tail[self.position - tail_start : end - tail_start]
        else:
            content = b"".join(
                self._fetch(start, min(start + _RANGE_CHUNK, end))
                for start in range(self.position, end, _RANGE_CHUNK)
            )
        self.position = end
        return content

    def _fetch(self, start: int, end: int) -> bytes:
        def handle(response: httpx.Response) -> bytes:
            if response.status_code != 206:
                raise zipfile.BadZipFile(
                    f"HTTP {response.status_code} instead of a byte range of {self.url}"
                )
            total = response.headers.get("content-range", "").rpartition("/")[2]
            if total != str(self.size):
                raise _BatchChanged(f"{self.url} is {total} bytes, not {self.size}")
            content = response.read()
            if len(content) != end - start:
                raise httpx.RemoteProtocolError(
                    f"{len(content)} of {end - start} bytes of {self.url}",
                    request=response.request,
                )
            return content

        return request(
            self.client,
            "GET",
            self.url,
            handle,
            {"Range": f"bytes={start}-{end - 1}", "Accept-Encoding": "identity"},
        )


class _Member(NamedTuple):
    """Where one return sits in a batch zip."""

    offset: int
    compressed_size: int
    method: int
    crc: int


def _read_member(remote: _RemoteZip, object_id: str, member: _Member) -> bytes:
    remote.seek(member.offset)
    raw = remote.read(_LOCAL_HEADER.size + _LOCAL_HEADER_SLACK + member.compressed_size)
    if len(raw) < _LOCAL_HEADER.size or raw[:4] != b"PK\x03\x04":
        raise zipfile.BadZipFile(f"No zip member at {member.offset} in {remote.url}")
    header = _LOCAL_HEADER.unpack_from(raw)
    name_end = _LOCAL_HEADER.size + header[-2]
    start = name_end + header[-1]
    if start + member.compressed_size > len(raw):
        # The name and extra field are longer than the allowance
        remote.seek(member.offset)
        raw = remote.read(start + member.compressed_size)
    if object_id.encode() not in raw[_LOCAL_HEADER.size : name_end]:
        raise zipfile.BadZipFile(f"Another file at {member.offset} in {remote.url}")
    data = raw[start : start + member.compressed_size]

    if member.method == zipfile.ZIP_STORED:
        content = data
    elif member.method == zipfile.ZIP_DEFLATED:
        content = zlib.decompress(data, -zlib.MAX_WBITS)
    elif member.method == _DEFLATE64:
        # Some batches (2025_TEOS_XML_11B) use it; the standard library can't
        content = inflate64.Inflater().inflate(data)
    else:
        raise zipfile.BadZipFile(f"Compression method {member.method} in {remote.url}")
    if zlib.crc32(content) != member.crc:
        raise zipfile.BadZipFile(f"CRC mismatch for {object_id} in {remote.url}")
    return content


class BatchZips:
    """
    Finds and fetches returns in the IRS batch zips.

    The directory of each zip that was searched is kept as a small SQLite file
    in `directory_cache`, because reading one takes up to 70 MB.
    """

    def __init__(
        self,
        client: httpx.Client,
        directory_cache: str,
        base_url: str = IRS_XML_BASE_URL,
        log: Callable[[str], None] = lambda message: None,
    ):
        self.client = client
        self.directory_cache = directory_cache
        self.base_url = base_url
        self.log = log
        # What the server said during this session: None for "no such zip"
        self._sizes: dict[str, int | None] = {}
        self._listings: dict[int, list[str]] = {}
        self._linked_urls: set[str] | None = None
        # Directories that could not be written to `directory_cache`:
        # url -> (size of the zip, object ID -> member)
        self._unsaved: dict[str, tuple[int, dict[str, _Member]]] = {}

    def fetch(self, object_id: str, year: int, batch_id: str | None = None) -> bytes:
        """
        The XML of one return.

        Args:
            object_id: The IRS object ID of the return
            year: The year of the index that lists it
            batch_id: The batch the index names, if it names one. It is only
                tried first: some returns are in another batch of that year.
        """
        searched: list[str] = []
        # One damaged zip must not hide a return that is in another
        damaged: list[zipfile.BadZipFile] = []

        def look_in(url: str, refresh: bool = False) -> bytes | None:
            try:
                return self._fetch_from(url, object_id, refresh=refresh)
            except zipfile.BadZipFile as e:
                damaged.append(e)
                return None

        try:
            for url in self._candidate_urls(object_id, year, batch_id):
                searched.append(url)
                content = look_in(url)
                if content is not None:
                    return content
            # A directory saved earlier may predate a zip the IRS re-issued
            for url in searched:
                if self._is_outdated(url):
                    content = look_in(url, refresh=True)
                    if content is not None:
                        return content
        except httpx.HTTPError as e:
            raise FilingUnavailableError(
                f"Could not fetch return {object_id} from the IRS: "
                f"{type(e).__name__}: {e}. Tried: {self._names(searched)}"
            ) from e
        if damaged:
            raise FilingUnavailableError(
                f"Could not fetch return {object_id} from the IRS: "
                f"{type(damaged[0]).__name__}: {damaged[0]}. "
                f"Tried: {self._names(searched)}"
            ) from damaged[0]
        raise FilingUnavailableError(
            f"Return {object_id} is in none of the IRS batch zips for {year}. "
            f"Tried: {self._names(searched)}"
        )

    @staticmethod
    def _names(urls: list[str]) -> str:
        return ", ".join(url.rsplit("/", 1)[-1] for url in urls) or "no zip"

    def _candidate_urls(
        self, object_id: str, year: int, batch_id: str | None
    ) -> Iterator[str]:
        """
        The zips that may hold a return of the `year` index, likeliest first.
        Lazy, so that nothing is asked about the later ones when an early one
        has it.
        """
        seen = set()
        for url in self._guess_urls(object_id, year, batch_id):
            if url not in seen:
                seen.add(url)
                yield url

    def _guess_urls(
        self, object_id: str, year: int, batch_id: str | None
    ) -> Iterator[str]:
        months = []
        if isinstance(batch_id, str) and re.fullmatch(r"\w+", batch_id, re.ASCII):
            # The index spells some batch IDs with a lowercase letter
            batch_id = batch_id.upper()
            yield self._url(year, batch_id)
            if match := re.fullmatch(rf"{year}_TEOS_XML_(\d\d)[A-Z]", batch_id):
                months.append(int(match[1]))
        submitted_year, day = submission_key(object_id)
        if submitted_year == year:
            month = (date(year, 1, 1) + timedelta(days=max(day, 1) - 1)).month
            months += [month, month % 12 + 1]

        zip_years = [year]
        if year < _FIRST_MONTHLY_YEAR:
            # These indices list many returns that are in the zips of the year
            # they were submitted or of the year before
            zip_years = [submitted_year, year, year - 1]
            zip_years = [y for y in dict.fromkeys(zip_years) if y >= FIRST_INDEX_YEAR]
        # Searching a directory that is already on disk costs no request
        for zip_year in zip_years:
            yield from self._urls_with_saved_directory(zip_year)
        if year >= _FIRST_MONTHLY_YEAR:
            for month in months:
                yield from self._monthly_urls(year, month)
        for zip_year in zip_years:
            yield from self._list_urls(zip_year)

    def _url(self, year: int, batch_id: str) -> str:
        return f"{self.base_url}/{year}/{batch_id}.zip"

    def _existing(self, urls: Iterator[str]) -> Iterator[str]:
        """The URLs up to the first one that doesn't exist."""
        for url in urls:
            if self._zip_size(url) is None:
                return
            yield url

    def _monthly_urls(self, year: int, month: int) -> Iterator[str]:
        return self._existing(
            self._url(year, f"{year}_TEOS_XML_{month:02d}{part}")
            for part in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        )

    def _list_urls(self, year: int) -> list[str]:
        """
        Every batch zip of a year: the ones the downloads page links plus the
        ones that exist under the usual names, since the page leaves some out.
        """
        if year not in self._listings:
            urls = [
                url
                for url in sorted(self._linked())
                if url.startswith(f"{self.base_url}/{year}/")
            ]
            if year >= _FIRST_MONTHLY_YEAR:
                for month in range(1, 13):
                    urls += self._monthly_urls(year, month)
            else:
                urls += self._existing(iter([self._url(year, f"{year}_TEOS_XML_CT1")]))
                urls += self._existing(
                    self._url(year, f"download990xml_{year}_{n}") for n in range(1, 100)
                )
            self._listings[year] = list(dict.fromkeys(urls))
        return self._listings[year]

    def _linked(self) -> set[str]:
        if self._linked_urls is None:

            def handle(response: httpx.Response) -> str:
                return response.read().decode("utf-8", errors="replace")

            try:
                page = request(self.client, "GET", IRS_DOWNLOADS_PAGE, handle)
            except httpx.HTTPError as e:
                # Only a second source for names that are probed anyway
                self.log(f"Could not read {IRS_DOWNLOADS_PAGE}: {e}")
                return set()
            pattern = rf"{re.escape(self.base_url)}/\d{{4}}/\w+\.zip"
            self._linked_urls = set(re.findall(pattern, page, re.ASCII))
        return self._linked_urls

    def _zip_size(self, url: str) -> int | None:
        """Size of a zip in bytes, or None if the IRS has no such zip."""
        if url not in self._sizes:

            def handle(response: httpx.Response) -> int | None:
                if is_missing(response):
                    return None
                size = response.headers.get("content-length")
                if response.status_code != 200 or size is None:
                    raise zipfile.BadZipFile(
                        f"HTTP {response.status_code} without a usable size for {url}"
                    )
                return int(size)

            self._sizes[url] = request(
                self.client, "HEAD", url, handle, {"Accept-Encoding": "identity"}
            )
        return self._sizes[url]

    def _directory_path(self, url: str) -> str:
        year, name = url.split("/")[-2:]
        return os.path.join(
            self.directory_cache, year, f"{name.removesuffix('.zip')}.sqlite"
        )

    def _urls_with_saved_directory(self, year: int) -> list[str]:
        folder = os.path.join(self.directory_cache, str(year))
        if not os.path.isdir(folder):
            return []
        return [
            self._url(year, name.removesuffix(".sqlite"))
            for name in sorted(os.listdir(folder))
            if name.endswith(".sqlite")
        ]

    def _fetch_from(
        self, url: str, object_id: str, refresh: bool = False
    ) -> bytes | None:
        """The return's XML, or None if it is not in this zip."""
        for fresh in (True,) if refresh else (False, True):
            try:
                found = self._find(url, object_id, refresh=fresh)
                if found is None:
                    return None
                size, member = found
                return _read_member(
                    _RemoteZip(self.client, url, size), object_id, member
                )
            except (_BatchChanged, zipfile.BadZipFile, zlib.error, ValueError) as e:
                if fresh:
                    raise zipfile.BadZipFile(str(e)) from e
                self.log(f"Reading the directory of {url} again: {e}")

    def _find(
        self, url: str, object_id: str, refresh: bool
    ) -> tuple[int, _Member] | None:
        """The size of the zip and where the return is in it, or None."""
        path = self._directory_path(url)
        if refresh:
            self._sizes.pop(url, None)
            self._unsaved.pop(url, None)
        elif url not in self._unsaved and os.path.exists(path):
            try:
                return self._query(path, object_id)
            except sqlite3.DatabaseError as e:
                self.log(f"Discarding unreadable {path}: {e}")
        if url not in self._unsaved and not self._save_directory(url, path):
            return None
        if url in self._unsaved:
            size, members = self._unsaved[url]
            return (size, members[object_id]) if object_id in members else None
        return self._query(path, object_id)

    @staticmethod
    def _query(path: str, object_id: str) -> tuple[int, _Member] | None:
        with contextlib.closing(sqlite3.connect(path)) as db:
            (size,) = db.execute("SELECT size FROM zip").fetchone()
            row = db.execute(
                "SELECT offset, compressed_size, method, crc FROM members "
                "WHERE object_id = ?",
                (object_id,),
            ).fetchone()
        return (size, _Member(*row)) if row else None

    def _is_outdated(self, url: str) -> bool:
        if url in self._unsaved:
            return self._unsaved[url][0] != self._zip_size(url)
        path = self._directory_path(url)
        if not os.path.exists(path):
            return False
        with contextlib.closing(sqlite3.connect(path)) as db:
            (size,) = db.execute("SELECT size FROM zip").fetchone()
        return size != self._zip_size(url)

    def _save_directory(self, url: str, path: str) -> bool:
        """Save the directory of a remote zip. False if there is no such zip."""
        size = self._zip_size(url)
        if size is None:
            return False
        self.log(f"Reading the directory of {url}")
        with zipfile.ZipFile(_RemoteZip(self.client, url, size)) as zf:
            rows = []
            for info in zf.infolist():
                name = info.filename.rsplit("/", 1)[-1]
                if match := re.match(r"(\d{18})(?!\d).*\.xml$", name, re.ASCII):
                    rows.append(
                        (
                            match[1],
                            info.header_offset,
                            info.compress_size,
                            info.compress_type,
                            info.CRC,
                        )
                    )
        try:
            with atomic_path(path) as tmp_path:
                with contextlib.closing(sqlite3.connect(tmp_path)) as db, db:
                    db.execute("CREATE TABLE zip (url TEXT, size INTEGER)")
                    db.execute("INSERT INTO zip VALUES (?, ?)", (url, size))
                    db.execute(
                        "CREATE TABLE members (object_id TEXT PRIMARY KEY, offset INTEGER, "
                        "compressed_size INTEGER, method INTEGER, crc INTEGER) WITHOUT ROWID"
                    )
                    db.executemany(
                        "INSERT OR REPLACE INTO members VALUES (?, ?, ?, ?, ?)",
                        sorted(rows),
                    )
        except (OSError, sqlite3.Error) as e:
            # A read-only or full cache costs speed, not the return
            warnings.warn(
                f"The directory of {url} could not be saved in {self.directory_cache} "
                f"({e}); it will be read again by the next session",
                stacklevel=2,
            )
            self._unsaved[url] = (size, {row[0]: _Member(*row[1:]) for row in rows})
        return True


__all__ = ["FIRST_INDEX_YEAR", "submission_key"]
