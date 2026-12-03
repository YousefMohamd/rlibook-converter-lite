# RliBook converter-lite

Small OCR-to-EPUB service for the RliBook bot's in-chat `/convert`
flow (stage 1). It speaks the exact contract the bot already
implements (v4.8.44): `POST /convert` → OCR → build EPUB → `POST`
the result back to the bot's `/convert-callback`.

- **Engine:** OCR.space free tier (25,000 req/month, 500/day/IP,
  1 MB/file, 3 pages/PDF, Engine 2). PDFs are split into ≤3-page
  chunks, one call per chunk. No torch, no GPU, no local OCR.
- **Host:** PythonAnywhere free (Beginner) via `wsgi.py` — WSGI-only,
  no Docker, no sleep (no keep-alive ping needed), no card at signup.
  The Cloady second-app path was ruled out (the proxy already
  subscribes the whole free 0.5 vCPU / 1 GB) and Render free was
  ruled out (card gate at deploy). See `wsgi.py` for the setup.
- **Storage:** jobs are persisted to disk (`CONVERTER_JOBS_DIR`,
  default `jobs/` next to the code) so a worker reload never
  silently loses a job: `GET /job` and `GET /txt` answer from disk
  when the in-memory entry is gone, and a job cut off mid-flight is
  marked `failed` (`interrupted_by_reload`) with a failed callback
  to the bot. Finished jobs are kept at most 24 h (max 8 jobs /
  64 MB), then dropped from memory and disk.

## Endpoints

| Route | Auth | What it does |
|---|---|---|
| `GET /health` | none | `{"ok": true, "engine": "ocr-space", "queued": N, "quota": {...}, "jobs": {...}}` |
| `POST /convert` | `Bearer <CONVERTER_SECRET>` | Headers: `X-Convert-Job-Id`, `X-Convert-Filename` (URL-encoded), `X-Convert-Callback`, optional `X-Convert-Language` (`ar` / `ar-classical` / `en`), optional `X-Convert-Direction` (`rtl` / `ltr` / `auto`; absent = legacy behaviour exactly — no book-level direction; any other value → `400`). Body: raw PDF/image bytes (≤10 MB). → `202 {"job_id": ...}` |
| `GET /job/<id>` | Bearer | Job result when done (`epub_b64`, `pages`, `language`, …) |
| `GET /txt/<id>` | Bearer | Assembled plain text of a finished job |
| `POST /compress` | `Bearer <CONVERTER_SECRET>` | Body: raw PDF/EPUB bytes (≤ `CONVERTER_MAX_INPUT_MB`, default 10). `?max_dpi=<72..300, default 150>` — the bot's size choice: **150 (recommended, full quality), 100 (smaller), 72 (smallest)**. PDF honours the DPI directly; EPUB maps it to a max image width (150→1200 px, 100→800 px, 72→576 px). → `200` + the compressed file, with `X-Compress-Original-Bytes` / `X-Compress-Bytes` / `X-Compress-Saved-Pct` headers. A corrupt input returns the ORIGINAL bytes with `X-Compress-Error` set, so delivery never breaks. Nothing is stored on disk. See `compress.py` + `tests/test_compress.py`. |

Callback payload (to the bot): `{job_id, status: "done",
filename: "<name>.epub", epub_b64, quality: "standard", engine:
"ocr-space", language: "ar|en|mixed", pages, direction:
"rtl"|"ltr"|null}` or `{job_id, status: "failed", error}`. Retried
3 times. The EPUB title is cleaned from the filename
(underscores → spaces, trailing `_RliBook_tg` / `_tg` stripped)
and used in the OPF metadata and on the generic dark placeholder
cover page (`OEBPS/cover.xhtml`, first in the spine), whose title
wraps on word boundaries only.

## Environment variables

