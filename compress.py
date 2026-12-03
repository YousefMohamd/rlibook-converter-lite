#!/usr/bin/env python3
"""RliBook free book compression at request time (2026-12-01).

Shrinks a book BEFORE it is emailed to a Kindle / downloaded by the
user, so the (slow) delivery is smaller and faster. Stream/in-memory
only: no book file is ever stored on disk, and temp bytes are dropped
when the response is sent.

  compress_epub(data) -> (bytes, stats)
  compress_pdf(data)  -> (bytes, stats)

EPUB: unzip, downscale embedded images (Pillow, max width 1200 px,
JPEG quality ~75, PNG kept only when it has transparency), re-zip
with maximum deflate, mimetype first + stored (EPUB spec).
PDF (PyMuPDF): downscale embedded images to ~150 DPI equivalent
against their displayed size on the page, re-encode JPEG quality
~70, garbage-collect + deflate on save. Page count and extractable
text are preserved (verified by the tests + the measurement table).

Both functions NEVER raise: a corrupt/unsupported input returns the
original bytes unchanged with stats["error"] set, so the delivery
path can always fall back to sending the original file.

Only public catalog books get compressed automatically in the
delivery path. A user's PERSONAL book (owned/paid, Add-a-book flow)
must NOT be compressed without their explicit choice in that flow.
"""
from __future__ import annotations

import io
import zipfile

# ---------------------------------------------------------------- helpers

def _stats(original: int, result: bytes, **extra) -> dict:
    saved = original - len(result)
    pct = round(100.0 * saved / original, 1) if original else 0.0
    stats = {
        "original_bytes": original,
        "compressed_bytes": len(result),
        "saved_pct": pct,
        "images_processed": 0,
        "images_downscaled": 0,
        "kept_original": len(result) == original and saved == 0,
        "error": None,
    }
    stats.update(extra)
    return stats


def _reencode_image(raw: bytes, max_width: int, quality: int,
                    for_pdf: bool = False) -> bytes | None:
    """Downscale + re-encode one image. Returns new bytes, or None
    when the image must be left alone (decode failure, transparency,
    JPEG2000, already small enough and already JPEG)."""
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception:
        return None
    if img.mode in ("RGBA", "LA", "PA") or (
        img.mode == "P" and "transparency" in img.info
    ):
        # Transparency: a JPEG cannot carry it. The EPUB path keeps
        # such PNGs (downscaled, still PNG); the PDF path skips them
        # earlier via the SMask check, so this is a second guard.
        if for_pdf:
            return None
        if img.width <= max_width:
            return None
        img = img.resize(
            (max_width, round(img.height * max_width / img.width)),
            Image.LANCZOS,
        )
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    width, height = img.size
    # Note: no early return for "already JPEG and within width" —
    # a q95 JPEG re-encoded at q75 is still a real saving, and the
    # caller only keeps the new bytes when they are smaller.
    if width > max_width:
        img = img.resize(
            (max_width, round(height * max_width / width)), Image.LANCZOS
        )
    if img.mode in ("1", "L"):
        img = img.convert("L")
    elif img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- EPUB

_IMAGE_EXTS = (".jpg", ".jpeg", ".png")


def compress_epub(data: bytes, max_width: int = 1200,
                  jpeg_quality: int = 75) -> tuple[bytes, dict]:
    """Compress an EPUB's embedded images and re-zip with max deflate.

    Preserves every non-image entry byte-for-byte and keeps the
    mimetype entry first and stored, so the result stays a valid
    EPUB 3 file. Never raises: corrupt input -> original + error.
    """
    original = len(data)
    try:
        zin = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001 — corrupt input is a passthrough
        return data, _stats(original, data, error=f"not_a_valid_epub: {e}"[:200])
    try:
        infos = zin.infolist()
        if not any(i.filename == "mimetype" for i in infos):
            return data, _stats(original, data, error="not_an_epub_no_mimetype")
        out = io.BytesIO()
        processed = downscaled = 0
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED,
                             compresslevel=9) as zout:
            # mimetype MUST be first and stored (EPUB spec).
            try:
                mime = zin.read("mimetype")
            except KeyError:
                mime = b"application/epub+zip"
            zout.writestr(
                zipfile.ZipInfo("mimetype"), mime,
                compress_type=zipfile.ZIP_STORED,
            )
            for info in infos:
                if info.filename == "mimetype":
                    continue
                blob = zin.read(info.filename)
                name_lower = info.filename.lower()
                if name_lower.endswith(_IMAGE_EXTS):
                    processed += 1
                    new = _reencode_image(blob, max_width, jpeg_quality)
                    if new is not None and len(new) < len(blob):
                        blob = new
                        downscaled += 1
                # Keep the original entry metadata (name, date).
                zout.writestr(info, blob,
                              compress_type=zipfile.ZIP_DEFLATED,
                              compresslevel=9)
        result = out.getvalue()
    except Exception as e:  # noqa: BLE001 — corrupt input is a passthrough
        return data, _stats(original, data, error=f"epub_compress_failed: {e}"[:200])
    finally:
        zin.close()
    if len(result) >= original:
        # Re-zipping did not help (already-compressed images): send
        # the original rather than a larger file.
        return data, _stats(original, data, images_processed=processed,
                            images_downscaled=downscaled)
    return result, _stats(original, result, images_processed=processed,
                          images_downscaled=downscaled)


