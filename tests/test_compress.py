#!/usr/bin/env python3
"""Tests for free book compression at request time (compress.py +
POST /compress in server_lite.py). Offline: no network beyond
localhost. Checks:
  - EPUB round-trip: big photo + transparent PNG + opaque PNG ->
    smaller file, mimetype first + stored, all entries preserved,
    transparent PNG stays PNG (downscaled), opaque PNG becomes
    JPEG only when smaller
  - EPUB already small (text + tiny cover) -> original returned
    untouched (kept_original, 0% saved)
  - PDF round-trip: photo pages -> smaller file, page count
    identical, text extractable, rendered pages non-blank and
    image streams decode (regression: update_stream(compress=)
    must be False for JPEG bytes, or renders fail with
    "Not a JPEG file: starts with 0x78 0xda")
  - PDF text-only (no images) -> pages preserved, never larger
  - corrupt-input passthrough: garbage bytes / truncated zip /
    bad PDF -> original bytes back + stats error flag, never raise
  - stats correctness: original/compressed byte counts, saved_pct
    math, kept_original flag
  - detect_kind sniffing (pdf / epub / garbage)
  - POST /compress (live server): 200 + compressed file + the
    three X-Compress-* headers, auth 401, bad type 415, bad
    max_dpi 400, corrupt input 200 + original + X-Compress-Error,
    empty body 400, octet-stream sniffing
  - WSGI shim: POST /compress through wsgi.application returns
    the binary + headers; GET /health still answers JSON
Prints PASS/FAIL per check; exit 0 only when all pass.
Run:  CONVERTER_SECRET=test-secret python3 tests/test_compress.py
"""
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error
import zipfile
from pathlib import Path

LITE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LITE_DIR))

os.environ["CONVERTER_SECRET"] = "test-secret-compress"

import pymupdf  # noqa: E402
from PIL import Image  # noqa: E402

import compress as comp  # noqa: E402
import server_lite  # noqa: E402

SECRET = "test-secret-compress"
LITE_PORT = 18781

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def make_photo(w=1200, h=900, quality=95, seed=7):
    random.seed(seed)
    img = Image.effect_noise((w, h), 40).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def make_pdf_with_photo(n_pages=2):
    photo = make_photo(2400, 1800)
    doc = pymupdf.open()
    for i in range(n_pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 60), f"Compression test page {i + 1} hello world", fontsize=14)
        page.insert_image(pymupdf.Rect(72, 100, 472, 400), stream=photo)
    data = doc.tobytes(garbage=4, deflate=True)
    doc.close()
    return data, photo


def make_epub_with_images():
    photo = make_photo(1600, 1000)
    tr = Image.new("RGBA", (1600, 1000), (255, 0, 0, 128))
    tb = io.BytesIO()
    tr.save(tb, format="PNG")
    opaque = Image.effect_noise((1600, 1000), 40).convert("RGB")
    ob = io.BytesIO()
    opaque.save(ob, format="PNG")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                   compress_type=zipfile.ZIP_STORED)
        z.writestr("OEBPS/c.xhtml", "<html/>")
        z.writestr("OEBPS/img.jpg", photo)
        z.writestr("OEBPS/tr.png", tb.getvalue())
        z.writestr("OEBPS/op.png", ob.getvalue())
    return buf.getvalue()


def http(method, url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()
    except urllib.error.URLError:
        return 0, {}, b""


def wait_for(pred, timeout=30, what="condition"):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.2)
    print(f"TIMEOUT waiting for {what}")
    return False


