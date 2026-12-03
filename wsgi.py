#!/usr/bin/env python3
"""WSGI entry point for converter-lite (PythonAnywhere).

PythonAnywhere serves WSGI only — no Docker, no long-running
`python server_lite.py`. This module is a thin shim over the
framework-independent core in server_lite.py: it translates the
WSGI environ into (method, path, headers, body), calls
server_lite.dispatch(), and returns the JSON response. All
validation and business logic lives in the core, so the WSGI path
and the stdlib http.server path behave identically.

PythonAnywhere setup: in the web app's WSGI configuration file,
add this directory to sys.path and import `application` from here:

    import sys
    sys.path.insert(0, '/home/<user>/rlibook-converter-lite')
    from wsgi import application

Set CONVERTER_SECRET + OCRSPACE_API_KEY in the web app's env
section (the user pastes CONVERTER_SECRET himself, never in chat).
Jobs persist under CONVERTER_JOBS_DIR (default jobs/ next to the
code) so a worker reload never silently loses a job: interrupted
jobs are marked failed (interrupted_by_reload) and the bot is told
via callback.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server_lite  # noqa: E402

_REASONS = {
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    401: "Unauthorized",
    404: "Not Found",
    413: "Payload Too Large",
    415: "Unsupported Media Type",
    500: "Internal Server Error",
}


def _headers_from_environ(environ: dict) -> dict:
    """WSGI environ -> lower-cased plain header dict (core format)."""
    headers = {}
    for key, value in environ.items():
        if key.startswith("HTTP_"):
            headers[key[5:].replace("_", "-").lower()] = value
    if environ.get("CONTENT_TYPE"):
        headers["content-type"] = environ["CONTENT_TYPE"]
    if environ.get("CONTENT_LENGTH"):
        headers["content-length"] = environ["CONTENT_LENGTH"]
    return headers


def application(environ, start_response):
    method = environ.get("REQUEST_METHOD", "GET")
    path = environ.get("PATH_INFO", "/")
    if environ.get("QUERY_STRING"):
        path += "?" + environ["QUERY_STRING"]
    headers = _headers_from_environ(environ)
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    body = b""
    stream = environ.get("wsgi.input")
    if stream is not None and method == "POST" and length > 0:
        # Bound the read: anything over the cap is a 413 in the core.
        body = stream.read(server_lite.MAX_INPUT_BYTES + 1)
    # Binary routes (/compress) answer with the file itself, not JSON.
    file_result = server_lite.dispatch_file(method, path, headers, body)
    if file_result is not None:
        status, content_type, data, extra = file_result
        response_headers = [
            ("Content-Type", content_type),
            ("Content-Length", str(len(data))),
        ] + list(extra.items())
        start_response(
            f"{status} {_REASONS.get(status, 'OK')}", response_headers
        )
        return [data]
    status, payload = server_lite.dispatch(method, path, headers, body)
    raw = json.dumps(payload).encode()
    start_response(
        f"{status} {_REASONS.get(status, 'OK')}",
        [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(raw))),
        ],
    )
    return [raw]
