"""
A stand-in for the parts of irs.gov the library reads, as an httpx transport.

It copies what the real site does (seen December 2026): Range requests work for
the zips but are ignored for the index files, and a file that doesn't exist
redirects to a 404 page.
"""

import re
import struct
import zipfile
from io import BytesIO

import httpx
import inflate64

XML_ROOT = "/pub/epostcard/990/xml"
INDEX_HEADER = (
    "RETURN_ID,FILING_TYPE,EIN,TAX_PERIOD,SUB_DATE,TAXPAYER_NAME,"
    "RETURN_TYPE,DLN,OBJECT_ID"
)


def return_xml(
    ein="046000001",
    period="2023-12",
    form="990",
    ts="2024-06-01T12:00:00-05:00",
    name="EXAMPLE TRUST",
):
    ts = f"<ReturnTs>{ts}</ReturnTs>" if ts else ""
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Return xmlns="http://www.irs.gov/efile" returnVersion="2023v4.0">'
        f"<ReturnHeader>{ts}<TaxPeriodEndDt>{period}-28</TaxPeriodEndDt>"
        f"<ReturnTypeCd>{form}</ReturnTypeCd><Filer><EIN>{ein}</EIN><BusinessName>"
        f"<BusinessNameLine1Txt>{name}</BusinessNameLine1Txt></BusinessName></Filer>"
        "</ReturnHeader><ReturnData/></Return>"
    ).encode()


def zip_bytes(files, compression=zipfile.ZIP_DEFLATED):
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buffer.getvalue()


def deflate64(content):
    deflater = inflate64.Deflater()
    return deflater.deflate(content) + deflater.flush()


def deflate64_zip_bytes(name, content):
    """A zip with one Deflate64 member, which zipfile can't write (or read)."""
    data = deflate64(content)
    raw = bytearray(zip_bytes({name: data}, zipfile.ZIP_STORED))
    crc_and_sizes = struct.pack("<3L", zipfile.crc32(content), len(data), len(content))
    for signature, method_at, crc_at in (
        (b"PK\x03\x04", 8, 14),
        (b"PK\x01\x02", 10, 16),
    ):
        header = raw.rindex(signature)
        struct.pack_into("<H", raw, header + method_at, 9)
        raw[header + crc_at : header + crc_at + 12] = crc_and_sizes
    return bytes(raw)


class FakeIrs(httpx.BaseTransport):
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.linked: list[str] = []
        self.requests: list[httpx.Request] = []
        # path -> status codes (or exceptions) to answer with first
        self.trouble: dict[str, list] = {}

    def client(self):
        return httpx.Client(transport=self)

    def add_index(self, year, rows=(), batch_column=None):
        """rows: (ein, period, form, object_id[, batch_id])"""
        if batch_column is None:
            batch_column = year >= 2024
        lines = [INDEX_HEADER + (",XML_BATCH_ID" if batch_column else "")]
        for n, (ein, period, form, object_id, *batch) in enumerate(rows, 1):
            line = (
                f"{n},EFILE,{ein},{period},{year},EXAMPLE TRUST,{form},{n},{object_id}"
            )
            lines.append(line + ("," + "".join(batch) if batch_column else ""))
        self.files[f"/{year}/index_{year}.csv"] = "\r\n".join(lines).encode() + b"\r\n"

    def add_zip(self, name, files, compression=zipfile.ZIP_DEFLATED):
        year = re.search(r"\d{4}", name)[0]
        content = files if isinstance(files, bytes) else zip_bytes(files, compression)
        self.files[f"/{year}/{name}.zip"] = content

    def paths(self, method=None):
        return [
            r.url.path.removeprefix(XML_ROOT)
            for r in self.requests
            if method in (None, r.method)
        ]

    def handle_request(self, request):
        self.requests.append(request)
        path = request.url.path.removeprefix(XML_ROOT)
        if self.trouble.get(path):
            trouble = self.trouble[path].pop(0)
            if isinstance(trouble, Exception):
                raise trouble
            if isinstance(trouble, bytes):
                return httpx.Response(200, content=trouble)
            return httpx.Response(trouble)
        if request.url.host == "www.irs.gov":
            root = f"https://apps.irs.gov{XML_ROOT}"
            links = "".join(f'<a href="{root}{p}">zip</a>' for p in self.linked)
            return httpx.Response(200, text=f"<html>{links}</html>")
        content = self.files.get(path)
        if content is None:
            return httpx.Response(302, headers={"location": "https://www.irs.gov/404"})
        if request.method == "HEAD":
            return httpx.Response(200, headers={"content-length": str(len(content))})
        wanted = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("range", ""))
        if not wanted or path.endswith(".csv"):
            return httpx.Response(200, content=content)
        start, end = int(wanted[1]), min(int(wanted[2]) + 1, len(content))
        return httpx.Response(
            206,
            content=content[start:end],
            headers={"content-range": f"bytes {start}-{end - 1}/{len(content)}"},
        )
