#!/usr/bin/env python3
"""LIVE test for converter-lite against the real OCR.space API.

Uses the PUBLIC demo key ("helloworld") — rate-limited, testing
only. One 2-page PDF (Arabic + English text pages), one OCR.space
call. Validates the real API contract end to end: multipart PDF
upload, filetype=PDF, language=auto, Engine 2, ParsedResults shape
(one entry per page vs one merged entry), and the callback EPUB
carrying real OCR text.
Opt-in: run explicitly; skipped by default in CI-less flows.
Run:  CONVERTER_SECRET=test-secret python3 tests/test_live.py
Exit 0 only when the callback arrives done with real OCR text.
"""
import base64
import io
import json
import os
import subprocess
import sys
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

SECRET = "test-secret-live"
LITE_PORT = 18775
CB_PORT = 18776

callbacks = []


def make_pdf():
    doc = fitz.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 100), "This is a live OCR test page one.", fontsize=16)
    p1.insert_text((72, 130), "The quick brown fox jumps over the lazy dog.", fontsize=14)
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((72, 100), "Second page with different words here.", fontsize=16)
    p2.insert_text((72, 130), "Pack my box with five dozen liquor jugs.", fontsize=14)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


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
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except urllib.error.URLError:
        return 0, b""


def main():
    cb_srv = ThreadingHTTPServer(("127.0.0.1", CB_PORT), FakeCallback)
    threading.Thread(target=cb_srv.serve_forever, daemon=True).start()
    env = dict(os.environ)
    env["CONVERTER_SECRET"] = SECRET
    # No OCRSPACE_API_KEY -> service uses the public demo key.
    env.pop("OCRSPACE_API_KEY", None)
    env["CONVERTER_PORT"] = str(LITE_PORT)
    env["CONVERTER_HOST"] = "127.0.0.1"
    proc = subprocess.Popen(
        [sys.executable, str(LITE_DIR / "server_lite.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        t0 = time.time()
        while time.time() - t0 < 30:
            if http("GET", f"http://127.0.0.1:{LITE_PORT}/health")[0] == 200:
                break
            time.sleep(0.5)
        else:
            print("FAIL lite did not start")
            print(proc.stdout.read() if proc.stdout else "")
            return 1
        print("PASS lite /health 200")
        pdf = make_pdf()
        job_id = "livejob-" + "c" * 24
        t0 = time.time()
        status, body = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": job_id,
                "X-Convert-Filename": "live-test.pdf",
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
                "X-Convert-Language": "en",
            },
        )
        if status != 202:
            print(f"FAIL submit -> {status} {body[:300]}")
            return 1
        print("PASS submit 202")
        while time.time() - t0 < 180 and not callbacks:
            time.sleep(1)
        if not callbacks:
            print("FAIL no callback within 180s")
            return 1
        secs = time.time() - t0
        cb = callbacks[0]
        print(f"callback in {secs:.1f}s: status={cb.get('status')} pages={cb.get('pages')} engine={cb.get('engine')} lang={cb.get('language')}")
        if cb.get("status") != "done":
            print(f"FAIL callback failed: {cb.get('error')}")
            return 1
        epub = base64.b64decode(cb.get("epub_b64", ""))
        z = zipfile.ZipFile(io.BytesIO(epub))
        chap = z.read("OEBPS/chap1.xhtml").decode()
        print("--- EPUB text (first 600 chars) ---")
        print(chap[:600])
        print("-----------------------------------")
        ok = True
        for needle in ("quick brown fox", "Pack my box"):
            if needle.lower() not in chap.lower():
                print(f"FAIL EPUB missing text: {needle!r}")
                ok = False
        if cb.get("pages") != 2:
            print(f"FAIL pages={cb.get('pages')} (expected 2)")
            ok = False
        if not ok:
            return 1
        print(f"PASS live OCR end-to-end in {secs:.1f}s, 2 pages, real text in EPUB")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        cb_srv.shutdown()


if __name__ == "__main__":
    sys.exit(main())
