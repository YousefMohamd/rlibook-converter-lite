#!/usr/bin/env python3
"""Tests for the WSGI entry point + disk-persisted jobs (server_lite.py).

No network beyond localhost: a fake OCR.space server (records
requests, returns canned page text) + a fake callback receiver.
Checks:
  (a) WSGI app — GET /health via a fake WSGI environ, and a full
      /convert flow through the WSGI app (fake OCR + fake callback),
      including auth (401) and oversized input (413)
  (b) persistence — enqueue a job, kill the server, start a FRESH
      server process on the same jobs dir, then GET /job/<id> and
      GET /txt/<id> return the persisted result (no callback re-sent)
  (c) interrupted job — a queued job with no result (record.json +
      input.bin on disk, as left by a crash) becomes
      failed/interrupted_by_reload on startup and the failed
      callback is attempted
Prints PASS/FAIL per check; exit 0 only when all pass.
Run:  CONVERTER_SECRET=test-secret python3 tests/test_wsgi_persistence.py
"""
import base64
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

LITE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LITE_DIR))

import fitz  # PyMuPDF

SECRET = "test-secret-wsgi"
LITE_PORT = 18781
FAKE_OCR_PORT = 18782
CB_PORT = 18783

failures = []
ocr_requests = []
callbacks = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def make_pdf(n_pages):
    doc = fitz.open()
    for i in range(n_pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), f"This is test page number {i + 1} for conversion.", fontsize=14)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