| Var | Required | Notes |
|---|---|---|
| `CONVERTER_SECRET` | **yes** | Shared Bearer secret — the SAME value as the bot's Cloudflare Worker secret `CONVERTER_SECRET`. The server refuses to start without it. |
| `OCRSPACE_API_KEY` | yes (prod) | Free OCR.space key (25k/mo). Defaults to the public demo key `helloworld` (rate-limited, testing only) when unset. |
| `PORT` | no | Cloady sets this. Default `8000`. |
| `CONVERTER_HOST` | no | Default `0.0.0.0`. |
| `CONVERTER_MAX_INPUT_MB` | no | Default `10` (matches the bot's cap). **User step (2026-12-01, verified 2026-12-04): set to `25` in the web app's WSGI file — add `os.environ["CONVERTER_MAX_INPUT_MB"] = "25"` before the `from wsgi import application` line (the PA web UI has no env-vars section) → Reload.** The bot's email cap is 20 MB, so a 25 MB input limit covers every book the bot will ever send (the limit is a guard, not a target); the repo default stays 10 — do NOT change it here, the WSGI value wins. |
| `OCRSPACE_API_URL` | no | Default `https://api.ocr.space/parse/image`. Overridable for tests. |
| `CONVERTER_JOBS_DIR` | no | Where job records, inputs and results persist on disk. Default `jobs/` next to the code (writable under the app home on PythonAnywhere). Never `/tmp` — it may be wiped while the app is idle. |

## Deploy (PythonAnywhere Beginner, free)

1. Create the Beginner account (username/email/password — no card
   at signup). Create a web app (Python 3.12, manual config).
2. In a console: `git clone` this repo (`YousefMohamd/rlibook-converter-lite`)
   and `pip install --user -r requirements.txt` (PyMuPDF + requests —
   both on the PythonAnywhere allowlist, as are `api.ocr.space` and
   `*.workers.dev` for the bot callback).
3. In the web app's WSGI configuration file, point it at this repo
   and import `application` from `wsgi.py` (see the docstring there).
4. Set env vars `CONVERTER_SECRET` (same value as the Worker secret
   — paste it in the dashboard yourself, never in chat) and
   `OCRSPACE_API_KEY` (free key from ocr.space/ocrapi) in the web
   app's env section. Reload the app.
5. Verify `GET <app-url>/health` returns `{"ok": true, ...}`.
6. Set the Worker secret `CONVERTER_URL` to the app URL
   (no bot code change, no redeploy needed — secrets are read
   per request). Verify a 2-page PDF converts end to end.
7. **Monthly renewal:** unused free web apps expire after 1 month
   (from Jan 2026) — renew via the emailed link every month or the
   converter goes offline. No watchdog keep-alive ping is needed
   (PythonAnywhere web apps do not sleep).

## Deploy (Cloady dashboard — NOT USED, kept for reference)

Ruled out 2026-11-27: the existing proxy already subscribes the
entire free 0.5 vCPU / 1 GB, so a second app would push the whole
workspace over the free threshold and make it billable. (The
0.5× split was rejected for the same reason — it risks pausing
the live proxy.) Steps below are historical only.

## Limits (honest)

- A 500-page book ≈ 167 OCR.space calls → ~150 such books/month
  max on the free quota, ~3 full books/day at the 500/day/IP cap.
  The service soft-caps at 450 calls/day and fails new jobs fast
  (`ocr_quota`) so the user falls back to the Mini App path.
- OCR.space Arabic quality is the floor, not the ceiling — the
  Mini App improvement path (stage 2) is the answer, not a
  different free OCR. Free searchable PDF has a watermark (not
  used here; output is EPUB + plain text).
- Stage 1 outputs: EPUB + TXT only. Stage 2 (later phase): DOCX
  output, R2 TTL-7d file storage, Mini App improvement loop,
  heavy GPU engines on demand.

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
CONVERTER_SECRET=test-secret .venv/bin/python tests/test_lite.py
CONVERTER_SECRET=test-secret .venv/bin/python tests/test_wsgi_persistence.py
CONVERTER_SECRET=test-secret .venv/bin/python tests/test_live.py  # opt-in, real OCR.space demo key
```

`tests/test_lite.py` covers: EPUB validity (mimetype first +
stored, RTL Arabic chapters), PDF chunking (≤3 pages, ≤1 MB),
auth enforcement (401 without secret), `/health` shape, a full
end-to-end submit → fake-OCR.space → callback → valid EPUB
round-trip, and disk persistence of the job (record + input +
result on disk). `tests/test_wsgi_persistence.py` covers: the
WSGI app (`GET /health`, full `/convert` flow, 401/413), a job
surviving a real process restart (fresh server, same jobs dir),
and an interrupted job becoming `failed`/`interrupted_by_reload`
with a failed callback on startup. `tests/test_live.py` (opt-in,
uses the public OCR.space demo key) does a real 2-page OCR call.
