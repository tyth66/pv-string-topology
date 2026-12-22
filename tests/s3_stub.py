"""Small S3-compatible HTTP endpoint for exercising the real Storage client without Docker MinIO."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import format_datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape


class S3Stub:
    def __init__(self) -> None:
        self.buckets: dict[str, dict[str, tuple[bytes, dict[str, str]]]] = {}
        self.fail_delete = False
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return

            def _split(self):
                parsed = urlsplit(self.path)
                parts = parsed.path.lstrip("/").split("/", 1)
                bucket = unquote(parts[0]) if parts and parts[0] else ""
                key = unquote(parts[1]) if len(parts) > 1 else ""
                return bucket, key, parse_qs(parsed.query)

            def _send(self, status: int, data: bytes = b"", headers: dict[str, str] | None = None):
                self.send_response(status)
                header_names = {name.lower() for name in (headers or {})}
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                if "content-length" not in header_names:
                    self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                if data and self.command != "HEAD":
                    self.wfile.write(data)

            def _error(self, status: int, code: str):
                body = (f"<?xml version=\"1.0\" encoding=\"UTF-8\"?><Error><Code>{code}</Code>"
                        f"<Message>{code}</Message><Resource>{escape(self.path)}</Resource>"
                        "</Error>").encode()
                self._send(status, body, {"Content-Type": "application/xml"})

            def _body(self) -> bytes:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    return self.rfile.read(length)
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    chunks = []
                    while True:
                        line = self.rfile.readline().strip()
                        size = int(line.split(b";")[0], 16)
                        if size == 0:
                            self.rfile.readline()
                            break
                        chunks.append(self.rfile.read(size))
                        self.rfile.readline()
                    return b"".join(chunks)
                return b""

            def _meta(self) -> dict[str, str]:
                return {name.lower(): value for name, value in self.headers.items()
                        if name.lower().startswith("x-amz-meta-") or name.lower() == "content-type"}

            def _record(self, bucket: str, key: str):
                stub.requests.append((self.command, f"/{bucket}/{key}"))

            def do_HEAD(self):
                bucket, key, _ = self._split()
                self._record(bucket, key)
                with stub.lock:
                    if not key:
                        self._send(200 if bucket in stub.buckets else 404)
                        return
                    item = stub.buckets.get(bucket, {}).get(key)
                    if item is None:
                        self._error(404, "NoSuchKey")
                        return
                    data, meta = item
                    headers = {
                        "Content-Length": str(len(data)),
                        "ETag": f'"{hashlib.md5(data).hexdigest()}"',
                        "Last-Modified": format_datetime(datetime.now(timezone.utc), usegmt=True),
                        "Content-Type": meta.get("content-type", "application/octet-stream"),
                    }
                    for name, value in meta.items():
                        if name.startswith("x-amz-meta-"):
                            headers[name] = value
                    self.send_response(200)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()

            def do_PUT(self):
                bucket, key, _ = self._split()
                self._record(bucket, key)
                body = self._body()
                with stub.lock:
                    if not key:
                        stub.buckets.setdefault(bucket, {})
                        self._send(200)
                        return
                    if bucket not in stub.buckets:
                        self._error(404, "NoSuchBucket")
                        return
                    meta = self._meta()
                    # Preserve metadata sent by MinIO client (may include x-amz-meta-…).
                    for name, value in self.headers.items():
                        lname = name.lower()
                        if lname.startswith("x-amz-meta-"):
                            meta[lname] = value
                    stub.buckets[bucket][key] = (body, meta)
                    self._send(200, headers={"ETag": f'"{hashlib.md5(body).hexdigest()}"'})

            def do_GET(self):
                bucket, key, query = self._split()
                self._record(bucket, key)
                if query.get("location") or (not key and "list-type" not in query and query.get("acl") is not None):
                    self._send(200, b"")
                    return
                with stub.lock:
                    if not key:
                        if bucket not in stub.buckets:
                            self._error(404, "NoSuchBucket")
                            return
                        prefix = (query.get("prefix") or [""])[0]
                        delimiter = (query.get("delimiter") or [""])[0]
                        items = sorted((name, value) for name, value in stub.buckets[bucket].items()
                                       if name.startswith(prefix))
                        rows = []
                        common = set()
                        for name, (data, _meta) in items:
                            if delimiter:
                                rest = name[len(prefix):]
                                if delimiter in rest:
                                    common.add(prefix + rest.split(delimiter, 1)[0] + delimiter)
                                    continue
                            rows.append((name, data))
                        parts = ["<?xml version=\"1.0\" encoding=\"UTF-8\"?>",
                                 "<ListBucketResult xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\">",
                                 f"<Name>{escape(bucket)}</Name><Prefix>{escape(prefix)}</Prefix><KeyCount>{len(rows)}</KeyCount>",
                                 "<MaxKeys>1000</MaxKeys><IsTruncated>false</IsTruncated>"]
                        for name in sorted(common):
                            parts.append(f"<CommonPrefixes><Prefix>{escape(name)}</Prefix></CommonPrefixes>")
                        for name, data in rows:
                            parts.append(
                                f"<Contents><Key>{escape(name)}</Key><LastModified>2026-01-01T00:00:00.000Z</LastModified>"
                                f"<ETag>&quot;{hashlib.md5(data).hexdigest()}&quot;</ETag>"
                                f"<Size>{len(data)}</Size></Contents>"
                            )
                        parts.append("</ListBucketResult>")
                        self._send(200, "".join(parts).encode(), {"Content-Type": "application/xml"})
                        return
                    item = stub.buckets.get(bucket, {}).get(key)
                    if item is None:
                        self._error(404, "NoSuchKey")
                        return
                    data, meta = item
                    headers = {
                        "ETag": f'"{hashlib.md5(data).hexdigest()}"',
                        "Last-Modified": format_datetime(datetime.now(timezone.utc), usegmt=True),
                        "Content-Type": meta.get("content-type", "application/octet-stream"),
                    }
                    for name, value in meta.items():
                        if name.startswith("x-amz-meta-"):
                            headers[name] = value
                    start, end = 0, len(data)
                    range_header = self.headers.get("Range")
                    if range_header and range_header.startswith("bytes="):
                        spec = range_header[6:].split("-", 1)
                        if spec[0]:
                            start = int(spec[0])
                        if spec[1]:
                            end = min(len(data), int(spec[1]) + 1)
                        elif not spec[0]:
                            start = max(0, len(data) - int(spec[1] or 0))
                        status = 206
                        headers["Content-Range"] = f"bytes {start}-{end - 1}/{len(data)}"
                    else:
                        status = 200
                    self._send(status, data[start:end], headers)

            def do_DELETE(self):
                bucket, key, _ = self._split()
                self._record(bucket, key)
                with stub.lock:
                    if stub.fail_delete:
                        self._error(403, "AccessDenied")
                        return
                    if not key:
                        stub.buckets.pop(bucket, None)
                    else:
                        stub.buckets.get(bucket, {}).pop(key, None)
                    self._send(204)

            def do_POST(self):
                bucket, key, query = self._split()
                self._record(bucket, key)
                if "delete" not in query:
                    self._error(400, "InvalidRequest")
                    return
                body = self._body()
                if stub.fail_delete:
                    self._error(403, "AccessDenied")
                    return
                import re
                names = re.findall(rb"<Key>(.*?)</Key>", body)
                deleted = []
                with stub.lock:
                    for raw in names:
                        name = raw.decode()
                        if name in stub.buckets.get(bucket, {}):
                            del stub.buckets[bucket][name]
                            deleted.append(name)
                parts = ["<?xml version=\"1.0\" encoding=\"UTF-8\"?>",
                         "<DeleteResult xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\">"]
                for name in deleted:
                    parts.append(f"<Deleted><Key>{escape(name)}</Key></Deleted>")
                parts.append("</DeleteResult>")
                self._send(200, "".join(parts).encode(), {"Content-Type": "application/xml"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> str:
        return f"127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