class FakeOCR(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        ocr_requests.append(body)
        pages = 1
        try:
            start = body.find(b"%PDF-")
            if start >= 0:
                end = body.rfind(b"%%EOF")
                pdf = body[start : end + 5] if end > start else body[start:]
                pages = max(1, fitz.open(stream=pdf, filetype="pdf").page_count)
        except Exception:
            pass
        results = [
            {"ParsedText": f"FAKE OCR TEXT page {i + 1}\n", "FileParseExitCode": 1}
            for i in range(pages)
        ]
        raw = json.dumps({
            "ParsedResults": results,
            "OCRExitCode": 1,
            "IsErroredOnProcessing": False,
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakeCallback(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        callbacks.append(json.loads(self.rfile.read(length) or b"{}"))
        raw = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def http(method, url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError:
        return 0, b""


def wait_for(pred, timeout=30, what="condition"):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.2)
    print(f"TIMEOUT waiting for {what}")
    return False


def wsgi_call(app, method, path, headers=None, body=b""):
    """Drive a WSGI app with a hand-built environ (no HTTP server)."""
    headers = headers or {}
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": str(len(body)),
        "CONTENT_TYPE": headers.get("Content-Type", ""),
        "wsgi.input": io.BytesIO(body),
        "wsgi.errors": sys.stderr,
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
    }
    for k, v in headers.items():
        if k.lower() == "content-type":
            continue
        environ["HTTP_" + k.upper().replace("-", "_")] = v
    captured = {}

    def start_response(status, response_headers):
        captured["status"] = status
        captured["headers"] = response_headers

    raw = b"".join(app(environ, start_response))
    return int(captured["status"].split()[0]), json.loads(raw)


def start_lite(jobs_dir):
    env = dict(os.environ)
    env["CONVERTER_SECRET"] = SECRET
    env["OCRSPACE_API_KEY"] = "fake-key-for-tests"
    env["OCRSPACE_API_URL"] = f"http://127.0.0.1:{FAKE_OCR_PORT}/parse/image"
    env["CONVERTER_PORT"] = str(LITE_PORT)
    env["CONVERTER_HOST"] = "127.0.0.1"
    env["CONVERTER_JOBS_DIR"] = str(jobs_dir)
    proc = subprocess.Popen(
        [sys.executable, str(LITE_DIR / "server_lite.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    ok = wait_for(
        lambda: http("GET", f"http://127.0.0.1:{LITE_PORT}/health")[0] == 200,
        what="lite /health",
    )
    return proc, ok


def stop_lite(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def main():
    ocr_srv = ThreadingHTTPServer(("127.0.0.1", FAKE_OCR_PORT), FakeOCR)
    cb_srv = ThreadingHTTPServer(("127.0.0.1", CB_PORT), FakeCallback)
    threading.Thread(target=ocr_srv.serve_forever, daemon=True).start()
    threading.Thread(target=cb_srv.serve_forever, daemon=True).start()

    # --- (a) WSGI app, in-process ---
    jobs_a = Path(tempfile.mkdtemp(prefix="conv-wsgi-a-"))
    os.environ["CONVERTER_SECRET"] = SECRET
    os.environ["OCRSPACE_API_KEY"] = "fake-key-for-tests"
    os.environ["OCRSPACE_API_URL"] = f"http://127.0.0.1:{FAKE_OCR_PORT}/parse/image"
    os.environ["CONVERTER_JOBS_DIR"] = str(jobs_a)
    import wsgi as wsgi_app  # noqa: E402 — env must be set before import

    app = wsgi_app.application
    status, body = wsgi_call(app, "GET", "/health")
    check("wsgi GET /health -> 200 ok", status == 200 and body.get("ok") is True, f"got {status} {body}")
    check("wsgi health engine ocr-space", body.get("engine") == "ocr-space")

    pdf2 = make_pdf(2)
    status, _ = wsgi_call(app, "POST", "/convert", {"Content-Type": "application/pdf"}, pdf2)
    check("wsgi convert without secret -> 401", status == 401, f"got {status}")

    callbacks.clear()
    job_a = "wsgijob-" + "a" * 24
    status, body = wsgi_call(
        app, "POST", "/convert",
        {
            "Content-Type": "application/pdf",
            "Authorization": f"Bearer {SECRET}",
            "X-Convert-Job-Id": job_a,
            "X-Convert-Filename": "wsgi%20book.pdf",
            "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
            "X-Convert-Language": "en",
        },
        pdf2,
    )
    check("wsgi submit 2-page -> 202 + job_id", status == 202 and body.get("job_id") == job_a, f"got {status} {body}")
    got_cb = wait_for(lambda: len(callbacks) >= 1, what="wsgi callback")
    check("wsgi callback arrives", got_cb)
    if got_cb:
        check("wsgi callback status done", callbacks[0].get("status") == "done", str(callbacks[0])[:200])
        check("wsgi callback pages=2", callbacks[0].get("pages") == 2)
    status, body = wsgi_call(app, "GET", f"/job/{job_a}", {"Authorization": f"Bearer {SECRET}"})
    check("wsgi GET /job returns done + epub", status == 200 and body.get("status") == "done" and bool(body.get("epub_b64")), f"got {status}")
    if status == 200 and body.get("epub_b64"):
        z = zipfile.ZipFile(io.BytesIO(base64.b64decode(body["epub_b64"])))
        check("wsgi job epub has OCR text", "FAKE OCR TEXT" in z.read("OEBPS/chap1.xhtml").decode())
    status, body = wsgi_call(app, "GET", f"/txt/{job_a}", {"Authorization": f"Bearer {SECRET}"})
    check("wsgi GET /txt returns text", status == 200 and "FAKE OCR TEXT" in body.get("txt", ""), f"got {status}")
    status, _ = wsgi_call(app, "GET", f"/job/{job_a}")
    check("wsgi GET /job without secret -> 401", status == 401, f"got {status}")
    big = b"0" * (11 * 1024 * 1024)
    status, _ = wsgi_call(
        app, "POST", "/convert",
        {
            "Content-Type": "application/pdf",
            "Authorization": f"Bearer {SECRET}",
            "X-Convert-Job-Id": "wsgi-big",
            "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
        },
        big,
    )
    check("wsgi oversized input -> 413", status == 413, f"got {status}")
    check(
        "wsgi job persisted on disk",
        (jobs_a / job_a / "result.json").is_file()
        and (jobs_a / job_a / "input.bin").is_file(),
    )

    # --- (b) persistence across a real restart (fresh process) ---
    jobs_b = Path(tempfile.mkdtemp(prefix="conv-wsgi-b-"))
    callbacks.clear()
    proc, ok = start_lite(jobs_b)
    check("restart test: server starts", ok)
    job_b = "persistjob-" + "b" * 24
    try:
        status, body = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf2,
            headers={
                "Content-Type": "application/pdf",
                "Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": job_b,
                "X-Convert-Filename": "persist.pdf",
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
            },
        )
        check("restart test: submit -> 202", status == 202, f"got {status}")
        got_cb = wait_for(lambda: len(callbacks) >= 1, what="callback before restart")
        check("restart test: callback before restart", got_cb)
        n_cb_before = len(callbacks)
    finally:
        stop_lite(proc)
    # Fresh process, same jobs dir: in-memory state is gone.
    proc, ok = start_lite(jobs_b)
    check("restart test: fresh server starts", ok)
    try:
        status, body = http(
            "GET",
            f"http://127.0.0.1:{LITE_PORT}/job/{job_b}",
            headers={"Authorization": f"Bearer {SECRET}"},
        )
        check(
            "after restart GET /job returns persisted done",
            status == 200 and json.loads(body).get("status") == "done",
            f"got {status} {body[:200]}",
        )
        if status == 200:
            z = zipfile.ZipFile(io.BytesIO(base64.b64decode(json.loads(body).get("epub_b64", ""))))
            check("after restart job epub has OCR text", "FAKE OCR TEXT" in z.read("OEBPS/chap1.xhtml").decode())
        status, body = http(
            "GET",
            f"http://127.0.0.1:{LITE_PORT}/txt/{job_b}",
            headers={"Authorization": f"Bearer {SECRET}"},
        )
        check(
            "after restart GET /txt returns persisted text",
            status == 200 and "FAKE OCR TEXT" in json.loads(body).get("txt", ""),
            f"got {status}",
        )
        time.sleep(2)
        check(
            "restart does not re-send the callback",
            len(callbacks) == n_cb_before,
            f"callbacks went {n_cb_before} -> {len(callbacks)}",
        )
    finally:
        stop_lite(proc)

    # --- (c) interrupted job: queued on disk, no result ---
    jobs_c = Path(tempfile.mkdtemp(prefix="conv-wsgi-c-"))
    job_c = "interrupted-" + "c" * 24
    d = jobs_c / job_c
    d.mkdir(parents=True)
    (d / "record.json").write_text(json.dumps({
        "job_id": job_c,
        "filename": "crashed.pdf",
        "mime": "application/pdf",
        "language_override": "auto",
        "callback_url": f"http://127.0.0.1:{CB_PORT}/convert-callback",
        "created_at": time.time(),
        "status": "queued",
    }))
    (d / "input.bin").write_bytes(pdf2)
    callbacks.clear()
    proc, ok = start_lite(jobs_c)
    check("interrupted test: server starts", ok)
    try:
        got_cb = wait_for(
            lambda: any(
                c.get("job_id") == job_c and c.get("status") == "failed"
                for c in callbacks
            ),
            what="interrupted failed callback",
        )
        check("interrupted job -> failed callback sent", got_cb)
        if got_cb:
            cb = next(c for c in callbacks if c.get("job_id") == job_c)
            check(
                "interrupted callback error=interrupted_by_reload",
                cb.get("error") == "interrupted_by_reload",
                str(cb.get("error")),
            )
        status, body = http(
            "GET",
            f"http://127.0.0.1:{LITE_PORT}/job/{job_c}",
            headers={"Authorization": f"Bearer {SECRET}"},
        )
        parsed = json.loads(body) if status == 200 else {}
        check(
            "interrupted job GET /job -> failed/interrupted_by_reload",
            status == 200
            and parsed.get("status") == "failed"
            and parsed.get("error") == "interrupted_by_reload",
            f"got {status} {body[:200]}",
        )
        check(
            "interrupted job result persisted on disk",
            (d / "result.json").is_file(),
        )
    finally:
        stop_lite(proc)

    ocr_srv.shutdown()
    cb_srv.shutdown()

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s): {failures}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
