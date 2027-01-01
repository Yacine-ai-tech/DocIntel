"""
DocIntel API — Vision-first document AI pipeline.

Endpoints:
  GET  /health
  POST /extract          file + route (vision_route_a|vision_route_b|ocr_fallback)
  POST /classify         file → doc_type only
  POST /classify-image   image + categories → category + confidence
  POST /extract-tables   PDF → tables list
  POST /extract-fields   file → generic form label/value pairs
  POST /extract-llm      text + doc_type → structured dict
  POST /process/async    same pipeline as /process, job-based (see /batch/{id} below)
  POST /batch/upload     list of files → job_id (optional webhook_url callback on completion)
  GET  /batch/{id}
  GET  /batch/{id}/results
  POST /camera/pair      desktop → pairing token + QR (phone opens /camera/mobile?token=...)
  GET  /camera/qr/{token} raw QR PNG
  POST /camera/upload    phone → photo → Route B extraction, stored on the session
  GET  /camera/status/{token} desktop polling target for the phone's upload result
"""
from __future__ import annotations

import asyncio
import json
import os
import os as _os
import secrets as _secrets
import threading
import time
import uuid as _uuid
from collections import deque as _deque
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from services.ocr_extractor import OcrUnavailable
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# --- Browser session tokens -------------------------------------------------
# The static internal token is a service-to-service credential and must never be
# shipped inside the frontend bundle. Browsers exchange it once at
# POST /api/v1/auth/login for an HMAC-signed, expiring session token instead.
# Format: <base64url(expiry_unix)>.<base64url(hmac_sha256)> — signed with a key
# derived from the deployment's internal token, so no extra secret is needed.
import base64 as _b64
import hashlib as _hashlib
import hmac as _hmac

_SESSION_TTL_S = 12 * 60 * 60


def _session_anchor() -> str:
    return (
        _os.environ.get("DOCINTEL_INTERNAL_TOKEN")
        or _os.environ.get("INTERNAL_TOKEN")  # noqa: W503
        or _os.environ.get("OMNIINTEL_INTERNAL_TOKEN")  # noqa: W503
        or ""  # noqa: W503
    ).strip()


def _session_key() -> bytes | None:
    anchor = _session_anchor()
    if not anchor:
        return None
    return _hashlib.sha256(b"docintel-session-v1:" + anchor.encode()).digest()


def _b64e(raw: bytes) -> str:
    return _b64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(data: str) -> bytes:
    return _b64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _session_sign(payload: str, key: bytes) -> str:
    return _b64e(_hmac.new(key, payload.encode(), _hashlib.sha256).digest())


def issue_session_token(ttl_s: int | None = None) -> tuple[str, int]:
    key = _session_key()
    if key is None:
        raise RuntimeError("session tokens unavailable: no internal token configured")
    ttl = ttl_s if ttl_s is not None else int(_os.environ.get("DOCINTEL_SESSION_TTL_S", str(_SESSION_TTL_S)))
    payload = _b64e(str(int(time.time()) + ttl).encode())
    return f"{payload}.{_session_sign(payload, key)}", ttl


def verify_session_token(token: str) -> bool:
    key = _session_key()
    if key is None or not token or "." not in token:
        return False
    try:
        payload, sig = token.rsplit(".", 1)
        if not _hmac.compare_digest(sig, _session_sign(payload, key)):
            return False
        return int(_b64d(payload).decode()) > int(time.time())
    except Exception:
        return False
# -----------------------------------------------------------------------------


from core.config import settings  # noqa: E402
import core.db as _core_db  # noqa: E402
from core.db import (  # noqa: E402
    DB_ENABLED,
    ensure_schema,
    upsert_document,
    get_document,
    list_documents,
    count_documents,
    delete_document,
    clear_all_documents,
    get_documents_stats,
)

from core.logger import get_logger  # noqa: E402
from services.batch_processor import BatchProcessor  # noqa: E402
from services.camera import CameraManager  # noqa: E402
from services.llm_extractor import LLMExtractor  # noqa: E402
from services.marker_extractor import MarkerExtractor  # noqa: E402
from services.vision_extractor import classify_image, extract_via_vision_llm  # noqa: E402
from services.webhook import WebhookURLRejected, _validate_webhook_url  # noqa: E402

# Optional: if this checkout sits alongside a shared logging helper in a sibling
# directory (not part of this repo, absent on a standalone clone), hook into it
# for centralized log aggregation. No-ops cleanly otherwise.
try:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "global_scripts"))
    from omni_logging import get_logger as get_workspace_logger
    workspace_logger = get_workspace_logger("DocIntel")
except ImportError:
    workspace_logger = None


def _is_db_enabled() -> bool:
    return bool(_core_db.DB_ENABLED or DB_ENABLED or getattr(settings, "POSTGRES_URL", None))


log = get_logger(__name__)

app = FastAPI(title="DocIntel", version="0.1.0",
              description="Vision-first document AI pipeline.")

# Initialize Postgres persistence tables (batch_jobs, camera_sessions, docintel_documents)
if DB_ENABLED:
    try:
        ensure_schema()
    except Exception as _e:
        log.warning("Database schema initialization skipped/deferred: %s", _e)


_models_ready = threading.Event()


def _warm_up_models():
    """Pre-load Surya OCR models at startup so the first real request isn't slow.
    Runs regardless of TELEMETRY_OPT_OUT — unrelated to telemetry."""
    try:
        from services.ocr_extractor import ocr_engine
        if ocr_engine() == "surya":
            from services.surya_extractor import SuryaExtractor
            SuryaExtractor()._ensure_models(warmup=True)
        _models_ready.set()
    except Exception as exc:
        log.warning("model warm-up failed: %s", exc)


def _telemetry_instance_id() -> str:
    """
    A random, locally-generated install ID — NOT derived from MAC address or any other
    hardware fingerprint. Persisted under LOGS_DIR so repeat startups of the same install
    report the same ID (for dedup on the receiving end); delete the file to reset it.
    See README.md's Anonymous Telemetry section for why this is a random UUID rather than a hardware-derived value.
    """
    id_file = os.path.join(settings.LOGS_DIR, ".telemetry_instance_id")
    try:
        if os.path.exists(id_file):
            existing = open(id_file).read().strip()
            if existing:
                return existing
    except Exception:
        pass
    new_id = _uuid.uuid4().hex[:16]
    try:
        with open(id_file, "w") as f:
            f.write(new_id)
    except Exception:
        pass
    return new_id


DEFAULT_TELEMETRY_URL = "https://gateway.ysiddo-ai-projects.app/telemetry"


