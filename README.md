# RliBook converter-lite

Small OCR-to-EPUB service for the RliBook bot's in-chat `/convert`
flow (stage 1). It speaks the exact contract the bot already
implements (v4.8.44): `POST /convert` → OCR → build EPUB → `POST`
the result back to the bot's `/convert-callback`.

- **Engine:** OCR.space free tier (25,000 req/month, 500/day/IP,
  1 MB/file, 3 pages/PDF, Engine 2). PDFs are split into ≤3-page
  chunks, one call per chunk. No torch, no GPU, no local OCR.
- **Host:** second app in the SAME Cloady free workspace as the
  download proxy (no new provider, no card, no expiry). Sized
  small: one Python process, ~50–150 MB RAM idle, CPU only while
  a book is converting. Proxy + converter together must stay
  inside the workspace free limits (0.5 vCPU / 1 GB RAM / 5 GB
  SSD; 10 GB traffic, 1M requests, 4 CPU-hours, 360 GB-hours
  memory per month) — if any limit is ever exceeded the WHOLE
  workspace becomes billable, so watch the Cloady dashboard.
- **Storage:** none. Bytes live in memory only; finished jobs are
  kept at most 24 h (max 8 jobs / 64 MB), then dropped.

## Endpoints

| Route | Auth | What it does |
|---|---|---|
| `GET /health` | none | `{"ok": true, "engine": "ocr-space", "queued": N, "quota": {...}, "jobs": {...}}` — also the keep-alive ping (Cloady pauses apps after 7 idle days; the proxy-watchdog cron pings this every 10 min) |
| `POST /convert` | `Bearer <CONVERTER_SECRET>` | Headers: `X-Convert-Job-Id`, `X-Convert-Filename` (URL-encoded), `X-Convert-Callback`, optional `X-Convert-Language` (`ar` / `ar-classical` / `en`). Body: raw PDF/image bytes (≤10 MB). → `202 {"job_id": ...}` |
| `GET /job/<id>` | Bearer | Job result when done (`epub_b64`, `pages`, `language`, …) |
| `GET /txt/<id>` | Bearer | Assembled plain text of a finished job |

Callback payload (to the bot): `{job_id, status: "done",
filename: "<name>.epub", epub_b64, quality: "standard", engine:
"ocr-space", language: "ar|en|mixed", pages}` or `{job_id,
status: "failed", error}`. Retried 3 times.

## Environment variables

| Var | Required | Notes |
|---|---|---|
| `CONVERTER_SECRET` | **yes** | Shared Bearer secret — the SAME value as the bot's Cloudflare Worker secret `CONVERTER_SECRET`. The server refuses to start without it. |
| `OCRSPACE_API_KEY` | yes (prod) | Free OCR.space key (25k/mo). Defaults to the public demo key `helloworld` (rate-limited, testing only) when unset. |
| `PORT` | no | Cloady sets this. Default `8000`. |
| `CONVERTER_HOST` | no | Default `0.0.0.0`. |
| `CONVERTER_MAX_INPUT_MB` | no | Default `10` (matches the bot's cap). |
| `OCRSPACE_API_URL` | no | Default `https://api.ocr.space/parse/image`. Overridable for tests. |

## Deploy (Cloady dashboard)

1. Create a new app in the existing workspace from this repo
   (`YousefMohamd/rlibook-converter-lite`, Dockerfile at root).
   Keep the smallest resource preset so proxy + converter stay
   inside the free 0.5 vCPU / 1 GB.
2. Set env vars `CONVERTER_SECRET` (same value as the Worker
   secret — paste it in the dashboard, never in chat) and
   `OCRSPACE_API_KEY` (free key from ocr.space/ocrapi).
3. Deploy. Verify `GET <app-url>/health` returns `{"ok": true, ...}`.
4. Set the Worker secret `CONVERTER_URL` to the app URL
   (no bot code change, no redeploy needed — secrets are read
   per request). Verify a 2-page PDF converts end to end.
5. Add `<app-url>/health` to `~/workspace/rlibook-proxy-origins.conf`
   so the proxy-watchdog cron pings it every 10 minutes.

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
CONVERTER_SECRET=test-secret .venv/bin/python -m pytest tests/ -v
```

`tests/test_lite.py` covers: EPUB validity (mimetype first +
stored, RTL Arabic chapters), PDF chunking (≤3 pages, ≤1 MB),
auth enforcement (401 without secret), `/health` shape, and a
full end-to-end submit → fake-OCR.space → callback → valid EPUB
round-trip. `tests/test_live.py` (opt-in, needs a real
OCR.space key via env) does a real 2-page OCR call.
