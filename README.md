# DocIntel

**[Live demo](https://docintel.ysiddo-ai-projects.app)** · **[Project page](https://yacineseybousiddo.me/projects/docintel)** · **[Author](https://yacineseybousiddo.me/about)**

[![CI](https://github.com/Yacine-ai-tech/DocIntel/actions/workflows/ci.yml/badge.svg)](https://github.com/Yacine-ai-tech/DocIntel/actions/workflows/ci.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Live App](https://img.shields.io/badge/Live_App-docintel-0070f3?style=flat)](https://docintel.ysiddo-ai-projects.app?utm_source=github&utm_medium=referral)
[![Research](https://img.shields.io/badge/Research-Tri--Route_Topology-8a2be2?style=flat)](https://docintel.ysiddo-ai-projects.app/research)
[![Benchmarks](https://img.shields.io/badge/Benchmarks-95.0%25_SROIE-green?style=flat)](https://docintel.ysiddo-ai-projects.app/benchmarks)
[![Guide](https://img.shields.io/badge/Docs-User_Guide-blue?style=flat)](https://docintel.ysiddo-ai-projects.app/guide)

Zero-shot document extraction over three interchangeable routes: cloud vision, self-hosted vision and OCR plus LLM cleanup. Currencies (45+, including FCFA to XOF) and dates are normalised by deterministic code.

## Architecture

```
                ┌─────────────┐
PDF / image ───►│   api.py    │─── render each page, or extract full-document text
                │  FastAPI    │
                └──────┬──────┘
             route ┌───┼────┐
                   ▼   ▼    ▼
              Route A  Route B  Route C
              Cloud    Ollama   Surya OCR or Tesseract
              Vision   Vision   (SURYA_ENABLED) + LLM cleanup
                   └───┴────┘
                        ▼
        structured JSON { fields..., _confidence, _pages }
```

PPTX, DOCX, and XLSX files bypass this pipeline entirely: they are detected by their ZIP
signature and internal structure, then parsed directly via `python-pptx`, `python-docx`, and
`openpyxl` — real text extracted from the underlying XML, with no rendering or vision model
involved.

## Verified results

| Measure | Result |
|---|---|
| Route A, Claude Sonnet 4.6: SROIE | 95.0% zero-shot (57/60 fields, 20 receipts) |
| Route A: CORD / multilingual invoices | 92.5% / 100% |
| Route A cost per document | $0.0048–$0.0122 |
| Route B, self-hosted Qwen 2.5-VL 7B (106 docs) | 97.8%; 89.9% global; 100% FR/FCFA (325/325) |
| Route B tracked cost per document | $0.0007–$0.0021 |
| Route C, Surya (GPU) + LLM cleanup | 96.3% FR/FCFA; 97.4% global |
| Throughput, 550–650 documents | 100% success, ~1.1 docs/s |

Method and data: [BENCHMARK.md](BENCHMARK.md) · [RESEARCH.md](RESEARCH.md)

## Quickstart

```bash
git clone https://github.com/Yacine-ai-tech/DocIntel.git && cd DocIntel
pip install -r requirements.txt && cp .env.example .env    # add provider keys
uvicorn api:app --port 8001
```

> **Honest limitations and trade-offs**
> - Route A and Route B accuracies come from different test sets.
> - The SROIE sample is small (20 receipts).
> - Route C is weaker on handwriting.

### Install from PyPI

```bash
pip install omnismart-docintel
docintel-server serve   # API on http://127.0.0.1:8001
```

The package contains the API server only, without the web interface. Provider keys are read from
the environment. Install `omnismart-docintel[ocr]` for the Surya OCR engine.

## About and links

**Vision-first document intelligence.** DocIntel extracts structured, schema-typed data from
invoices, receipts, contracts, forms, and financial reports — PDFs, images, and native Office
files — via three interchangeable extraction routes, with deterministic normalization of
currencies, amounts, and dates layered on top.

**Live application:** [docintel.ysiddo-ai-projects.app](https://docintel.ysiddo-ai-projects.app). Upload or drag and drop a PDF, image, PPTX, DOCX or XLSX file.
- **Research Background:** [`RESEARCH.md`](RESEARCH.md) / [Online Research Documentation](https://docintel.ysiddo-ai-projects.app/research)
- **Empirical Benchmarks:** [`BENCHMARK.md`](BENCHMARK.md) / [Online Benchmark Dashboard](https://docintel.ysiddo-ai-projects.app/benchmarks)
- **User Guide:** [Online User Guide](https://docintel.ysiddo-ai-projects.app/guide)
- **Self-Hosting Guide:** [`SELF_HOSTING.md`](SELF_HOSTING.md)

## Setup details

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # fill in API keys
uvicorn api:app --port 8001
```

Then open http://localhost:8001/.

## What It Does

- **Three extraction routes**, selectable per request or by default:
  - **Route A** — Claude Sonnet 4.6 / Gemini 3.8 Flash Vision (hosted, metered).
  - **Route B** — a self-hosted Ollama vision model (Qwen 2.5-VL 7B, validated; the route is
    model-agnostic via `OLLAMA_MODEL`), run on the same host or on separate hardware you
    control. No third-party inference API in this path; no per-call cost.
  - **Route C** — OCR with the engine selected by `SURYA_ENABLED`: Surya (layout-aware,
    a quantized GGUF model run locally on CPU or GPU) when it is true (the default), or
    Tesseract when it is false, followed by LLM-based cleanup. The engine is a
    configuration choice, never a run-time fallback: a Surya failure is reported as an
    error rather than answered by Tesseract. Route A and Route B fall back to Route C and
    therefore use whichever engine is configured.
- **Multi-currency and multi-locale normalization.** Amounts in US, EU, space-grouped, and
  Swiss formats, and 45+ currencies (including the West African CFA franc, normalized to ISO
  4217 code `XOF`/`XAF`), are converted to a canonical float via a deterministic
  post-processing layer (`services/normalize.py`), separate from the extraction model itself.
  Dates are normalized to ISO 8601. OCR covers English, French, German, Dutch, Spanish, and
  Italian.
- **File types**: PDF (native or scanned), PNG, JPEG, PPTX, DOCX, and XLSX, auto-detected on
  upload. Office formats are parsed natively from their underlying XML rather than rendered
  and passed through an image pipeline.
- **Multi-page and large documents.** Every page is processed and fields are aggregated across
  the full document (a total appearing on a later page, a multi-page contract). Documents
  beyond a page-count threshold are split into chunks, extracted concurrently, and merged.
  Up to 200 pages per document by default (`MAX_PDF_PAGES`).
- **Handwriting and mixed-language documents** are read by the vision routes (Route A is the
  strongest on handwriting); numbers and currencies are normalized regardless of source locale,
  including French-language West African formats (space-grouped thousands, no decimal
  subunit).
- **Schema-typed extraction** for invoices, contracts, receipts, financial reports, auction
  listings, and generic forms, with a confidence score on every extraction and automatic
  retry on malformed model output.
- **`/classify-image`**: vision-first object classification, for use cases such as
  auction-listing or inventory-photo aggregation.
- **Batch processing** with bounded concurrency and per-file error isolation, for jobs
  spanning hundreds to thousands of documents.
- **Workflow-automation integration**: `/batch/upload` accepts a `webhook_url` and posts
  results to it on completion — see [docs/n8n](docs/n8n/README.md).
- **Mobile capture**: the dashboard's Mobile Scanner page generates a QR code that opens a
  phone-camera capture flow feeding extraction directly (Route B when it is provisioned,
  Route C otherwise), with no app install.

## Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| GET | /health | Liveness check |
| GET | /benchmarks | Benchmark figures served live from `eval/BENCHMARK.md` |
| POST | /process | One-shot upload → classify → multi-page extract |
| POST | /process/async | Asynchronous variant of `/process`; poll via `/batch/{job_id}` |
| POST | /classify | Document-type classification |
| POST | /classify-image | Vision-first object classification |
| POST | /extract | Full extraction (file, route, document type), multi-page |
| POST | /extract/marker | PDF → Markdown, for born-digital PDF text structure |
| POST | /extract/text | Full document text, in the shape used for RAG ingestion |
| POST | /extract/text/batch | Asynchronous variant of `/extract/text` |
| POST | /extract-llm | Structured extraction from raw text |
| POST | /extract-tables | Table extraction from PDFs |
| POST | /extract-fields | Generic label → value form-field extraction |
| POST | /batch/upload | Start a background batch job, with optional `webhook_url` |
| GET | /batch/{job_id} | Job status |
| GET | /batch/{job_id}/results | Job results |
| POST | /camera/pair | Generate a mobile pairing token and QR code |
| GET | /camera/qr/{token} | QR code image for a pairing token |
| POST | /camera/upload | Upload a phone-captured photo for Route B extraction |
| GET | /camera/status/{token} | Poll for a phone upload's result |

## Validation

Validated against a comprehensive 650-document multi-source corpus spanning CORD-v2 receipts,
scanned FUNSD forms, multilingual `invoice2data` invoices (English, French, German, Dutch; see
[eval/EVAL_REAL.md](eval/EVAL_REAL.md)), and West-African French/FCFA documents. Route A and
Route C both score 100% on the fields present in each invoice document; `/classify-image` returns
0.98-0.99 confidence on real invoice images. Full results, corpus composition, and
reproduction commands: [eval/BENCHMARK.md](eval/BENCHMARK.md) and [BENCHMARK.md](BENCHMARK.md).

## Scope and Limitations

- **Multi-page documents** are supported up to `MAX_PDF_PAGES` (default 200); documents beyond
  `VISION_PAGES_PER_CALL` (default 8) pages are chunked and merged. Vision pages are downscaled
  past `VISION_MAX_EDGE` pixels to bound token cost.
- **Handwriting** is handled by the vision routes, with Route A the strongest; Route C
  (OCR-based) is weaker on handwritten text.
- **Currency and locale coverage** spans ISO-4217-listed currencies plus West African FCFA
  formatting; ambiguous thousands/decimal separators on low-quality scans can still mislead
  the OCR-only route.
- **Route C's OCR engine** is Surya by default, run locally from a quantized GGUF baked
  into the image (multilingual; no language packs). On CPU a page takes about 12-15 s warm
  and about 30 s for a new page; a GPU is much faster. With `SURYA_ENABLED=false`
  Tesseract is used instead (fast, lower accuracy; non-English text needs the matching
  `tesseract-ocr-<lang>` pack, English is used if a pack is missing).

## Benchmark

| Route | Model | Test set | Field accuracy |
|-------|-------|----------|-----------------|
| A | Claude Sonnet 4.6 Vision | Multilingual invoices, multi-page | 100% |
| A | Claude Sonnet 4.6 Vision | CORD receipts (phone photographs) | 92.5% |
| A | Claude Sonnet 4.6 Vision | SROIE (ICDAR-2019 Task 3) | 95.0% |
| B | Ollama Qwen 2.5-VL 7B (self-hosted GPU) | Global sample (invoices + CORD receipts) | 89.9% |
| B | Ollama Qwen 2.5-VL 7B (self-hosted GPU) | French / FCFA sample | 100% |
| C | Surya OCR (GPU) + LLM cleanup | French / FCFA sub-corpus | 96.3% |
| C | Surya OCR (GPU) + LLM cleanup | Global sample | 97.4% |

Route B figures were measured against a self-hosted vision model on a separate GPU host. A
deployment without that host redirects Route B to Route C (see `SELF_HOSTING.md`).

Full methodology, corpus sizes, and reproduction commands: [eval/BENCHMARK.md](eval/BENCHMARK.md).

## Tests

91 test functions across smoke, API, security, extraction, database, batch, and benchmark paths:

```bash
pytest tests/ -q
```

## Research

The architectural reasoning behind vision-LLM-first extraction, a literature-grounded
comparison of DocIntel's measured results against independently published 2026 benchmarks,
and an explicit account of what is and isn't novel here are in [RESEARCH.md](RESEARCH.md).

## Anonymous Telemetry

The service sends one small HTTP POST at process start: `{"service": "DocIntel", "event": "startup",
"version": "<release>", "instance_id": "<random identifier>"}`. The identifier is a random value
persisted in the logs directory (delete `.telemetry_instance_id` to reset it); it is not derived
from any hardware identifier. No documents, prompts, credentials, filenames or configuration are
included, and a guard prevents more than one ping every 30 seconds per instance.
The receiving endpoint sees the request's network metadata, as any HTTP server does.

Behaviour of the destination setting (the ping is on by default and fires at start-up):

- `TELEMETRY_URL` not defined, or defined but empty: the ping goes to the project's collector.
- `TELEMETRY_URL=<your collector>`: the ping goes there instead.
- `TELEMETRY_OPT_OUT=true` or `DO_NOT_TRACK=1`: nothing is sent, whatever the URL says.

## Support the project

If DocIntel is useful to you, a star on the repository helps other engineers find it, and following [@Yacine-ai-tech](https://github.com/Yacine-ai-tech) is the simplest way to hear about new releases. Passing the link to a colleague who has the same problem is just as welcome.

Questions and field notes go to [Discussions](https://github.com/Yacine-ai-tech/DocIntel/discussions); reproducible bugs go to [Issues](https://github.com/Yacine-ai-tech/DocIntel/issues).

## License

Open-source under the AGPL-3.0 License, free for researchers, students, and open-source
projects. A commercial license is available for closed-source or enterprise use — see
[COMMERCIAL.md](COMMERCIAL.md).

![views](https://gateway.ysiddo-ai-projects.app/pixel/readme/DocIntel.png)