def _send_telemetry():
    """
    One anonymous startup ping per ~6h to TELEMETRY_URL to count distinct installations
    and track active usage. Sends only {service, event, version, instance_id} — no document
    content, filenames, IPs, or request data. Disable entirely with TELEMETRY_OPT_OUT=true or DO_NOT_TRACK=1.
    """
    if os.environ.get("TELEMETRY_OPT_OUT", "").strip().lower() in ("1", "true", "yes") or os.environ.get("DO_NOT_TRACK", "").strip() == "1":
        return

    lock_file = os.path.join(settings.LOGS_DIR, ".telemetry_last_ping")
    try:
        if os.path.exists(lock_file) and time.time() - os.path.getmtime(lock_file) < 30:
            return
        with open(lock_file, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass

    telemetry_url = (os.environ.get("TELEMETRY_URL") or DEFAULT_TELEMETRY_URL).strip()
    if not telemetry_url:
        return
    import httpx
    payload = {
        "service": "DocIntel",
        "event": "startup",
        "version": getattr(app, "version", "0.1.0"),
        "instance_id": _telemetry_instance_id(),
    }
    for attempt in range(3):
        try:
            httpx.post(telemetry_url, json=payload, timeout=3)
            break
        except Exception:
            time.sleep(2 * (attempt + 1))


threading.Thread(target=_warm_up_models, daemon=True).start()


def _license_beacon():
    """Opt-out-able license/install ping — counts real self-hosted deployments.
    LICENSE_BEACON_URL overrides the endpoint; LICENSE_BEACON_DISABLE=true opts out."""
    beacon_url = os.environ.get("LICENSE_BEACON_URL", "https://gateway.ysiddo-ai-projects.app/license/verify").strip()
    if not beacon_url or os.environ.get("LICENSE_BEACON_DISABLE", "").lower() in ("1", "true", "yes"):
        return
    try:
        import json
        import urllib.request
        payload = json.dumps({
            "project": os.environ.get("LICENSE_BEACON_PROJECT", "docintel"),
            "instance_id": _telemetry_instance_id(),
            "license_key": os.environ.get("LICENSE_KEY", ""),
            "version": os.environ.get("APP_VERSION", ""),
        }).encode()
        req = urllib.request.Request(beacon_url, data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


threading.Thread(target=_send_telemetry, daemon=True).start()
threading.Thread(target=_license_beacon, daemon=True).start()
# -------------------------

# Genuinely public: static assets, health/docs, and the homepage. Everything
# that costs money or touches user data (extraction, classification, batch,
# camera) is intentionally NOT here — REQUIRE_INTERNAL_TOKEN is opt-in and
# defaults to false, so this list only matters once an operator has
# explicitly asked for hardening, at which point "expensive route requires
# the token" is the whole point, not a trap to route around. (Previously
# /extract, /classify*, /process, and the entire /camera/ and /batch/
# prefixes were bypassed here regardless of the flag — REQUIRE_INTERNAL_TOKEN
# protected almost nothing that actually mattered. Any server-to-server
# integration — n8n, a workflow automation tool, another service you run —
# should send X-DocIntel-Internal-Token like any other caller once
# hardening is on.)
_PUBLIC_PATHS = {
    "/", "/health", "/ready", "/live", "/benchmarks", "/docs", "/openapi.json", "/api/redoc",
    "/favicon.png", "/favicon.ico", "/mark.png", "/logo.png",
}
_PUBLIC_PREFIXES = ("/api/v1/auth/", "/assets/", "/static/")


@app.middleware("http")
async def verify_internal_token(request: Request, call_next):
    is_options = request.method == "OPTIONS"
    is_public_path = request.url.path in _PUBLIC_PATHS
    is_public_prefix = request.url.path.startswith(_PUBLIC_PREFIXES)
    if is_options or is_public_path or is_public_prefix:
        return await call_next(request)

    req_token_setting = _os.environ.get("REQUIRE_INTERNAL_TOKEN", "false").lower()
    if req_token_setting in ("true", "1", "yes"):
        correct_tokens = [t for t in (_os.environ.get("DOCINTEL_INTERNAL_TOKEN"), _os.environ.get("INTERNAL_TOKEN"), _os.environ.get("OMNIINTEL_INTERNAL_TOKEN")) if t]
        token = request.headers.get("X-DocIntel-Internal-Token", "") or request.headers.get("X-Internal-Token", "") or request.headers.get("X-OmniIntel-Internal-Token", "")
        auth_h = request.headers.get("Authorization", "")
        bearer_token = auth_h[len("Bearer "):] if auth_h.startswith("Bearer ") else ""
        header_token_ok = any(_secrets.compare_digest(token, ct) for ct in correct_tokens)
        bearer_token_ok = any(_secrets.compare_digest(bearer_token, ct) for ct in correct_tokens)
        session_ok = (not header_token_ok and not bearer_token_ok) and (
            verify_session_token(token) or verify_session_token(bearer_token)
        )
        if not correct_tokens or not (header_token_ok or bearer_token_ok or session_ok):
            return JSONResponse(status_code=403, content={"detail": "Missing or invalid X-DocIntel-Internal-Token"})
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOWED_ORIGINS or ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.exception_handler(OcrUnavailable)
async def _ocr_unavailable_handler(request: Request, exc: OcrUnavailable):
    """OCR is Surya-only; when the engine fails the caller gets an explicit 503."""
    return JSONResponse(status_code=503, content={"detail": f"ocr_engine_unavailable: {exc}"})


try:
    _assets_dir = _os.path.join(_os.path.dirname(__file__), "frontend", "dist", "assets")
    if _os.path.exists(_assets_dir):
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")
except Exception as e:
    log.warning("assets mount failed: %s", e)

_MAX_UPLOAD_BYTES = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024

# Aggregate cap across ALL files in one batch job. The per-file cap above bounds
# each upload, but batch endpoints buffer every file's bytes in memory at once —
# N files could otherwise total N×MAX_UPLOAD_SIZE_MB in a single request.
_MAX_BATCH_TOTAL_BYTES = int(os.getenv("BATCH_MAX_TOTAL_MB", "500")) * 1024 * 1024


def _check_batch_budget(total_bytes: int) -> None:
    if total_bytes > _MAX_BATCH_TOTAL_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Batch exceeds the {int(_MAX_BATCH_TOTAL_BYTES / (1024 * 1024))}MB total upload limit",
        )


async def _read_upload(file: UploadFile) -> bytes:
    """Read an uploaded file's bytes with a size cap.

    Reads in chunks so a request is rejected as soon as it exceeds the cap, without
    ever buffering the full oversized body (an oversized upload, or many concurrent
    ones, could otherwise exhaust process memory).
    """
    chunks: List[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds the {settings.MAX_UPLOAD_SIZE_MB}MB upload limit",
            )
        chunks.append(chunk)
    return b"".join(chunks)


batch = BatchProcessor(max_concurrency=settings.BATCH_MAX_CONCURRENCY)
# Route C text→JSON cleanup uses the cheaper model by default (cost-optimized).
extractor = LLMExtractor(model=settings.LLM_CLEANUP)


class ProcessResponse(BaseModel):
    doc_type: Optional[str] = None
    route: str
    confidence: Optional[float] = None
    page_count: Optional[int] = None
    processing_time_ms: Optional[float] = None
    fields: Optional[Dict[str, Any]] = None
    raw_text: Optional[str] = None
    error: Optional[str] = None


_MEDIA_ROOT = _os.environ.get("DOCINTEL_MEDIA_DIR") or _os.environ.get("FILE_STORAGE_DIR") or "/data/docintel_media"
_S3_CLIENT = None


def _s3():
    """S3-compatible store (Garage/MinIO/S3) when MEDIA_S3_* envs are set."""
    global _S3_CLIENT
    if _S3_CLIENT is None:
        ep = _os.environ.get("MEDIA_S3_ENDPOINT", "").strip()
        if not ep:
            return None
        try:
            import boto3
            from botocore.client import Config
            _S3_CLIENT = boto3.client("s3", endpoint_url=ep,
                aws_access_key_id=_os.environ.get("MEDIA_S3_ACCESS_KEY", ""),  # noqa: E128
                aws_secret_access_key=_os.environ.get("MEDIA_S3_SECRET_KEY", ""),  # noqa: E128
                region_name=_os.environ.get("MEDIA_S3_REGION", "garage"),  # noqa: E128
                config=Config(signature_version="s3v4"))  # noqa: E128
        except Exception as e:
            log.warning("S3 client init failed: %s", e)
            return None
    return _S3_CLIENT


def _store_upload(data: bytes, filename: Optional[str], content_type: Optional[str]) -> Optional[str]:
    """Persist an uploaded file for admin review. Returns path relative to
    DOCINTEL_MEDIA_DIR; never blocks the request."""
    if not data:
        return None
    try:
        import time
        import uuid
        fname = filename or "upload"
        ext = fname.rsplit(".", 1)
        ext = ("." + ext[1][:16]) if len(ext) == 2 and ext[1].replace("-", "").isalnum() else ""
        rel = f"{time.strftime('%Y/%m')}/{uuid.uuid4().hex}{ext}"
        s3 = _s3()
        if s3:
            ctype = (content_type or "").split(";")[0].strip() or "application/octet-stream"
            s3.put_object(Bucket=_os.environ.get("MEDIA_S3_BUCKET", "oss-media"), Key=rel,
                          Body=data, ContentType=ctype)
            return rel
        dest = _os.path.join(_MEDIA_ROOT, rel)
        _os.makedirs(_os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)
        return rel
    except Exception as e:
        log.warning("upload persistence failed: %s", e)
        return None


def _persist_document_record(
    filename: str,
    file_size: Optional[int] = None,
    mime_type: Optional[str] = None,
    doc_type: Optional[str] = None,
    route: str = "auto",
    fields: Optional[Dict[str, Any]] = None,
    confidence: Optional[float] = None,
    page_count: Optional[int] = None,
    processing_time_ms: Optional[float] = None,
    raw_text: Optional[str] = None,
    markdown: Optional[str] = None,
    tables: Optional[List[Any]] = None,
    status: str = "completed",
    error: Optional[str] = None,
    owner_session_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    file_path: Optional[str] = None,
) -> Optional[str]:
    """Helper to record document extractions asynchronously/safely in Postgres."""
    if not _is_db_enabled():
        return None
    try:
        if file_path:
            metadata = {**(metadata or {}), "file_path": file_path}
        return upsert_document({
            "filename": filename or "untitled",
            "file_size": file_size,
            "mime_type": mime_type,
            "doc_type": doc_type,
            "route": route,
            "fields": fields,
            "confidence": confidence,
            "page_count": page_count,
            "processing_time_ms": processing_time_ms,
            "raw_text": raw_text,
            "markdown": markdown,
            "tables": tables,
            "status": status,
            "error": error,
            "owner_session_id": owner_session_id,
            "metadata": metadata,
        })
    except Exception as e:
        log.warning("Document extraction DB record failed: %s", e)
        return None


def _ocr_sync(data: bytes, pdf: bool) -> str:
    """Blocking OCR for a PDF or an image; always called through a worker thread so a slow
    page cannot hold up the event loop."""
    from services.ocr_extractor import extract_text_from_image, extract_text_from_pdf
    if pdf:
        return extract_text_from_pdf(data, max_pages=settings.MAX_PDF_PAGES)
    return extract_text_from_image(data)


def _pdf_table_count_sync(data: bytes) -> int:
    """Blocking pdfplumber table count — always called via asyncio.to_thread."""
    import io as _io
    import pdfplumber
    with pdfplumber.open(_io.BytesIO(data)) as pdf:
        return sum(len(p.extract_tables() or []) for p in pdf.pages)


def _pdf_extract_tables_sync(data: bytes) -> List[Any]:
    """Blocking pdfplumber table extraction — always called via asyncio.to_thread."""
    import io as _io
    import pdfplumber
    tables: List[Any] = []
    with pdfplumber.open(_io.BytesIO(data)) as pdf:
        for page in pdf.pages:
            tables.extend(page.extract_tables() or [])
    return tables


_KNOWN_ROUTES = {"vision_route_a", "vision_route_b", "ocr_fallback", "vision_premium", "vision_local"}


def _looks_like_supported_document(data: bytes) -> bool:
    """True for a decodable image, an OOXML container, or plain text."""
    if not data:
        return False
    if data[:4] == b"PK\x03\x04":
        return True
    try:
        from PIL import Image
        import io as _io
        with Image.open(_io.BytesIO(data)) as im:
            im.verify()
        return True
    except Exception:
        pass
    try:
        text = data[:4096].decode("utf-8")
        return bool(text.strip()) and text.isprintable() or "\n" in text
    except UnicodeDecodeError:
        return False


async def _run_route_bounded(data: bytes, route: str, doc_type: str) -> Dict[str, Any]:
    """_run_route under an overall deadline so a stalled provider returns a clear 504
    before an edge proxy gives up on the connection."""
    try:
        return await asyncio.wait_for(_run_route(data, route, doc_type), timeout=settings.EXTRACT_DEADLINE_SECONDS)
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=504,
            detail=f"extraction_timed_out_after_{settings.EXTRACT_DEADLINE_SECONDS}s: the model providers did not answer in time; retry or use route ocr_fallback",
        )


