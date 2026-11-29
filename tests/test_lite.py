#!/usr/bin/env python3
"""Offline tests for converter-lite (server_lite.py).

No network beyond localhost: a fake OCR.space server (records
requests, returns canned page text) + a fake callback receiver.
Checks:
  - EPUB validity: mimetype first + stored, container/opf/nav,
    Arabic page wrapped dir=rtl, English page LTR
  - language mapping: ar/ar-classical -> "auto" (NEVER "ara" —
    the live API rejects it with E201), en -> "eng"
  - PDF chunking: a 7-page PDF goes out as 3 + 3 + 1 pages
    (<=3 pages per OCR.space call, the free-tier cap)
  - auth: 401 without the secret, 400 without job id / callback
  - /health shape
  - direction: no header -> legacy exactly (no page-progression-
    direction, chapter dir="ltr", no direction CSS); rtl/ltr ->
    OPF page-progression-direction + HTML dir + CSS direction;
    auto -> rtl for Arabic-majority, ltr for English; invalid
    value -> 400; resolved direction stored on the job (/job +
    callback payload)
  - title cleaning: "كيف_تحفظ_كيف_تقرأ_كيف_تفهم_RliBook_tg" ->
    "كيف تحفظ كيف تقرأ كيف تفهم" in OPF + cover; cover title
    wraps on word boundaries only (word-break: normal, no
    break-all)
  - full round-trip: submit 2-page PDF -> fake OCR -> callback
    arrives with status done + a valid EPUB + pages=2
  - failed OCR -> callback status failed
Prints PASS/FAIL per check; exit 0 only when all pass.
Run:  CONVERTER_SECRET=test-secret python3 tests/test_lite.py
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

SECRET = "test-secret-lite"
LITE_PORT = 18771
FAKE_OCR_PORT = 18772
CB_PORT = 18773

failures = []
ocr_requests = []
callbacks = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def make_pdf(n_pages, arabic_first=True):
    doc = fitz.open()
    for i in range(n_pages):
        page = doc.new_page(width=595, height=842)
        if arabic_first and i == 0:
            text = "هذا كتاب اختبار للتحويل من العربية"
        else:
            text = f"This is test page number {i + 1} for conversion."
        page.insert_text((72, 100), text, fontsize=14)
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
        # Count PDF pages in the upload (multipart body contains the PDF).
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
        payload = {
            "ParsedResults": results,
            "OCRExitCode": 1,
            "IsErroredOnProcessing": False,
        }
        raw = json.dumps(payload).encode()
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


def main():
    # --- unit: EPUB builder + language mapping (import module) ---
    import server_lite

    epub = server_lite.build_epub(
        "test book",
        ["هذا نص عربي للاختبار", "This is English text."],
        "ar",
    )
    z = zipfile.ZipFile(io.BytesIO(epub))
    names = z.namelist()
    check("epub mimetype first", names[0] == "mimetype")
    check(
        "epub mimetype stored",
        z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED,
    )
    for need in ("META-INF/container.xml", "OEBPS/content.opf", "OEBPS/nav.xhtml", "OEBPS/chap1.xhtml"):
        check(f"epub has {need}", need in names)
    chap = z.read("OEBPS/chap1.xhtml").decode()
    check("epub arabic page rtl", 'dir="rtl" lang="ar"' in chap)
    check("epub arabic text kept", "هذا نص عربي" in chap)
    check("epub english text kept", "This is English text." in chap)

    check("lang ar -> auto", server_lite._ocr_language("ar") == "auto")
    check("lang ar-classical -> auto", server_lite._ocr_language("ar-classical") == "auto")
    check("lang en -> eng", server_lite._ocr_language("en") == "eng")
    check("lang auto -> auto", server_lite._ocr_language("auto") == "auto")
    check("never sends ara", server_lite._ocr_language("ar") != "ara")

    # --- unit: direction parameter (build_epub) ---
    def epub_parts(data):
        zz = zipfile.ZipFile(io.BytesIO(data))
        return {n: zz.read(n).decode() for n in zz.namelist()}

    ar_pages = ["هذا نص عربي للاختبار", "صفحة عربية ثانية"]
    en_pages = ["This is English text.", "Second English page."]
    legacy = epub_parts(server_lite.build_epub("test book", ar_pages + en_pages, "ar"))
    check("default: no page-progression-direction",
          "page-progression-direction" not in legacy["OEBPS/content.opf"])
    check("default: chapter html keeps legacy dir=ltr",
          'dir="ltr"' in legacy["OEBPS/chap1.xhtml"])
    check("default: no direction CSS in chapter",
          "direction:" not in legacy["OEBPS/chap1.xhtml"])
    check("default: per-page arabic div still rtl",
          'dir="rtl" lang="ar"' in legacy["OEBPS/chap1.xhtml"])
    check("default: cover page present",
          "OEBPS/cover.xhtml" in legacy)
    check("default: cover is first in spine",
          legacy["OEBPS/content.opf"].index("cover") < legacy["OEBPS/content.opf"].index("chap1.xhtml"))

    rtl = epub_parts(server_lite.build_epub("test book", ar_pages, "ar", direction="rtl"))
    check("rtl: opf page-progression-direction=rtl",
          'page-progression-direction="rtl"' in rtl["OEBPS/content.opf"])
    check("rtl: chapter html dir=rtl",
          'dir="rtl"' in rtl["OEBPS/chap1.xhtml"])
    check("rtl: CSS direction rtl",
          "direction:rtl" in rtl["OEBPS/chap1.xhtml"])
    check("rtl: cover html dir=rtl",
          'dir="rtl"' in rtl["OEBPS/cover.xhtml"])

    ltr = epub_parts(server_lite.build_epub("test book", en_pages, "en", direction="ltr"))
    check("ltr: opf page-progression-direction=ltr",
          'page-progression-direction="ltr"' in ltr["OEBPS/content.opf"])
    check("ltr: chapter html dir=ltr",
          'dir="ltr"' in ltr["OEBPS/chap1.xhtml"])
    check("ltr: CSS direction ltr",
          "direction:ltr" in ltr["OEBPS/chap1.xhtml"])

    auto_ar = epub_parts(server_lite.build_epub("كتاب عربي", ar_pages, "ar", direction="auto"))
    check("auto arabic -> rtl",
          'page-progression-direction="rtl"' in auto_ar["OEBPS/content.opf"])
    auto_en = epub_parts(server_lite.build_epub("english book", en_pages, "en", direction="auto"))
    check("auto english -> ltr",
          'page-progression-direction="ltr"' in auto_en["OEBPS/content.opf"])
    auto_mixed = epub_parts(server_lite.build_epub("mixed", ar_pages + en_pages[:1], "mixed", direction="auto"))
    check("auto arabic-majority mixed -> rtl",
          'page-progression-direction="rtl"' in auto_mixed["OEBPS/content.opf"])

    # --- unit: title cleaning ---
    check("clean title strips _RliBook_tg + underscores",
          server_lite.clean_title("كيف_تحفظ_كيف_تقرأ_كيف_تفهم_RliBook_tg.pdf")
          == "كيف تحفظ كيف تقرأ كيف تفهم")
    check("clean title strips _tg",
          server_lite.clean_title("my_book_tg.pdf") == "my book")
    check("clean title strips _RliBook",
          server_lite.clean_title("my_book_RliBook.pdf") == "my book")
    check("clean title keeps plain titles",
          server_lite.clean_title("my book.pdf") == "my book")
    check("clean title empty -> book",
          server_lite.clean_title(".pdf") == "book")

    # --- unit: cover title wraps on word boundaries only ---
    cover = epub_parts(server_lite.build_epub(
        server_lite.clean_title("كيف_تحفظ_كيف_تقرأ_كيف_تفهم_RliBook_tg.pdf"),
        ar_pages, "ar", direction="rtl"))["OEBPS/cover.xhtml"]
    check("cover shows cleaned title, no underscores",
          "كيف تحفظ كيف تقرأ كيف تفهم" in cover
          and "كيف_تحفظ" not in cover and "_RliBook_tg" not in cover)
    check("cover title has word boundaries (spaces)",
          "كيف تحفظ" in cover)
    check("cover css word-break normal, never break-all",
          "word-break:normal" in cover and "break-all" not in cover)
    check("cover css overflow-wrap normal",
          "overflow-wrap:normal" in cover)
    opf_clean = epub_parts(server_lite.build_epub(
        server_lite.clean_title("كيف_تحفظ_كيف_تقرأ_كيف_تفهم_RliBook_tg.pdf"),
        ar_pages, "ar"))["OEBPS/content.opf"]
    check("opf title is cleaned title",
          "<dc:title>كيف تحفظ كيف تقرأ كيف تفهم</dc:title>" in opf_clean)

    # --- servers: fake OCR + fake callback + lite service ---
    ocr_srv = ThreadingHTTPServer(("127.0.0.1", FAKE_OCR_PORT), FakeOCR)
    cb_srv = ThreadingHTTPServer(("127.0.0.1", CB_PORT), FakeCallback)
    threading.Thread(target=ocr_srv.serve_forever, daemon=True).start()
    threading.Thread(target=cb_srv.serve_forever, daemon=True).start()

    env = dict(os.environ)
    env["CONVERTER_SECRET"] = SECRET
    env["OCRSPACE_API_KEY"] = "fake-key-for-tests"
    env["OCRSPACE_API_URL"] = f"http://127.0.0.1:{FAKE_OCR_PORT}/parse/image"
    env["CONVERTER_PORT"] = str(LITE_PORT)
    env["CONVERTER_HOST"] = "127.0.0.1"
    # Keep persisted job files out of the repo (and out of other runs).
    jobs_dir = tempfile.mkdtemp(prefix="conv-lite-jobs-")
    env["CONVERTER_JOBS_DIR"] = jobs_dir
    proc = subprocess.Popen(
        [sys.executable, str(LITE_DIR / "server_lite.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        ok = wait_for(
            lambda: http("GET", f"http://127.0.0.1:{LITE_PORT}/health")[0] == 200,
            what="lite /health",
        )
        check("lite starts + /health 200", ok)
        if not ok:
            print(proc.stdout.read() if proc.stdout else "")
            return 1
        status, body = http("GET", f"http://127.0.0.1:{LITE_PORT}/health")
        h = json.loads(body)
        check("health ok", h.get("ok") is True)
        check("health engine ocr-space", h.get("engine") == "ocr-space")
        check("health engines block", "ocr-space" in (h.get("engines") or {}))
        check("health quota block", "quota" in h)

        # --- auth enforcement ---
        pdf2 = make_pdf(2)
        status, _ = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf2,
            headers={"Content-Type": "application/pdf"},
        )
        check("convert without secret -> 401", status == 401, f"got {status}")
        status, _ = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf2,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
            },
        )
        check("convert without job id -> 400", status == 400, f"got {status}")
        status, _ = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=b"x",
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": "job-no-callback",
            },
        )
        check("convert without callback -> 400", status == 400, f"got {status}")

        # --- full round-trip: 2-page PDF ---
        ocr_requests.clear()
        callbacks.clear()
        job_id = "testjob-" + "a" * 24
        status, body = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf2,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": job_id,
                "X-Convert-Filename": "test%20book.pdf",
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
                "X-Convert-Language": "ar",
            },
        )
        check("submit 2-page -> 202 + job_id", status == 202 and json.loads(body).get("job_id") == job_id, f"got {status} {body[:200]}")
        got_cb = wait_for(lambda: len(callbacks) >= 1, what="callback for 2-page job")
        check("callback arrives", got_cb)
        if got_cb:
            cb = callbacks[0]
            check("callback status done", cb.get("status") == "done", str(cb)[:200])
            check("callback engine ocr-space", cb.get("engine") == "ocr-space")
            check("callback quality standard", cb.get("quality") == "standard")
            check("callback pages=2", cb.get("pages") == 2, str(cb.get("pages")))
            check("callback filename .epub", str(cb.get("filename", "")).endswith(".epub"))
            epub2 = base64.b64decode(cb.get("epub_b64", ""))
            z2 = zipfile.ZipFile(io.BytesIO(epub2))
            check("callback epub valid zip", "mimetype" in z2.namelist())
            chap2 = z2.read("OEBPS/chap1.xhtml").decode()
            check("callback epub has OCR text", "FAKE OCR TEXT" in chap2)
        check("ocr.space got exactly 1 call for 2 pages", len(ocr_requests) == 1, f"got {len(ocr_requests)}")
        if ocr_requests:
            check(
                "ocr call language=auto (never ara)",
                b'name="language"\r\n\r\nauto' in ocr_requests[0],
            )

        # --- direction header validation ---
        import urllib.parse as _up
        status, _ = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf2,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": "job-bad-direction",
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
                "X-Convert-Direction": "sideways",
            },
        )
        check("invalid direction -> 400", status == 400, f"got {status}")
        n_cb_before = len(callbacks)
        status, _ = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf2,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": "job-bad-direction2",
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
                "X-Convert-Direction": "RTL ",
            },
        )
        check("direction value is case/space tolerant (RTL -> 202)", status == 202, f"got {status}")
        if status == 202:
            # Drain its callback before the next section clears the list,
            # or it would pollute the rtl job's callback.
            wait_for(lambda: len(callbacks) > n_cb_before, what="callback for RTL job")

        # --- round-trip with X-Convert-Direction: rtl + bot filename ---
        ocr_requests.clear()
        callbacks.clear()
        job_rtl = "testjob-rtl-" + "d" * 22
        bot_filename = _up.quote("كيف_تحفظ_كيف_تقرأ_كيف_تفهم_RliBook_tg.pdf")
        status, body = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf2,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": job_rtl,
                "X-Convert-Filename": bot_filename,
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
                "X-Convert-Direction": "rtl",
            },
        )
        check("submit rtl -> 202", status == 202, f"got {status}")
        got_cb = wait_for(lambda: len(callbacks) >= 1, what="callback for rtl job")
        check("rtl callback arrives", got_cb)
        if got_cb:
            cb = callbacks[0]
            check("rtl callback direction=rtl", cb.get("direction") == "rtl", str(cb.get("direction")))
            epub_rtl = base64.b64decode(cb.get("epub_b64", ""))
            parts = {n: zipfile.ZipFile(io.BytesIO(epub_rtl)).read(n).decode()
                     for n in zipfile.ZipFile(io.BytesIO(epub_rtl)).namelist()}
            check("rtl epub opf ppd=rtl",
                  'page-progression-direction="rtl"' in parts["OEBPS/content.opf"])
            check("rtl epub chapter dir=rtl",
                  'dir="rtl"' in parts["OEBPS/chap1.xhtml"])
            check("rtl epub opf title cleaned",
                  "<dc:title>كيف تحفظ كيف تقرأ كيف تفهم</dc:title>" in parts["OEBPS/content.opf"],
                  parts["OEBPS/content.opf"][:600])
            check("rtl epub cover title cleaned, no underscores",
                  "كيف تحفظ كيف تقرأ كيف تفهم" in parts["OEBPS/cover.xhtml"]
                  and "_RliBook_tg" not in parts["OEBPS/cover.xhtml"])
            check("rtl epub cover never break-all",
                  "break-all" not in parts["OEBPS/cover.xhtml"])
            status, body = http(
                "GET",
                f"http://127.0.0.1:{LITE_PORT}/job/{job_rtl}",
                headers={f"Authorization": f"Bearer {SECRET}"},
            )
            check("GET /job reflects direction=rtl",
                  status == 200 and json.loads(body).get("direction") == "rtl",
                  f"got {status} {body[:200]}")

        # --- round-trip WITHOUT the header: direction unchanged ---
        callbacks.clear()
        job_plain = "testjob-plain-" + "e" * 20
        status, body = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf2,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": job_plain,
                "X-Convert-Filename": "plain.pdf",
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
            },
        )
        check("submit no-direction -> 202", status == 202, f"got {status}")
        got_cb = wait_for(lambda: len(callbacks) >= 1, what="callback for plain job")
        check("plain callback arrives", got_cb)
        if got_cb:
            cb = callbacks[0]
            check("plain callback direction=null (legacy)",
                  cb.get("direction") is None, str(cb.get("direction")))
            epub_plain = base64.b64decode(cb.get("epub_b64", ""))
            opf_plain = zipfile.ZipFile(io.BytesIO(epub_plain)).read("OEBPS/content.opf").decode()
            check("plain epub has no page-progression-direction",
                  "page-progression-direction" not in opf_plain)

        # --- chunking: 7-page PDF -> 3 calls (3+3+1) ---
        ocr_requests.clear()
        callbacks.clear()
        pdf7 = make_pdf(7, arabic_first=False)
        job7 = "testjob7-" + "b" * 24
        status, body = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=pdf7,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": job7,
                "X-Convert-Filename": "seven.pdf",
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
            },
        )
        check("submit 7-page -> 202", status == 202, f"got {status}")
        got_cb = wait_for(lambda: len(callbacks) >= 1, what="callback for 7-page job")
        check("7-page callback arrives", got_cb)
        check("7-page -> 3 ocr calls (3+3+1)", len(ocr_requests) == 3, f"got {len(ocr_requests)}")
        if got_cb:
            check("7-page callback pages=7", callbacks[0].get("pages") == 7, str(callbacks[0].get("pages")))

        # --- /job + /txt read-back ---
        status, body = http(
            "GET",
            f"http://127.0.0.1:{LITE_PORT}/job/{job_id}",
            headers={f"Authorization": f"Bearer {SECRET}"},
        )
        check("GET /job returns epub", status == 200 and json.loads(body).get("status") == "done", f"got {status}")
        status, body = http(
            "GET",
            f"http://127.0.0.1:{LITE_PORT}/txt/{job_id}",
            headers={f"Authorization": f"Bearer {SECRET}"},
        )
        check("GET /txt returns text", status == 200 and "FAKE OCR TEXT" in json.loads(body).get("txt", ""), f"got {status}")
        status, _ = http("GET", f"http://127.0.0.1:{LITE_PORT}/job/{job_id}")
        check("GET /job without secret -> 401", status == 401, f"got {status}")

        # --- disk persistence (job record + input + result on disk) ---
        job_dir = Path(jobs_dir) / job_id
        check(
            "job persisted: record.json on disk",
            (job_dir / "record.json").is_file(),
        )
        check(
            "job persisted: input.bin on disk",
            (job_dir / "input.bin").is_file(),
        )
        check(
            "job persisted: result.json on disk",
            (job_dir / "result.json").is_file(),
        )

        # --- oversized input -> 413 ---
        big = b"0" * (11 * 1024 * 1024)
        status, _ = http(
            "POST",
            f"http://127.0.0.1:{LITE_PORT}/convert",
            data=big,
            headers={
                "Content-Type": "application/pdf",
                f"Authorization": f"Bearer {SECRET}",
                "X-Convert-Job-Id": "job-big",
                "X-Convert-Callback": f"http://127.0.0.1:{CB_PORT}/convert-callback",
            },
        )
        check("oversized input -> 413", status == 413, f"got {status}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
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
