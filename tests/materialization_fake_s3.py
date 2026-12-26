"""A small S3 server for tests: enough of the API for LanceDB's own client to read and write a table.

It runs as its own process (``python materialization_fake_s3.py``), prints its port, and keeps objects in memory.
Listings are paged, ``If-None-Match: *`` refuses an existing key, and one kind of request can be denied.
``/_log`` answers every request it served, ``/_deny/<kind>`` denies ``list``, ``get``, ``put`` or ``none`` from then on.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape, unescape

PAGE_SIZE = 2


class FakeS3(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    objects: dict[str, bytes] = {}
    log: list[dict[str, str]] = []
    denied = "none"
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def _reply(self, status, body=b"", headers=None, *, length=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status, code):
        self._reply(status, f"<Error><Code>{code}</Code><Message>{code}</Message></Error>".encode(), {"Content-Type": "application/xml"})

    def _handle(self):
        url = urlsplit(self.path)
        path, query = unquote(url.path), {name: values[0] for name, values in parse_qs(url.query, keep_blank_values=True).items()}
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        cls = type(self)
        if path == "/_log":
            return self._reply(200, json.dumps(cls.log).encode())
        if path.startswith("/_deny/"):
            cls.denied = path.rsplit("/", 1)[1]
            return self._reply(200)
        key = path.lstrip("/").partition("/")[2]
        kind = "list" if self.command == "GET" and "list-type" in query else self.command.lower()
        signed_by = self.headers.get("Authorization", "").partition("Credential=")[2].partition("/")[0]
        cls.log.append({"kind": kind, "key": key or query.get("prefix", ""), "after": query.get("continuation-token", ""), "signed_by": signed_by})
        if cls.denied == kind or (cls.denied == "get" and kind == "head"):
            return self._error(403, "AccessDenied")
        with cls.lock:
            if kind == "list":
                return self._list(query)
            if kind in ("get", "head"):
                return self._get(key)
            if kind == "put" and not query and "x-amz-copy-source" not in self.headers:
                if self.headers.get("If-None-Match") == "*" and key in cls.objects:
                    return self._error(412, "PreconditionFailed")
                cls.objects[key] = body
                return self._reply(200, headers={"ETag": self._etag(body)})
            if kind == "delete":
                cls.objects.pop(key, None)
                return self._reply(204)
            if kind == "post" and "delete" in query:
                for part in body.decode().split("<Key>")[1:]:
                    cls.objects.pop(unescape(part.partition("</Key>")[0]), None)
                return self._reply(200, b"<DeleteResult></DeleteResult>")
        return self._error(400, "NotImplementedByFake")

    do_GET = do_HEAD = do_PUT = do_POST = do_DELETE = _handle

    @staticmethod
    def _etag(body):
        return f'"{hashlib.md5(body).hexdigest()}"'

    def _get(self, key):
        body = self.objects.get(key)
        if body is None:
            return self._error(404, "NoSuchKey")
        headers = {"ETag": self._etag(body), "Last-Modified": formatdate(0, usegmt=True), "Accept-Ranges": "bytes"}
        asked = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if asked is None:
            return self._reply(200, body, headers)
        first, last = asked[1], asked[2]
        start = int(first) if first else max(0, len(body) - int(last))
        stop = min(int(last) + 1, len(body)) if first and last else len(body)
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{len(body)}"
        return self._reply(206, body[start:stop], headers)

    def _list(self, query):
        prefix, delimiter = query.get("prefix", ""), query.get("delimiter", "")
        after = query.get("continuation-token") or query.get("start-after") or ""
        names = set()
        for key in self.objects:
            if key.startswith(prefix):
                head, cut, _rest = key[len(prefix) :].partition(delimiter) if delimiter else (key[len(prefix) :], "", "")
                names.add(prefix + head + cut)
        left = sorted(name for name in names if name > after)
        page, more = left[:PAGE_SIZE], len(left) > PAGE_SIZE
        parts = []
        for name in page:
            if name in self.objects:
                stored = self.objects[name]
                parts.append(
                    f"<Contents><Key>{escape(name)}</Key><LastModified>1970-01-01T00:00:00.000Z</LastModified>"
                    f"<ETag>{escape(self._etag(stored))}</ETag><Size>{len(stored)}</Size></Contents>"
                )
            else:
                parts.append(f"<CommonPrefixes><Prefix>{escape(name)}</Prefix></CommonPrefixes>")
        token = f"<NextContinuationToken>{escape(page[-1])}</NextContinuationToken>" if more else ""
        self._reply(
            200,
            (
                f"<ListBucketResult><Prefix>{escape(prefix)}</Prefix><KeyCount>{len(page)}</KeyCount>"
                f"<IsTruncated>{str(more).lower()}</IsTruncated>{token}{''.join(parts)}</ListBucketResult>"
            ).encode(),
            {"Content-Type": "application/xml"},
        )


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeS3)
    print(server.server_address[1], flush=True)
    server.serve_forever()