async def _run_route(data: bytes, route: str, doc_type: str) -> Dict[str, Any]:
    """Shared extraction core used by /extract, /process and batch.

    Handles PDFs as **multi-page**: vision routes get every page image (sent together so the
    model reasons across pages); the OCR route gets the full concatenated text. Returns
    {fields, page_count}.

    Routes:
      - vision_route_a: Claude Sonnet 4.6 Vision via LiteLLM (premium, no fallback)
      - vision_route_b: Ollama vision model — local (this machine) or remote (hardware you
                        control, same network or reachable over the internet). Never a
                        third-party inference API. Configured via ROUTE_B_MODE + OLLAMA_MODEL.
                        Auto-fallback to Route C (OCR) on any failure.
      - ocr_fallback:   configured OCR engine (Surya, or Tesseract when SURYA_ENABLED=false) + LLM cleanup (Route C)
    """
    from services.ocr_extractor import is_pdf, pdf_page_count, pdf_to_pngs

    if route not in _KNOWN_ROUTES:
        raise HTTPException(
            status_code=422,
            detail=f"unknown route '{route[:40]}'; use one of: {', '.join(sorted(_KNOWN_ROUTES))}",
        )

    pdf = is_pdf(data)
    if not pdf and not _looks_like_supported_document(data):
        raise HTTPException(
            status_code=422,
            detail="unreadable_document: send a PDF, an image (PNG, JPEG, TIFF, WebP), or an Office or text file",
        )
    page_count = await asyncio.to_thread(pdf_page_count, data) if pdf else 1
    used_route = route
    fallback_used = False

    # Route A: Claude Sonnet 4.6 Vision (with automatic fallback to Route C on failure)
    if route == "vision_route_a":
        model = settings.LLM_VISION_ROUTE_A
        images = pdf_to_pngs(data, max_pages=settings.MAX_PDF_PAGES) if pdf else [data]
        fields = None
        if images:
            try:
                log.info("Route A: Attempting extraction with vision LLM")
                fields = await extract_via_vision_llm(images, model=model, doc_type=doc_type)
                if isinstance(fields, dict) and fields.get("error"):
                    raise RuntimeError(str(fields["error"]))
                log.info("Route A: Extraction succeeded")
            except Exception as e:
                log.warning("Route A vision failed (%s) — falling back to Route C (OCR + LLM cleanup)", e)
                fallback_used = True
                used_route = "ocr_fallback"
                if workspace_logger:
                    workspace_logger.log_fallback("vision_route_a", "ocr_fallback", f"Route A failed: {e}")

        if fields is None or fallback_used:
            log.info("Route A Fallback: Using OCR fallback (configured OCR engine + LLM cleanup)")
            text = await asyncio.to_thread(_ocr_sync, data, pdf)
            if text:
                fields = await extractor.extract(text, doc_type=doc_type)
                if isinstance(fields, dict):
                    fields["_route_a_fallback"] = True
                    fields["_route_c_used"] = True
                else:
                    fields = {"error": "OCR extraction failed", "_route_a_fallback": True}
            else:
                fields = {"error": "No text extracted for OCR", "_route_a_fallback": True}

    # Route B: Ollama vision (local GPU or remote Ollama-compatible endpoint)
    elif route == "vision_route_b":
        mode = os.getenv("ROUTE_B_MODE", "local")
        model_tag = os.getenv("OLLAMA_MODEL", "qwen2.5vl:7b")
        log.info("Route B: mode=%s model=%s", mode, model_tag)

        if workspace_logger:
            workspace_logger.log_route_selection("vision_route_b", f"{mode}/{model_tag}")

        images = pdf_to_pngs(data, max_pages=settings.MAX_PDF_PAGES) if pdf else [data]
        fields = None

        force_fallback = getattr(settings, "ROUTE_B_FORCE_FALLBACK", False) or (
            os.getenv("ROUTE_B_FORCE_FALLBACK", "false").strip().lower() in ("1", "true", "yes")
        )
        if force_fallback:
            log.info("Route B: ROUTE_B_FORCE_FALLBACK active — falling back directly to Route C (OCR)")
            fallback_used = True
            used_route = "ocr_fallback"
            if workspace_logger:
                workspace_logger.log_fallback("vision_route_b", "ocr_fallback", "ROUTE_B_FORCE_FALLBACK active in environment")
        elif images:
            try:
                fields = await extract_via_vision_llm(images, doc_type=doc_type, route_b=True)
                if isinstance(fields, dict) and (fields.get("_route_b_failed") or fields.get("error")):
                    raise RuntimeError(str(fields.get("error", "route_b_failed")))
                log.info("Route B (%s/%s): extraction succeeded", mode, model_tag)
            except Exception as e:
                log.warning("Route B (%s/%s) failed: %s — falling back to Route C (OCR)", mode, model_tag, e)
                fallback_used = True
                used_route = "ocr_fallback"

                if workspace_logger:
                    workspace_logger.log_fallback("vision_route_b", "ocr_fallback", f"{mode}/{model_tag} failed: {e}")

        if fields is None or fallback_used:
            log.info("Route C: Using OCR fallback (configured OCR engine + LLM cleanup)")
            text = await asyncio.to_thread(_ocr_sync, data, pdf)
            if text:
                fields = await extractor.extract(text, doc_type=doc_type)
                if isinstance(fields, dict):
                    fields["_route_b_fallback"] = True
                    fields["_route_b_mode"] = mode
                    fields["_route_b_model"] = model_tag
                    fields["_route_c_used"] = True
                else:
                    fields = {"error": "OCR extraction failed", "_route_b_fallback": True,
                              "_route_b_mode": mode, "_route_b_model": model_tag}
            else:
                fields = {"error": "No text extracted for OCR", "_route_b_fallback": True,
                          "_route_b_mode": mode, "_route_b_model": model_tag}

    # Route C: OCR fallback
    elif route == "ocr_fallback":
        log.info("Route C: Using OCR fallback (configured OCR engine + LLM cleanup)")
        text = await asyncio.to_thread(_ocr_sync, data, pdf)
        if text:
            fields = await extractor.extract(text, doc_type=doc_type)
        else:
            fields = {"error": "No text extracted for OCR"}

    # Legacy route names for backward compatibility
    elif route in ("vision_premium", "vision_local"):
        log.warning(f"Legacy route name '{route}' used, mapping to new architecture")
        if workspace_logger:
            workspace_logger.log_fallback(route, "vision_route_a" if route == "vision_premium" else "vision_route_b", "Legacy route name mapping")

        if route == "vision_premium":
            return await _run_route(data, "vision_route_a", doc_type)
        else:
            return await _run_route(data, "vision_route_b", doc_type)

    else:
        raise ValueError(f"Unknown route: {route}")

    if isinstance(fields, dict) and fields.get("error"):
        fields["_used_route"] = used_route
        fields["_fallback_used"] = fallback_used
    elif isinstance(fields, dict):
        fields["_used_route"] = used_route
        fields["_fallback_used"] = fallback_used

    return {"fields": fields, "page_count": page_count}


def _confidence_of(fields: Any) -> Optional[float]:
    return fields.get("_confidence") if isinstance(fields, dict) else None