def main():
    # --- unit: EPUB round-trip ---
    epub = make_epub_with_images()
    out, st = comp.compress_epub(epub)
    check("epub compresses smaller", len(out) < len(epub),
          f"{len(epub)} -> {len(out)}")
    check("epub stats original_bytes", st["original_bytes"] == len(epub))
    check("epub stats compressed_bytes", st["compressed_bytes"] == len(out))
    check("epub stats saved_pct math",
          st["saved_pct"] == round(100 * (len(epub) - len(out)) / len(epub), 1))
    check("epub stats no error", st["error"] is None)
    check("epub stats images_processed=3", st["images_processed"] == 3,
          str(st["images_processed"]))
    check("epub stats images_downscaled=3", st["images_downscaled"] == 3,
          str(st["images_downscaled"]))
    z = zipfile.ZipFile(io.BytesIO(out))
    check("epub mimetype first", z.namelist()[0] == "mimetype")
    check("epub mimetype stored",
          z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED)
    check("epub entries preserved",
          z.namelist() == zipfile.ZipFile(io.BytesIO(epub)).namelist())
    tr2 = z.read("OEBPS/tr.png")
    tr_orig = len(zipfile.ZipFile(io.BytesIO(epub)).read("OEBPS/tr.png"))
    check("epub transparent PNG stays PNG",
          tr2[:8] == b"\x89PNG\r\n\x1a\n")
    check("epub transparent PNG downscaled", len(tr2) < tr_orig,
          f"{tr_orig} -> {len(tr2)}")
    op2 = z.read("OEBPS/op.png")
    check("epub opaque PNG becomes JPEG when smaller",
          op2[:2] == b"\xff\xd8", f"first bytes {op2[:2]!r}")

    # --- unit: DPI choice maps to EPUB max width (2026-12-01) ---
    # 150 DPI (recommended) -> 1200 px, 100 -> 800 px, 72 -> 576 px.
    out_72, _ = comp.compress_epub(epub, max_width=576)
    out_100, _ = comp.compress_epub(epub, max_width=800)
    check("epub 72dpi (576px) smaller than 150dpi (1200px)",
          len(out_72) < len(out), f"{len(out_72)} vs {len(out)}")
    check("epub 100dpi (800px) between 72 and 150",
          len(out_72) < len(out_100) < len(out),
          f"72={len(out_72)} 100={len(out_100)} 150={len(out)}")
    z72 = zipfile.ZipFile(io.BytesIO(out_72))
    img72 = Image.open(io.BytesIO(z72.read("OEBPS/img.jpg")))
    check("epub 72dpi image is 576px wide", img72.size[0] == 576,
          str(img72.size))
    z150 = zipfile.ZipFile(io.BytesIO(out))
    img150 = Image.open(io.BytesIO(z150.read("OEBPS/img.jpg")))
    check("epub 150dpi image is 1200px wide", img150.size[0] == 1200,
          str(img150.size))

    # --- unit: EPUB already small -> original untouched ---
    small = server_lite.build_epub("tiny book", ["hello world"], "en")
    out_s, st_s = comp.compress_epub(small)
    check("epub already-small returns original", out_s == small)
    check("epub already-small kept_original", st_s["kept_original"] is True)
    check("epub already-small saved 0%", st_s["saved_pct"] == 0.0)

    # --- unit: PDF round-trip ---
    pdf, _photo = make_pdf_with_photo(2)
    out_p, st_p = comp.compress_pdf(pdf)
    check("pdf compresses smaller", len(out_p) < len(pdf),
          f"{len(pdf)} -> {len(out_p)}")
    check("pdf stats pages=2", st_p.get("pages") == 2, str(st_p.get("pages")))
    check("pdf stats no error", st_p["error"] is None)
    check("pdf stats saved_pct math",
          st_p["saved_pct"] == round(100 * (len(pdf) - len(out_p)) / len(pdf), 1))
    d = pymupdf.open(stream=out_p, filetype="pdf")
    check("pdf page count identical", d.page_count == 2)
    check("pdf text extractable",
          "Compression test page 1 hello world" in d[0].get_text())
    check("pdf text page 2 extractable",
          "Compression test page 2 hello world" in d[1].get_text())
    imgs = d[0].get_images(full=True)
    check("pdf image still present", len(imgs) == 1)
    # Photo displayed 400pt wide at 150 dpi -> ~833px target.
    check("pdf image downscaled to ~150dpi", 800 <= imgs[0][2] <= 860,
          f"width {imgs[0][2]}")
    # Regression: the replaced stream must actually decode — a
    # zlib-wrapped JPEG renders as "Not a JPEG file: 0x78 0xda"
    # and leaves a blank page. Render and check non-white pixels.
    rendered_ok = True
    for pno in range(d.page_count):
        pix = d[pno].get_pixmap(dpi=72)
        nonwhite = sum(1 for i in range(0, len(pix.samples), 997)
                       if pix.samples[i] < 250)
        if nonwhite == 0:
            rendered_ok = False
    check("pdf rendered pages non-blank (streams decode)", rendered_ok)
    d.close()

    # --- unit: PDF text-only (no images) ---
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "plain text only, no images here", fontsize=14)
    plain = doc.tobytes(garbage=4, deflate=True)
    doc.close()
    out_t, st_t = comp.compress_pdf(plain)
    check("pdf text-only never larger", len(out_t) <= len(plain))
    d2 = pymupdf.open(stream=out_t, filetype="pdf")
    check("pdf text-only pages preserved", d2.page_count == 1)
    check("pdf text-only text preserved",
          "plain text only" in d2[0].get_text())
    d2.close()

    # --- unit: corrupt-input passthrough (never raise) ---
    for label, fn, bad in (
        ("pdf garbage", comp.compress_pdf, b"%PDF-1.4 garbage \x00\x01\x02"),
        ("pdf empty", comp.compress_pdf, b""),
        ("pdf random", comp.compress_pdf, b"hello this is not a pdf at all"),
        ("epub garbage", comp.compress_epub, b"not a zip at all"),
        ("epub empty", comp.compress_epub, b""),
        ("epub truncated zip", comp.compress_epub, b"PK\x03\x04\x14\x00\x00"),
    ):
        try:
            out_b, st_b = fn(bad)
            check(f"corrupt {label} returns original", out_b == bad)
            check(f"corrupt {label} sets error flag", st_b.get("error") is not None,
                  str(st_b.get("error")))
            check(f"corrupt {label} saved 0%", st_b["saved_pct"] == 0.0)
        except Exception as e:  # noqa: BLE001
            check(f"corrupt {label} never raises", False, repr(e))

    # --- unit: detect_kind ---
    check("detect pdf", comp.detect_kind(b"%PDF-1.7 rest") == "pdf")
    check("detect epub", comp.detect_kind(epub) == "epub")
    check("detect garbage", comp.detect_kind(b"hello") is None)

    # --- live server: POST /compress (http.server shim) ---
    env = dict(os.environ)
    env["CONVERTER_SECRET"] = SECRET
    env["OCRSPACE_API_KEY"] = "fake-key-for-tests"
    env["CONVERTER_PORT"] = str(LITE_PORT)
    env["CONVERTER_HOST"] = "127.0.0.1"
    jobs_dir = tempfile.mkdtemp(prefix="conv-compress-jobs-")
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
        check("compress server starts + /health 200", ok)
        if not ok:
            print(proc.stdout.read() if proc.stdout else "")
            return 1
        base = f"http://127.0.0.1:{LITE_PORT}"
        auth = {"Authorization": f"Bearer {SECRET}"}

        status, hdrs, body = http(
            "POST", base + "/compress", data=pdf,
            headers={"Content-Type": "application/pdf", **auth},
        )
        check("endpoint pdf -> 200", status == 200, f"got {status}")
        check("endpoint pdf content-type",
              hdrs.get("Content-Type") == "application/pdf",
              str(hdrs.get("Content-Type")))
        check("endpoint pdf X-Compress-Original-Bytes",
              hdrs.get("X-Compress-Original-Bytes") == str(len(pdf)))
        check("endpoint pdf X-Compress-Bytes",
              hdrs.get("X-Compress-Bytes") == str(len(body)))
        check("endpoint pdf X-Compress-Saved-Pct present",
              hdrs.get("X-Compress-Saved-Pct") is not None)
        d3 = pymupdf.open(stream=body, filetype="pdf")
        check("endpoint pdf body valid, 2 pages", d3.page_count == 2)
        d3.close()

        status, hdrs, body = http(
            "POST", base + "/compress", data=epub,
            headers={"Content-Type": "application/epub+zip", **auth},
        )
        check("endpoint epub -> 200", status == 200, f"got {status}")
        check("endpoint epub content-type",
              hdrs.get("Content-Type") == "application/epub+zip")
        check("endpoint epub smaller",
              int(hdrs.get("X-Compress-Bytes", "0")) < len(epub))

        status, _h, _b = http(
            "POST", base + "/compress", data=pdf,
            headers={"Content-Type": "application/pdf"},
        )
        check("endpoint without secret -> 401", status == 401, f"got {status}")

        status, _h, _b = http(
            "POST", base + "/compress", data=b"hello",
            headers={"Content-Type": "text/plain", **auth},
        )
        check("endpoint bad type -> 415", status == 415, f"got {status}")

        status, _h, _b = http(
            "POST", base + "/compress?max_dpi=abc", data=pdf,
            headers={"Content-Type": "application/pdf", **auth},
        )
        check("endpoint bad max_dpi -> 400", status == 400, f"got {status}")
        status, _h, _b = http(
            "POST", base + "/compress?max_dpi=10", data=pdf,
            headers={"Content-Type": "application/pdf", **auth},
        )
        check("endpoint max_dpi out of range -> 400", status == 400,
              f"got {status}")
        status, hdrs, body = http(
            "POST", base + "/compress?max_dpi=100", data=pdf,
            headers={"Content-Type": "application/pdf", **auth},
        )
        check("endpoint max_dpi=100 -> 200", status == 200, f"got {status}")

        # DPI choice ordering on the live endpoint (2026-12-01):
        # 72 < 100 < 150 in output size, for both EPUB and PDF.
        _, _, epub_150 = http(
            "POST", base + "/compress?max_dpi=150", data=epub,
            headers={"Content-Type": "application/epub+zip", **auth},
        )
        _, _, epub_72 = http(
            "POST", base + "/compress?max_dpi=72", data=epub,
            headers={"Content-Type": "application/epub+zip", **auth},
        )
        check("endpoint epub max_dpi=72 smaller than max_dpi=150",
              len(epub_72) < len(epub_150),
              f"72={len(epub_72)} 150={len(epub_150)}")
        _, _, pdf_150 = http(
            "POST", base + "/compress?max_dpi=150", data=pdf,
            headers={"Content-Type": "application/pdf", **auth},
        )
        _, _, pdf_72 = http(
            "POST", base + "/compress?max_dpi=72", data=pdf,
            headers={"Content-Type": "application/pdf", **auth},
        )
        check("endpoint pdf max_dpi=72 smaller than max_dpi=150",
              len(pdf_72) < len(pdf_150),
              f"72={len(pdf_72)} 150={len(pdf_150)}")

        bad_pdf = b"%PDF-1.4 garbage \x00\x01\x02"
        status, hdrs, body = http(
            "POST", base + "/compress", data=bad_pdf,
            headers={"Content-Type": "application/pdf", **auth},
        )
        check("endpoint corrupt pdf -> 200 + original",
              status == 200 and body == bad_pdf, f"got {status}")
        check("endpoint corrupt pdf X-Compress-Error set",
              hdrs.get("X-Compress-Error") is not None)

        status, _h, _b = http(
            "POST", base + "/compress", data=b"",
            headers={"Content-Type": "application/pdf", **auth},
        )
        check("endpoint empty body -> 400", status == 400, f"got {status}")

        status, _h, body = http(
            "POST", base + "/compress", data=pdf,
            headers={"Content-Type": "application/octet-stream", **auth},
        )
        check("endpoint octet-stream sniffed as pdf",
              status == 200 and body[:5] == b"%PDF-", f"got {status}")

        big = b"0" * (11 * 1024 * 1024)
        status, _h, _b = http(
            "POST", base + "/compress", data=big,
            headers={"Content-Type": "application/pdf", **auth},
        )
        check("endpoint oversized -> 413", status == 413, f"got {status}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    # --- WSGI shim: POST /compress through wsgi.application ---
    sys.path.insert(0, str(LITE_DIR))
    import wsgi as wsgi_mod  # noqa: E402

    def call_wsgi(method, path, body=b"", headers=None, query=""):
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": (headers or {}).get("Content-Type", ""),
            "wsgi.input": io.BytesIO(body),
        }
        for k, v in (headers or {}).items():
            if k.lower() == "authorization":
                environ["HTTP_AUTHORIZATION"] = v
        captured = {}

        def start_response(status, response_headers):
            captured["status"] = status
            captured["headers"] = dict(response_headers)

        out = b"".join(wsgi_mod.application(environ, start_response))
        return captured["status"], captured["headers"], out

    status, hdrs, body = call_wsgi(
        "POST", "/compress", pdf,
        {"Content-Type": "application/pdf",
         "Authorization": f"Bearer {SECRET}"},
    )
    check("wsgi compress pdf -> 200", status.startswith("200"),
          str(status))
    check("wsgi compress pdf headers",
          hdrs.get("X-Compress-Original-Bytes") == str(len(pdf)))
    check("wsgi compress pdf body valid",
          body[:5] == b"%PDF-" and len(body) < len(pdf))
    status, hdrs, body = call_wsgi("GET", "/health")
    check("wsgi health still JSON 200", status.startswith("200")
          and json.loads(body).get("ok") is True)
    status, _h, _b = call_wsgi(
        "POST", "/compress", pdf, {"Content-Type": "application/pdf"})
    check("wsgi compress without secret -> 401", status.startswith("401"),
          str(status))

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s): {failures}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