# ---------------------------------------------------------------- PDF

def _pdf_image_target(xref_info: tuple, rects, max_dpi: int) -> int | None:
    """Target pixel width for one image, from its displayed size.

    Returns None when the image is already at/below max_dpi on the
    page (nothing to gain by downscaling)."""
    _xref, _smask, width, _height = xref_info[0], xref_info[1], xref_info[2], xref_info[3]
    if not rects:
        return None
    # Largest displayed rect wins (an image reused at several sizes
    # must stay sharp at its largest display).
    rect = max(rects, key=lambda r: r.width * r.height)
    if rect.width <= 0:
        return None
    displayed_in = rect.width / 72.0
    target = int(displayed_in * max_dpi)
    if width <= target:
        return None
    return max(target, 16)


def compress_pdf(data: bytes, max_dpi: int = 150,
                 jpeg_quality: int = 70) -> tuple[bytes, dict]:
    """Compress a PDF's embedded images + garbage-collect + deflate.

    Page count and extractable text are preserved. Never raises:
    corrupt/encrypted input -> original + error.
    """
    original = len(data)
    try:
        import pymupdf
    except ImportError:
        try:
            import fitz as pymupdf  # type: ignore[no-redef]
        except ImportError as e:
            return data, _stats(original, data,
                                error=f"pymupdf_missing: {e}"[:200])
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:  # noqa: BLE001 — corrupt input is a passthrough
        return data, _stats(original, data, error=f"not_a_valid_pdf: {e}"[:200])
    try:
        if doc.is_encrypted:
            return data, _stats(original, data, error="encrypted_pdf")
        pages = doc.page_count
        if pages == 0:
            return data, _stats(original, data, error="empty_pdf", pages=0)
        processed = downscaled = 0
        seen: set[int] = set()
        for pno in range(pages):
            page = doc[pno]
            for info in page.get_images(full=True):
                xref = info[0]
                smask = info[1]
                if xref == 0 or xref in seen:
                    continue
                seen.add(xref)
                if smask != 0:
                    continue  # transparency mask — never touch
                processed += 1
                try:
                    rects = page.get_image_rects(xref)
                    target = _pdf_image_target(info, rects, max_dpi)
                    if target is None:
                        continue
                    extracted = doc.extract_image(xref)
                    raw = extracted["image"]
                    if extracted.get("ext") in ("jpx", "jp2"):
                        continue  # JPEG2000: Pillow may not decode it
                    new = _reencode_image(raw, target, jpeg_quality,
                                          for_pdf=True)
                    if new is None or len(new) >= len(raw):
                        continue
                    new_w = None
                    # New pixel dimensions, for the image dictionary.
                    from PIL import Image as _Image
                    with _Image.open(io.BytesIO(new)) as im:
                        new_w, new_h = im.size
                    # compress=False is ESSENTIAL: update_stream()
                    # zlib-compresses by default and sets FlateDecode;
                    # our bytes are already JPEG, so they must be
                    # stored raw under /DCTDecode (a mismatch renders
                    # as "Not a JPEG file: starts with 0x78 0xda").
                    doc.update_stream(xref, new, compress=False)
                    doc.xref_set_key(xref, "Width", str(new_w))
                    doc.xref_set_key(xref, "Height", str(new_h))
                    doc.xref_set_key(xref, "BitsPerComponent", "8")
                    doc.xref_set_key(xref, "ColorSpace", "/DeviceRGB")
                    doc.xref_set_key(xref, "Filter", "/DCTDecode")
                    # A FlateDecode image may carry DecodeParms
                    # (predictor); stale parms under DCTDecode corrupt
                    # the stream, so drop the key entirely.
                    doc.xref_set_key(xref, "DecodeParms", "null")
                    if extracted.get("colorspace") in ("DeviceGray",):
                        doc.xref_set_key(xref, "ColorSpace", "/DeviceGray")
                    downscaled += 1
                except Exception:
                    # One bad image must never kill the whole book.
                    continue
        buf = io.BytesIO()
        doc.save(buf, garbage=4, deflate=True)
        result = buf.getvalue()
    except Exception as e:  # noqa: BLE001 — corrupt input is a passthrough
        return data, _stats(original, data, error=f"pdf_compress_failed: {e}"[:200])
    finally:
        try:
            doc.close()
        except Exception:
            pass
    if len(result) >= original:
        return data, _stats(original, data, pages=pages,
                            images_processed=processed,
                            images_downscaled=downscaled)
    return result, _stats(original, result, pages=pages,
                          images_processed=processed,
                          images_downscaled=downscaled)


# ---------------------------------------------------------------- sniffing

def detect_kind(data: bytes) -> str | None:
    """'pdf' / 'epub' from magic bytes, else None."""
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                if "mimetype" in z.namelist():
                    return "epub"
        except Exception:
            return None
    return None