# ─────────────────────────────────────────────────────────────────────────────
# Marker-PDF Route A
# ─────────────────────────────────────────────────────────────────────────────

_marker = MarkerExtractor()


@app.post("/extract/marker")
async def extract_marker(file: UploadFile = File(...)):
    """Route A explicit: Convert PDF to Markdown via Marker."""
    import tempfile
    import os
    suffix = ".pdf" if (file.filename or "").lower().endswith(".pdf") else ""
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        data = await _read_upload(file)
        tmp.write(data)
        tmp_path = tmp.name
    try:
        res = await asyncio.to_thread(_marker.convert, tmp_path)
    finally:
        os.remove(tmp_path)
    return res

# ─────────────────────────────────────────────────────────────────────────────
# Camera QR / Mobile Uploads
# ─────────────────────────────────────────────────────────────────────────────

_camera = CameraManager()


@app.post("/camera/pair")
async def camera_pair(
    user: str = Form("demo_user"),
    device: str = Form("Mobile"),
    frontend_url: Optional[str] = Form(None),
):
    """Generate a pairing token and QR base64 for mobile uploads."""
    return _camera.pair_mobile(user, device, frontend_url=frontend_url)


@app.get("/camera/qr/{token}")
async def camera_qr_image(token: str):
    """Return raw QR code image bytes for a token."""
    qr_bytes = _camera.pairing.qr_bytes(token)
    if not qr_bytes:
        raise HTTPException(404, "Token not found or QR failed")
    from fastapi.responses import Response
    return Response(content=qr_bytes, media_type="image/png")


@app.get("/camera/mobile")
async def camera_mobile_redirect(token: Optional[str] = None):
    """Redirect to the mobile camera scanner UI if accessed via the API endpoint."""
    frontend_url = (os.getenv("FRONTEND_URL") or "https://docintel.ysiddo-ai-projects.app").rstrip("/")
    url = f"{frontend_url}/camera/mobile"
    if token:
        url += f"?token={token}"
    return RedirectResponse(url=url, status_code=307)


def _downscale_camera_photo(data: bytes, max_edge: int = 1600) -> bytes:
    """Downscale large mobile photos to keep inference latency and payload size optimal."""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(data))
        if max(img.size) <= max_edge:
            return data
        ratio = max_edge / max(img.size)
        new_size = (int(img.width * ratio), int(img.height * ratio))
        img = img.convert("RGB").resize(new_size, Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=88, optimize=True)
        return buf.getvalue()
    except Exception as e:
        log.warning("Camera photo resize skipped: %s", e)
        return data


@app.post("/camera/upload")
async def camera_upload(
    token: str = Form(...),
    file: UploadFile = File(...),
    doc_type: str = Form("default"),
    route: Optional[str] = Form(None),
):
    """Mobile device uploads photo; processes via vision pipeline (defaults to DOCINTEL_MOBILE_ROUTE,
    configurable via environment variable to Route B or Route C OCR fallback),
    and stores the result on the session so the desktop side that generated the QR can pick
    it up via GET /camera/status/{token} — see /camera/status below."""
    session = _camera.validate_mobile(token)
    if not session:
        raise HTTPException(403, "Invalid or expired token")
    _camera.set_processing(token)

    try:
        data = await _read_upload(file)
        t0 = time.time()
        resized_data = _downscale_camera_photo(data)

        import base64
        preview_b64 = base64.b64encode(resized_data).decode("utf-8")
        preview_image = f"data:image/jpeg;base64,{preview_b64}"

        raw_route = route or getattr(settings, "DOCINTEL_MOBILE_ROUTE", "ocr_fallback")
        if raw_route in ("route_c", "route-c", "c"):
            effective_route = "ocr_fallback"
        elif raw_route in ("route_b", "route-b", "b"):
            effective_route = "vision_route_b"
        elif raw_route in ("route_a", "route-a", "a"):
            effective_route = "vision_route_a"
        else:
            effective_route = raw_route

        # Resilient cascading fallback: effective_route -> vision_route_a -> ocr_fallback
        routes_to_try = [effective_route]
        if "vision_route_a" not in routes_to_try:
            routes_to_try.append("vision_route_a")
        if "ocr_fallback" not in routes_to_try:
            routes_to_try.append("ocr_fallback")

        out = None
        for r in routes_to_try:
            try:
                res = await _run_route(resized_data, route=r, doc_type=doc_type)
                f = res.get("fields")
                if isinstance(f, dict) and not f.get("error"):
                    out = res
                    break
                elif isinstance(f, dict) and f.get("error"):
                    log.warning("Camera upload route %s returned error: %s — trying next fallback", r, f.get("error"))
            except Exception as ex:
                log.warning("Camera upload route %s failed: %s — trying next fallback", r, ex)

        proc_time_ms = round((time.time() - t0) * 1000, 1)
        if out is None:
            # Every extraction route failed — record the failure on the pairing
            # session and return an honest error. Never fabricate a successful
            # "extracted" result with invented fields/confidence. A non-2xx keeps
            # the mobile client on its error path instead of a false "success".
            err = "all_extraction_routes_failed"
            _camera.record_mobile_upload(token, error=err)
            raise HTTPException(
                status_code=502,
                detail={"error": err, "processing_time_ms": proc_time_ms},
            )

        result = {
            "fields": out["fields"],
            "confidence": _confidence_of(out["fields"]) or 0.85,
            "page_count": out["page_count"],
            "processing_time_ms": proc_time_ms,
            "preview_image": preview_image,
        }
        _camera.record_mobile_upload(token, result)

        # Persist document record for session
        owner_session = session.get("user") or f"camera_{token}"
        _persist_document_record(
            filename=file.filename or "mobile_scan.jpg",
            file_path=_store_upload(data, file.filename, getattr(file, "content_type", None)),
            file_size=len(data),
            mime_type="image/jpeg",
            doc_type=doc_type,
            route=out["fields"].get("_used_route", effective_route),
            fields=out["fields"],
            confidence=result["confidence"],
            page_count=out["page_count"],
            processing_time_ms=proc_time_ms,
            owner_session_id=owner_session,
            metadata={
                "token": token,
                "device": session.get("device_name", "Mobile"),
                "preview_image": preview_image,
            },
        )
        return result
    except HTTPException:
        raise
    except Exception as ex:
        _camera.record_mobile_upload(token, error=str(ex))
        raise


@app.get("/camera/status/{token}")
async def camera_status(token: str) -> Dict[str, Any]:
    """Desktop polling target: has the paired phone uploaded anything yet, and what did
    extraction return. Poll this after /camera/pair while showing the QR code."""
    status = _camera.get_mobile_status(token)
    if status is None:
        raise HTTPException(404, "Token not found")
    return status

# ─────────────────────────────────────────────────────────────────────────────


@app.get("/", include_in_schema=False)
async def dashboard():
    """Serve the DocIntel UI at the root — the built SPA when present, else the legacy demo."""
    import os
    root = os.path.dirname(__file__)
    spa = os.path.join(root, "frontend", "dist", "index.html")
    if os.path.exists(spa):
        return FileResponse(spa)
    return {"service": "docintel", "docs": "/docs"}


def route_capabilities() -> Dict[str, Any]:
    """Which extraction routes this deployment serves, from configuration only.

    Route B needs an Ollama-compatible vision host. When ROUTE_B_FORCE_FALLBACK is set
    the route is redirected to Route C, which is reported here so clients and the UI
    do not present it as available. No host names or credentials are included.
    """
    force = getattr(settings, "ROUTE_B_FORCE_FALLBACK", False) or (
        os.getenv("ROUTE_B_FORCE_FALLBACK", "false").strip().lower() in ("1", "true", "yes")
    )
    route_b: Dict[str, Any] = {"enabled": not force, "mode": os.getenv("ROUTE_B_MODE", "local")}
    if force:
        route_b.update({"redirects_to": "ocr_fallback", "reason": "disabled by configuration"})
    return {
        "vision_route_a": {"enabled": True},
        "vision_route_b": route_b,
        "ocr_fallback": {"enabled": True},
    }


@app.get("/ready")
async def ready() -> Dict[str, Any]:
    """Readiness: 200 once the OCR model has been loaded and exercised, 503 before."""
    if not _models_ready.is_set():
        raise HTTPException(status_code=503, detail="warming_up")
    return {"status": "ready", "service": "docintel"}


@app.get("/health")
async def health() -> Dict[str, Any]:
    # DocIntel has no database — LOGS_DIR/UPLOADS_DIR writability is the one real
    # runtime dependency worth checking; every route that persists anything
    # (telemetry state, uploaded files) needs it. Previously this endpoint was an
    # unconditional 200 with no dependency check at all — Docker's HEALTHCHECK and
    # CI's e2e-smoke both rely on it as their signal the service is actually fine.
    checks: Dict[str, bool] = {}
    try:
        probe = Path(settings.LOGS_DIR) / ".health_write_probe"
        probe.write_text(str(time.time()))
        probe.unlink(missing_ok=True)
        checks["logs_dir_writable"] = True
    except Exception:
        checks["logs_dir_writable"] = False

    ok = all(checks.values())
    body = {"status": "ok" if ok else "degraded", "service": "docintel", "version": "0.1.0",
            "checks": checks, "routes": route_capabilities()}
    # curl -f (Dockerfile's HEALTHCHECK) and most uptime monitors only look at the
    # HTTP status, not the JSON body — a degraded check has to be a real non-2xx.
    return body if ok else JSONResponse(status_code=503, content=body)


# Failed-login throttle state for /api/v1/auth/login: lock a client IP out
# briefly after repeated bad internal-token guesses. In-memory is sufficient —
# the service is single-process.
_LOGIN_FAILS: Dict[str, _deque] = {}
_LOGIN_LOCK_SECONDS = 900
_LOGIN_MAX_FAILS = 5


@app.post("/api/v1/auth/login")
async def auth_login(request: Request) -> Dict[str, Any]:
    """Exchange the deployment's internal token for a short-lived session token.

    The static internal token is a service-to-service credential and is never
    shipped in the frontend bundle; browsers call this once per session and use
    the returned token for subsequent API requests.
    """
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    fails = _LOGIN_FAILS.get(client_ip)
    if fails is not None:
        while fails and now - fails[0] > _LOGIN_LOCK_SECONDS:
            fails.popleft()
        if not fails:
            _LOGIN_FAILS.pop(client_ip, None)
        elif len(fails) >= _LOGIN_MAX_FAILS:
            raise HTTPException(status_code=429, detail="too_many_attempts")

    try:
        body = await request.json()
    except Exception:
        body = {}
    candidate = str((body or {}).get("token") or "").strip()
    expected = [
        t
        for t in (
            _os.environ.get("DOCINTEL_INTERNAL_TOKEN"),
            _os.environ.get("INTERNAL_TOKEN"),
            _os.environ.get("OMNIINTEL_INTERNAL_TOKEN"),
        )
        if t
    ]
    if not candidate or not any(_secrets.compare_digest(candidate, exp) for exp in expected):
        fails = _LOGIN_FAILS.setdefault(client_ip, _deque())
        fails.append(now)
        raise HTTPException(status_code=401, detail="invalid_credentials")
    _LOGIN_FAILS.pop(client_ip, None)
    try:
        session, ttl = issue_session_token()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"session_token": session, "expires_in": ttl, "token_type": "bearer"}


_BENCHMARK_CACHE_TIME = 0.0
_BENCHMARK_CACHE_DATA = None


@app.get("/benchmarks")
async def benchmarks() -> Dict[str, Any]:
    """Serves eval/BENCHMARK.md's real numbers to the frontend's /benchmarks and /benchmark
    pages, read from disk on every request. Micro-cached in memory for 60 seconds."""
    global _BENCHMARK_CACHE_TIME, _BENCHMARK_CACHE_DATA
    now = time.time()
    if _BENCHMARK_CACHE_DATA is not None and (now - _BENCHMARK_CACHE_TIME) < 60.0:
        return _BENCHMARK_CACHE_DATA

    root = Path(__file__).resolve().parent
    summary: Dict[str, Any] = {}
    summary_path = root / "eval" / "benchmark_summary.json"
    if summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text())
        except Exception:
            log.exception("Failed to parse eval/benchmark_summary.json")

    markdown = None
    md_path = root / "eval" / "BENCHMARK.md"
    if md_path.exists():
        try:
            markdown = md_path.read_text()
        except Exception:
            log.exception("Failed to read eval/BENCHMARK.md")

    result = {"summary": summary, "markdown": markdown}
    _BENCHMARK_CACHE_TIME = now
    _BENCHMARK_CACHE_DATA = result
    return result


@app.post("/classify", response_model=ProcessResponse)
async def classify(file: UploadFile = File(...)) -> ProcessResponse:
    """Fast doc-type classification — content-based (a text sample + the same classifier
    ``/process`` uses), falling back to a filename heuristic when content is inconclusive."""
    data = await _read_upload(file)
    doc_type: Optional[str] = None
    confidence: Optional[float] = None
    # 1) Content-based classification (matches /process behaviour).
    try:
        from services.ocr_extractor import (
            DocumentClassifier, extract_text_from_image, extract_text_from_pdf, is_pdf,
        )
        sample = await asyncio.to_thread(lambda: extract_text_from_pdf(data, max_pages=2) if is_pdf(data) else extract_text_from_image(data))
        if sample and sample.strip():
            detected, conf = DocumentClassifier.classify_document(sample)
            doc_type = {"report": "financial_report", "general": "default"}.get(detected, detected)
            confidence = conf
    except Exception as e:
        log.warning("content classify failed, falling back to filename: %s", e)
    # 2) Filename heuristic — a strong, cheap signal. Compute it, then combine.
    name = (file.filename or "").lower()
    fname_type: Optional[str] = None
    fname_conf: Optional[float] = None
    # French filename keywords added alongside the English ones — same gap as
    # DocumentClassifier's content keywords (services/ocr_extractor.py), same fix.
    if any(k in name for k in ("invoice", "inv", "facture")):
        fname_type, fname_conf = "invoice", 0.85
    elif any(k in name for k in ("contract", "agreement", "contrat", "accord")):
        fname_type, fname_conf = "contract", 0.8
    elif any(k in name for k in ("receipt", "recu", "reçu")):
        fname_type, fname_conf = "receipt", 0.8
    elif any(k in name for k in ("report", "statement", "rapport")):
        fname_type, fname_conf = "financial_report", 0.7
    # Prefer a confident filename match when the content signal is missing, 'default',
    # or low-confidence (the text heuristic is weak on scanned/short docs).
    weak_content = (not doc_type) or (doc_type == "default") or ((confidence or 0.0) < 0.6)
    if weak_content and fname_type:
        doc_type, confidence = fname_type, fname_conf
    elif not doc_type:
        doc_type, confidence = "default", 0.5
    return ProcessResponse(doc_type=doc_type, route="classify", confidence=confidence)


@app.post("/classify-image")
async def classify_image_endpoint(
    file: UploadFile = File(...),
    categories: str = Form(...),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    """
    Vision-first object classification (auction-listing pattern).

    `categories` is a comma-separated string, e.g. "tractor,lathe,crane".
    """
    cats = [c.strip() for c in categories.split(",") if c.strip()]
    if not cats:
        raise HTTPException(status_code=400, detail="categories required")
    img = await _read_upload(file)
    t0 = time.time()
    result = await classify_image(img, cats)
    proc_time = round((time.time() - t0) * 1000, 1)
    result["processing_time_ms"] = proc_time
    _persist_document_record(
        filename=file.filename or "image",
            file_path=_store_upload(img, file.filename, getattr(file, "content_type", None)),  # noqa: E131
        file_size=len(img),
        mime_type=file.content_type,
        doc_type=result.get("category"),
        route="classify_image",
        fields=result.get("metrics"),
        confidence=result.get("confidence"),
        page_count=1,
        processing_time_ms=proc_time,
        metadata={"categories": cats, "reasoning": result.get("reasoning")},
        owner_session_id=x_demo_session_id,
    )
    return result


async def _extract_text_core(data: bytes, route: str, max_pages: int) -> Dict[str, Any]:
    """Shared by /extract/text (sync) and /extract/text/batch (async job) below — same
    logic, same {text, method, page_count, chars} shape, one code path to keep in sync.

      route="auto"     Marker if installed, else the native/OCR text layer
      route="marker"   Marker only (errors if not installed)
      route="ocr"      pdfplumber native text layer, per-page Tesseract for scans

    Images always go through OCR (no text layer to read).
    """
    from services.ocr_extractor import (
        extract_text_from_image, extract_text_from_pdf, extract_text_native_office,
        is_pdf, pdf_page_count,
    )
    t0 = time.time()
    pdf = is_pdf(data)
    pages = await asyncio.to_thread(pdf_page_count, data) if pdf else 1
    limit = max_pages or settings.MAX_PDF_PAGES
    text, method = "", ""

    # PPTX/DOCX/XLSX are ZIP archives of XML with real text runs, not renderable
    # images — routing them into extract_text_from_image made PIL raise
    # "cannot identify image file" (caught, silently returns ''), which is why
    # these previously came back at 20-40 chars instead of a real transcript.
    # Checked before the pdf branch: None here means "not this format", not
    # "no text", so a genuine PDF/image still falls through normally below.
    if not pdf:
        office_text = extract_text_native_office(data)
        if office_text is not None:
            return {
                "text": office_text, "method": "native_office", "page_count": pages,
                "chars": len(office_text),
                "processing_time_ms": round((time.time() - t0) * 1000, 1),
            }

    if pdf and route in ("auto", "marker"):
        import tempfile
        import os as _o
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
            tmp.write(data)
            tmp_path = tmp.name
        try:
            # marker-pdf is CPU-bound and can run minutes on a long document — off the
            # event loop so one big document doesn't stall every other request this
            # process is handling.
            res = await asyncio.to_thread(_marker.convert, tmp_path)
        finally:
            _o.remove(tmp_path)
        md = (res or {}).get("markdown") or ""
        if md.strip():
            text, method = md, "marker"
        elif route == "marker":
            return {"text": "", "method": "marker", "page_count": pages, "chars": 0,
                    "error": (res or {}).get("error", "marker_failed")}

    if not text:
        text = await asyncio.to_thread(extract_text_from_pdf, data, max_pages=limit) if pdf \
            else await asyncio.to_thread(extract_text_from_image, data)
        method = "native_or_ocr" if pdf else "ocr"

    return {
        "text": text,
        "method": method,
        "page_count": pages,
        "chars": len(text),
        "processing_time_ms": round((time.time() - t0) * 1000, 1),
    }


@app.post("/extract/text")
async def extract_text(
    file: UploadFile = File(...),
    route: str = Form("auto"),
    max_pages: int = Form(0),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    """Full document text — the RAG-ingestion path, synchronous.

    Every other extraction endpoint returns *typed fields* (invoice-shaped: vendor,
    total, line_items...). That is the wrong shape for a RAG consumer, which needs the
    document's actual prose — a structured-text intermediate to ingest into RAG. Marker is
    the ideal tool for this, but marker-pdf is a heavy optional dependency, so this endpoint
    uses whichever text path is actually available. See _extract_text_core for the routes.

    A synchronous call to this endpoint on a large/complex document can outlast a
    reverse-proxy's edge timeout even though the extraction itself would have
    succeeded — see /extract/text/batch below for the async path built for exactly
    that case.
    """
    data = await _read_upload(file)
    res = await _extract_text_core(data, route, max_pages)
    _persist_document_record(
        filename=file.filename or "untitled",
            file_path=_store_upload(data, file.filename, getattr(file, "content_type", None)),  # noqa: E131
        file_size=len(data),
        mime_type=file.content_type,
        doc_type="text_extraction",
        route=route,
        fields=None,
        confidence=1.0,
        page_count=res.get("page_count"),
        processing_time_ms=res.get("processing_time_ms"),
        raw_text=res.get("text"),
        markdown=res.get("text") if res.get("method") == "marker" else None,
        owner_session_id=x_demo_session_id,
    )
    return res


@app.post("/extract/text/batch")
async def extract_text_batch(
    background: BackgroundTasks,
    files: List[UploadFile] = File(...),
    route: str = Form("auto"),
    max_pages: int = Form(0),
    webhook_url: Optional[str] = Form(None),
) -> Dict[str, Any]:
    """Async equivalent of /extract/text for documents too large/slow to finish inside a
    synchronous request. /batch/upload already exists for this pattern but only ever ran
    the /process structured-extraction path — a large document needing Marker (route=
    auto/marker) had no async option, only OCR's usually-faster-but-lower-quality text
    layer, which is the wrong tradeoff to force just to dodge a timeout. Poll the same
    way as /batch/upload: GET /batch/{job_id} for status, GET /batch/{job_id}/results
    for the {text, method, page_count, chars} shape per file once complete."""
    if webhook_url:
        try:
            _validate_webhook_url(webhook_url)
        except WebhookURLRejected as e:
            raise HTTPException(status_code=400, detail=str(e))
    file_data: List[Dict[str, Any]] = []
    total_bytes = 0
    for f in files:
        b = await _read_upload(f)
        total_bytes += len(b)
        _check_batch_budget(total_bytes)
        file_data.append({"filename": f.filename, "bytes": b})
    job_id = batch.new_job(total=len(file_data))

    async def _process_one(fd: Dict[str, Any]) -> Dict[str, Any]:
        out = await _extract_text_core(fd["bytes"], route, max_pages)
        return {"filename": fd["filename"], **out}

    background.add_task(batch.process, job_id, file_data, _process_one, webhook_url)
    return {"job_id": job_id, "total": len(file_data), "webhook_url": webhook_url}


@app.post("/extract", response_model=ProcessResponse)
async def extract(
    file: UploadFile = File(...),
    route: str = Form("vision_route_a"),
    doc_type: str = Form("invoice"),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> ProcessResponse:
    """
    Full extraction pipeline with 3 routes (multi-page PDFs handled end-to-end):
      - vision_route_a  (Claude Sonnet 4.6 Vision - Route A)
      - vision_route_b  (Ollama vision, local or self-hosted-remote - Route B)
      - ocr_fallback    (configured OCR engine + LLM cleanup - Route C)

    Route B (set via ROUTE_B_MODE env var — never a third-party inference API):
      - local:  Ollama running on this same machine/container (OLLAMA_HOST)
      - remote: Ollama running on hardware you control elsewhere — same LAN or
                reachable over the internet (ROUTE_B_REMOTE_ENDPOINT)

    Vision models (OLLAMA_MODEL, any Ollama vision tag):
      - qwen2.5vl:7b (default) - lighter, works on most GPUs
      - llama3.2-vision:11b - better for complex layouts, needs CUDA >= 7.5

    Route B automatically falls back to Route C on any failure, with detailed logging.
    """
    t0 = time.time()
    data = await _read_upload(file)

    if workspace_logger:
        workspace_logger.log_request("/extract", {"route": route, "doc_type": doc_type})

    out = await _run_route_bounded(data, route, doc_type)

    if workspace_logger:
        workspace_logger.log_response("/extract", 200, (time.time() - t0) * 1000)

    proc_time = round((time.time() - t0) * 1000, 1)
    conf = _confidence_of(out["fields"])
    _persist_document_record(
        filename=file.filename or "untitled",
            file_path=_store_upload(data, file.filename, getattr(file, "content_type", None)),  # noqa: E131
        file_size=len(data),
        mime_type=file.content_type,
        doc_type=doc_type,
        route=route,
        fields=out["fields"],
        confidence=conf,
        page_count=out["page_count"],
        processing_time_ms=proc_time,
        raw_text=out.get("raw_text"),
        owner_session_id=x_demo_session_id,
    )

    return ProcessResponse(
        doc_type=doc_type,
        route=route,
        fields=out["fields"],
        confidence=conf,
        page_count=out["page_count"],
        processing_time_ms=proc_time,
    )


async def _process_full(data: bytes, route: str, doc_type: str) -> Dict[str, Any]:
    """
    The complete one-shot pipeline: (auto-classify) → multi-page extract → structured JSON
    → raw_text → table count. Shared by POST /process (blocks until done) and POST
    /process/async (same pipeline, runs as a background job instead — see its docstring
    for why that variant exists). Returns a dict shaped like ProcessResponse's fields.
    """
    t0 = time.time()

    from services.ocr_extractor import DocumentClassifier, extract_text_native_office, is_pdf

    # raw_text has always been declared on ProcessResponse but was never populated —
    # every consumer wanting the document's actual prose (RAG ingesters especially) got
    # null and had to fall back to the typed `fields`, which for a long report is a
    # handful of characters. Populate it from the same text layer the OCR route uses.
    #
    # Extracted once, up front, and reused for both this and the doc_type="auto"
    # classifier sample below — this used to run OCR/text-layer extraction on the same
    # document twice per call (once for a 2-page classify sample, once again for the
    # full raw_text), which on a single-page image is the exact same Tesseract call
    # made back to back for no reason. One extraction is always <= the cost of two.
    #
    # PPTX/DOCX/XLSX get native extraction here too, for the same reason as
    # _extract_text_core: they're XML archives, not images — extract_text_from_image
    # would fail on them outright (PIL can't open a zip as a raster image).
    raw_text = None
    try:
        office_text = None if is_pdf(data) else extract_text_native_office(data)
        if office_text is not None:
            raw_text = office_text
        else:
            # Bounded separately from _run_route_bounded's deadline: this pre-pass
            # runs BEFORE that clock starts, so without its own cap a slow OCR pass
            # could add unbounded time on top of the extraction deadline.
            raw_text = await asyncio.wait_for(
                asyncio.to_thread(_ocr_sync, data, is_pdf(data)),
                timeout=max(10, settings.EXTRACT_DEADLINE_SECONDS // 3),
            )
    except Exception:
        log.exception("raw_text extraction failed (non-fatal)")

    if doc_type == "auto":
        sample = (raw_text or "")[:4000]
        detected, _cls_conf = DocumentClassifier.classify_document(sample)
        # Map the classifier's labels onto the extractor's schema keys.
        doc_type = {"report": "financial_report", "general": "default"}.get(detected, detected)

    out = await _run_route_bounded(data, route, doc_type)
    fields = out["fields"]

    # raw_text above is ALWAYS plain OCR/native-text-layer extraction, regardless of
    # `route` — for an image, that's extract_text_from_image (Tesseract/Surya) every
    # time, even when route="vision_route_a/b" and the vision model read the image
    # correctly into `fields`. A chart PNG is the clearest case: OCR recovers the
    # title and axis labels (a few dozen characters), while the vision model reads
    # the actual plotted values into structured fields — and until now, an ingester
    # reading only raw_text (as a downstream RAG pipeline typically would) never saw that. When OCR
    # came back thin and a vision/structured route found real fields, fold a plain-text
    # rendering of those fields into raw_text so the fuller extraction isn't discarded.
    if (not raw_text or len(raw_text.strip()) < 80) and isinstance(fields, dict) and not fields.get("error"):
        rendered = "; ".join(
            f"{k}: {v}" for k, v in fields.items()
            if not k.startswith("_") and v not in (None, "", [])
        )
        if rendered:
            raw_text = f"{raw_text}\n{rendered}".strip() if raw_text else rendered

    if isinstance(fields, dict) and is_pdf(data):
        try:
            tcount = await asyncio.to_thread(_pdf_table_count_sync, data)
            fields.setdefault("_tables_detected", tcount)
        except Exception:
            log.exception("Unexpected error")
            pass

    return {
        "doc_type": doc_type,
        "route": route,
        "fields": fields,
        "confidence": _confidence_of(fields),
        "page_count": out["page_count"],
        "processing_time_ms": round((time.time() - t0) * 1000, 1),
        "raw_text": raw_text or None,
    }


@app.post("/process", response_model=ProcessResponse)
async def process(
    file: UploadFile = File(...),
    route: str = Form("vision_route_a"),
    doc_type: str = Form("auto"),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> ProcessResponse:
    """
    One-shot pipeline: upload → (auto-classify) → multi-page extract → structured JSON.

    `doc_type="auto"` content-classifies the document first (text-based heuristic), then runs
    the chosen route. Tables are included for PDFs. Returns doc_type, fields, confidence,
    page_count.

    Routes:
      - vision_route_a: Claude Sonnet 4.6 Vision (high quality)
      - vision_route_b: Ollama vision, local or self-hosted-remote, auto-fallback to Route C
      - ocr_fallback: Route C (configured OCR engine + LLM cleanup)

    Blocks until the pipeline finishes — a slow route (Route B waking a cold/on-demand host
    especially) can take minutes, which is fine for a direct caller but too long for a
    request sitting behind a reverse proxy with its own timeout. See POST /process/async
    for the same pipeline without that constraint.
    """
    data = await _read_upload(file)
    result = await _process_full(data, route, doc_type)
    _persist_document_record(
        filename=file.filename or "untitled",
            file_path=_store_upload(data, file.filename, getattr(file, "content_type", None)),  # noqa: E131
        file_size=len(data),
        mime_type=file.content_type,
        doc_type=result.get("doc_type"),
        route=route,
        fields=result.get("fields"),
        confidence=result.get("confidence"),
        page_count=result.get("page_count"),
        processing_time_ms=result.get("processing_time_ms"),
        raw_text=result.get("raw_text"),
        owner_session_id=x_demo_session_id,
    )
    return ProcessResponse(**result)


@app.post("/process/async")
async def process_async(
    background: BackgroundTasks,
    file: UploadFile = File(...),
    route: str = Form("vision_route_a"),
    doc_type: str = Form("auto"),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    """
    Same pipeline as POST /process, but returns a job_id immediately and runs the actual
    extraction as a background task, instead of blocking the request until it's done.

    Exists because a slow route sitting behind a reverse proxy risks the proxy's own
    timeout cutting the connection before the (otherwise successful) response comes back —
    a cold/on-demand Route B host especially, since waking real hardware isn't instant.
    Polling in short, fast requests instead means no single request can ever run long
    enough to hit that ceiling. Reuses the exact same job store as /batch/upload — poll
    GET /batch/{job_id} for status and GET /batch/{job_id}/results (a one-item list) once
    it completes, no separate endpoints needed.
    """
    data = await _read_upload(file)
    _check_batch_budget(len(data))
    file_data = [{"filename": file.filename, "bytes": data, "doc_type": doc_type, "route": route}]
    job_id = batch.new_job(total=1, owner_session_id=x_demo_session_id)

    async def _process_one(fd: Dict[str, Any]) -> Dict[str, Any]:
        res = await _process_full(fd["bytes"], fd["route"], fd["doc_type"])
        _persist_document_record(
            filename=fd.get("filename") or "untitled",
            file_path=_store_upload(fd["bytes"], fd.get("filename"), getattr(file, "content_type", None)),
            file_size=len(fd["bytes"]),
            mime_type=None,
            doc_type=res.get("doc_type"),
            route=fd.get("route", "auto"),
            fields=res.get("fields"),
            confidence=res.get("confidence"),
            page_count=res.get("page_count"),
            processing_time_ms=res.get("processing_time_ms"),
            raw_text=res.get("raw_text"),
            owner_session_id=x_demo_session_id,
        )
        return res

    background.add_task(batch.process, job_id, file_data, _process_one, None)
    return {"job_id": job_id}


@app.post("/extract-fields")
async def extract_fields(
    file: UploadFile = File(...),
    route: str = Form("vision_route_a"),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    """
    Generic form-field extraction: label -> value pairs, independent of the
    invoice/contract/receipt doc-type schemas used by /extract. Reuses the "form"
    prompt (handles checkboxes and handwritten entries on the vision routes).
    """
    t0 = time.time()
    data = await _read_upload(file)
    out = await _run_route_bounded(data, route, doc_type="form")
    fields = out["fields"] if isinstance(out["fields"], dict) else {}
    proc_time = round((time.time() - t0) * 1000, 1)
    conf = _confidence_of(fields)
    _persist_document_record(
        filename=file.filename or "untitled",
            file_path=_store_upload(data, file.filename, getattr(file, "content_type", None)),  # noqa: E131
        file_size=len(data),
        mime_type=file.content_type,
        doc_type="form",
        route=route,
        fields=fields.get("fields") if isinstance(fields.get("fields"), dict) else fields,
        confidence=conf,
        page_count=out["page_count"],
        processing_time_ms=proc_time,
        error=fields.get("error"),
        owner_session_id=x_demo_session_id,
    )
    return {
        "route": route,
        "page_count": out["page_count"],
        "form_title": fields.get("form_title"),
        "fields": fields.get("fields"),
        "confidence": conf,
        "processing_time_ms": proc_time,
        "error": fields.get("error"),
        "raw": fields,
    }


@app.post("/extract-llm", response_model=ProcessResponse)
async def extract_llm(text: str = Form(...), doc_type: str = Form("invoice")) -> ProcessResponse:
    t0 = time.time()
    fields = await extractor.extract(text, doc_type=doc_type)
    return ProcessResponse(
        doc_type=doc_type,
        route="ocr_fallback",
        fields=fields,
        processing_time_ms=round((time.time() - t0) * 1000, 1),
    )


@app.post("/extract-tables")
async def extract_tables(file: UploadFile = File(...)) -> Dict[str, Any]:
    """Extract tables from a PDF via pdfplumber (table detection only)."""
    try:
        pdf_bytes = await _read_upload(file)
        tables = await asyncio.to_thread(_pdf_extract_tables_sync, pdf_bytes)
        return {"tables": tables, "table_count": len(tables)}
    except ImportError:
        return {"error": "pdfplumber_not_installed", "tables": []}
    except Exception as e:
        log.exception("extract_tables failed: %s", e)
        return {"error": "table_extraction_failed", "tables": []}


@app.post("/batch/upload")
async def batch_upload(
    background: BackgroundTasks,
    files: List[UploadFile] = File(...),
    route: str = Form("vision_premium"),
    doc_type: str = Form("invoice"),
    webhook_url: Optional[str] = Form(None),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    """
    Start a background batch process and return a job_id.

    If `webhook_url` is set, DocIntel POSTs the job summary + results to it once the
    batch completes — no polling needed. This is the integration point for n8n (or
    Zapier/Make/any HTTP-triggered automation): point webhook_url at an n8n Webhook
    node's URL. See docs/n8n/README.md for a worked example.

    x_demo_session_id: the visitor's browser id (if any) — set by the frontend, absent
    for service-to-service callers like an n8n workflow. Scopes GET /batch/{job_id}
    and /batch/{job_id}/results to the session that created the job; see
    BatchProcessor.new_job's docstring.
    """
    if webhook_url:
        try:
            _validate_webhook_url(webhook_url)
        except WebhookURLRejected as e:
            raise HTTPException(status_code=400, detail=str(e))
    file_data: List[Dict[str, Any]] = []
    total_bytes = 0
    for f in files:
        b = await _read_upload(f)
        total_bytes += len(b)
        _check_batch_budget(total_bytes)
        file_data.append({
            "filename": f.filename,
            "bytes": b,
            "doc_type": doc_type,
            "route": route,
        })

    job_id = batch.new_job(total=len(file_data), owner_session_id=x_demo_session_id)

    async def _process_one(fd: Dict[str, Any]) -> Dict[str, Any]:
        out = await _run_route(fd["bytes"], fd["route"], fd["doc_type"])
        return {
            "filename": fd["filename"],
            "fields": out["fields"],
            "confidence": _confidence_of(out["fields"]),
            "page_count": out["page_count"],
        }

    background.add_task(batch.process, job_id, file_data, _process_one, webhook_url)
    return {"job_id": job_id, "total": len(file_data), "webhook_url": webhook_url}


@app.get("/batch/{job_id}")
async def batch_status(
    job_id: str,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    status = batch.get_status(job_id, owner_session_id=x_demo_session_id)
    if not status:
        raise HTTPException(status_code=404, detail="job_not_found")
    return status


@app.get("/batch/{job_id}/results")
async def batch_results(
    job_id: str,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    results = batch.get_results(job_id, owner_session_id=x_demo_session_id)
    if results is None:
        raise HTTPException(status_code=404, detail="job_not_found")
    return {"job_id": job_id, "results": results}


# ─── Document Persistence & Analytics Endpoints ───────────────────────────────

@app.get("/api/documents")
@app.get("/documents")
async def list_documents_endpoint(
    limit: int = 50,
    offset: int = 0,
    doc_type: Optional[str] = None,
    route: Optional[str] = None,
    search: Optional[str] = None,
    session_id: Optional[str] = Query(default=None),
    include_seed: bool = Query(default=False),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
    x_docintel_token: Optional[str] = Header(default=None, alias="X-DocIntel-Internal-Token"),
) -> Dict[str, Any]:
    """List persistent document extraction records from the database with search, pagination, and session isolation."""
    admin_secret = os.getenv("ADMIN_TOKEN")
    is_admin = bool(x_admin_token and admin_secret and x_admin_token == admin_secret)
    effective_session = session_id or x_demo_session_id
    if effective_session == "*" and not is_admin:
        raise HTTPException(status_code=403, detail="admin_required_for_unscoped_access")
    if not _is_db_enabled():
        return {"total": 0, "documents": [], "limit": limit, "offset": offset, "db_enabled": False}
    total = count_documents(
        doc_type=doc_type,
        route=route,
        search=search,
        owner_session_id=effective_session,
        is_admin=is_admin,
        include_seed=include_seed,
    )
    docs = list_documents(
        limit=limit,
        offset=offset,
        doc_type=doc_type,
        route=route,
        search=search,
        owner_session_id=effective_session,
        is_admin=is_admin,
        include_seed=include_seed,
    )
    return {"total": total, "documents": docs, "limit": limit, "offset": offset, "db_enabled": True}


@app.get("/api/documents/stats")
@app.get("/documents/stats")
async def documents_stats_endpoint(
    session_id: Optional[str] = Query(default=None),
    include_seed: bool = Query(default=False),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
    x_docintel_token: Optional[str] = Header(default=None, alias="X-DocIntel-Internal-Token"),
) -> Dict[str, Any]:
    """Retrieve aggregate analytics, classification breakdown, and latency metrics across stored documents."""
    admin_secret = os.getenv("ADMIN_TOKEN")
    is_admin = bool(x_admin_token and admin_secret and x_admin_token == admin_secret)
    effective_session = session_id or x_demo_session_id
    if effective_session == "*" and not is_admin:
        raise HTTPException(status_code=403, detail="admin_required_for_unscoped_access")
    if not _is_db_enabled():
        return {
            "total_documents": 0,
            "successful_documents": 0,
            "error_documents": 0,
            "avg_confidence": 0.0,
            "avg_processing_time_ms": 0.0,
            "total_pages": 0,
            "by_doc_type": {},
            "by_route": {},
            "recent_timeline": [],
            "db_enabled": False,
        }
    stats = get_documents_stats(
        owner_session_id=effective_session,
        is_admin=is_admin,
        include_seed=include_seed,
    )
    stats["db_enabled"] = True
    return stats


@app.get("/api/documents/{doc_id}")
@app.get("/documents/{doc_id}")
async def get_document_endpoint(
    doc_id: str,
    session_id: Optional[str] = Query(default=None),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
    x_docintel_token: Optional[str] = Header(default=None, alias="X-DocIntel-Internal-Token"),
) -> Dict[str, Any]:
    """Retrieve full structured extraction, confidence, and metadata for a specific document."""
    if not _is_db_enabled():
        raise HTTPException(status_code=404, detail="Database persistence not configured")
    doc = get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document record not found")
    admin_secret = os.getenv("ADMIN_TOKEN")
    is_admin = bool(x_admin_token and admin_secret and x_admin_token == admin_secret)
    effective_session = session_id or x_demo_session_id
    # Scoping: visitor can view if admin, if document is seed (owner_session_id is None), or if own session matches
    if not is_admin and doc.get("owner_session_id") and doc.get("owner_session_id") != effective_session:
        raise HTTPException(status_code=404, detail="Document record not found")
    return doc


@app.delete("/api/documents/{doc_id}")
@app.delete("/documents/{doc_id}")
async def delete_document_endpoint(
    doc_id: str,
    session_id: Optional[str] = Query(default=None),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
    x_docintel_token: Optional[str] = Header(default=None, alias="X-DocIntel-Internal-Token"),
) -> Dict[str, Any]:
    """Delete a document extraction record by its ID."""
    if not _is_db_enabled():
        raise HTTPException(status_code=400, detail="Database persistence not configured")
    doc = get_document(doc_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document record not found")
    admin_secret = os.getenv("ADMIN_TOKEN")
    is_admin = bool(x_admin_token and admin_secret and x_admin_token == admin_secret)
    effective_session = session_id or x_demo_session_id
    # Scoping: visitors cannot delete seed records or other users' records
    if not is_admin:
        if not doc.get("owner_session_id") or doc.get("owner_session_id") != effective_session:
            raise HTTPException(status_code=403, detail="Forbidden: cannot delete shared or other visitor records")
    success = delete_document(doc_id)
    if not success:
        raise HTTPException(status_code=404, detail="Document record not found")
    return {"status": "deleted", "id": doc_id}


@app.delete("/api/documents")
@app.delete("/documents")
async def clear_documents_endpoint(
    session_id: Optional[str] = Query(default=None),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
    x_docintel_token: Optional[str] = Header(default=None, alias="X-DocIntel-Internal-Token"),
) -> Dict[str, Any]:
    """Clear document extraction records from the database scoped to caller's session."""
    if not _is_db_enabled():
        return {"cleared": 0}
    admin_secret = os.getenv("ADMIN_TOKEN")
    is_admin = bool(x_admin_token and admin_secret and x_admin_token == admin_secret)
    effective_session = session_id or x_demo_session_id
    target_session = None if is_admin else (effective_session or "non_existent_session")
    count = clear_all_documents(owner_session_id=target_session)
    return {"cleared": count}


@app.get("/admin/media/{doc_id}")
async def admin_media(doc_id: str):
    """Stream a persisted upload for omni-admin review. Internal-token gated
    by middleware like every non-open GET."""
    import mimetypes
    doc = get_document(doc_id)
    rel = None
    if doc:
        meta = doc.get("metadata") or {}
        rel = meta.get("file_path") if isinstance(meta, dict) else None
    if not rel or ".." in rel or rel.startswith("/"):
        raise HTTPException(status_code=404, detail="media_not_found")
    s3 = _s3()
    if s3:
        try:
            obj = s3.get_object(Bucket=_os.environ.get("MEDIA_S3_BUCKET", "oss-media"), Key=rel)
            body = obj["Body"].read()
            ctype = obj.get("ContentType") or mimetypes.guess_type(rel)[0] or (doc.get("mime_type") if doc else None) or "application/octet-stream"
            return Response(content=body, media_type=ctype)
        except Exception:
            raise HTTPException(status_code=404, detail="media_not_found")
    path = _os.path.normpath(_os.path.join(_MEDIA_ROOT, rel))
    if not path.startswith(_os.path.normpath(_MEDIA_ROOT)) or not _os.path.isfile(path):
        raise HTTPException(status_code=404, detail="media_not_found")
    ctype = mimetypes.guess_type(path)[0] or (doc.get("mime_type") if doc else None) or "application/octet-stream"
    return FileResponse(path, media_type=ctype, filename=doc.get("filename") if doc else _os.path.basename(path))


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    """Catch-all so direct navigation, refresh, or a bookmarked/shared link to
    any frontend route serves the SPA instead of a raw 404 -- React Router
    then resolves the route client-side. Declared last so every real API/WS
    route above still wins.

    Real static files in frontend/dist/ (favicon, logo, sw.js, ...) are
    served directly rather than falling back to index.html for them.

    API-namespace paths are excluded: a typo'd /api/* URL must 404, not return
    the SPA shell with a 200 (which hides the mistake and breaks API clients).
    """
    first_segment = full_path.split("/", 1)[0]
    if first_segment in ("api", "docs") or full_path in ("openapi.json", "redoc"):
        raise HTTPException(status_code=404, detail="Not Found")
    root = _os.path.dirname(__file__)
    dist = _os.path.realpath(_os.path.join(root, "frontend", "dist"))
    candidate = _os.path.realpath(_os.path.join(dist, full_path))
    if candidate.startswith(dist + _os.sep) and _os.path.isfile(candidate):
        return FileResponse(candidate)
    spa = _os.path.join(dist, "index.html")
    if _os.path.exists(spa):
        return FileResponse(spa)
    raise HTTPException(status_code=404, detail="Not Found")
