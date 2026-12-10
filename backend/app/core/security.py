"""Upload validation (magic bytes, size, page/pixel caps), request body caps, security headers, CORS."""
import base64
import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePath

import pymupdf
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from PIL import Image
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings
from app.core.logging import internal_error_response


@dataclass(frozen=True)
class FileKind:
    ext: str  # canonical extension used for storage
    mime: str
    magic: bytes
    exts: frozenset[str]  # accepted user extensions


KINDS = (
    FileKind("pdf", "application/pdf", b"%PDF-", frozenset({".pdf"})),
    FileKind("png", "image/png", b"\x89PNG\r\n\x1a\n", frozenset({".png"})),
    FileKind("jpg", "image/jpeg", b"\xff\xd8\xff", frozenset({".jpg", ".jpeg"})),
)

_FORBIDDEN_NAME_CHARS = set('/\\:*?"<>|') | {chr(c) for c in range(32)}
# Unicode control / format / private-use / surrogate: bidi overrides (U+202E), zero-width chars, BOM.
# Not "Cn" (unassigned): that would refuse characters newer than this Python's Unicode tables.
_FORBIDDEN_NAME_CATEGORIES = {"Cc", "Cf", "Co", "Cs"}


def bad_request(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, detail)


def check_filename(name: str | None) -> str:
    """Display name only (never used in a path), but reject anything path-like."""
    if not name or len(name) > 255 or name.strip(" .") == "":
        raise bad_request("Invalid file name.")
    if any(ch in _FORBIDDEN_NAME_CHARS for ch in name) or ".." in name:
        raise bad_request("Invalid file name.")
    if any(unicodedata.category(ch) in _FORBIDDEN_NAME_CATEGORIES for ch in name):
        raise bad_request("Invalid file name.")
    return name


def detect_kind(name: str, head: bytes) -> FileKind:
    """Type comes from magic bytes; the extension must be allowed and agree with them."""
    ext = PurePath(name).suffix.lower()
    kind = next((k for k in KINDS if head.startswith(k.magic)), None)
    if kind is None or ext not in kind.exts:
        raise bad_request("Unsupported or mismatched file type. Allowed: PDF, PNG, JPG.")
    return kind


def count_pages(kind: FileKind, content: bytes, settings: Settings) -> int:
    """Parse just enough to enforce caps. Returns page count (images = 1)."""
    if kind.ext == "pdf":
        try:
            with pymupdf.open(stream=content, filetype="pdf") as doc:
                if doc.needs_pass:
                    raise bad_request("Encrypted PDFs are not supported.")
                pages = doc.page_count
        except HTTPException:
            raise
        except Exception:
            raise bad_request("Unreadable PDF.") from None
        if pages < 1 or pages > settings.max_pdf_pages:
            raise bad_request(f"PDF must have 1-{settings.max_pdf_pages} pages.")
        return pages

    # Pillow's own bomb check uses Image.MAX_IMAGE_PIXELS, set from MAX_IMAGE_PIXELS at app start.
    try:
        with Image.open(io.BytesIO(content)) as im:  # reads header only
            width, height = im.size
            if width * height > settings.max_image_pixels:
                raise bad_request("Image too large (pixel count).")
            im.verify()
    except HTTPException:
        raise
    except Exception:
        raise bad_request("Unreadable image.") from None
    return 1


# --- headers / CORS -------------------------------------------------------

CSP_STRICT = (
    "default-src 'self'; img-src 'self' data: blob:; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)
# Swagger UI (/docs) pulls its bundle from jsdelivr (FastAPI's swagger-ui-dist@5 path only) and
# boots with an inline script: a documented exception, limited to /docs.
SWAGGER_CDN = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/"
CSP_DOCS = (
    f"default-src 'self'; script-src 'self' 'unsafe-inline' {SWAGGER_CDN}; "
    f"style-src 'self' 'unsafe-inline' {SWAGGER_CDN}; "
    "img-src 'self' data: https://fastapi.tiangolo.com; object-src 'none'; "
    "base-uri 'self'; frame-ancestors 'none'"
)
# Pages with three.js (3D viewer, home reveal, live twin): its modules are vendored ('self'); each
# page's inline importmap is allowed by its hash only. URL path -> page file under frontend/.
IMPORTMAP_PAGES = {
    "/viewer.html": "viewer.html", "/twin.html": "twin.html", "/": "index.html", "/index.html": "index.html",
}
_IMPORTMAP_RE = re.compile(r'<script type="importmap">(.*?)</script>', re.DOTALL)


def importmap_text(frontend_dir: Path, page: str = "viewer.html") -> str | None:
    """A page's inline importmap as the browser hashes it: the HTML parser turns CRLF / CR into LF first."""
    path = frontend_dir / page
    if not path.is_file():
        return None
    # Universal newlines = the parser's normalisation, so a CRLF checkout hashes the same as LF.
    match = _IMPORTMAP_RE.search(path.read_text(encoding="utf-8"))
    return match.group(1) if match else None


def importmap_csp(frontend_dir: Path, page: str = "viewer.html") -> str:
    """Strict CSP plus the page's importmap hash; strict only when the page has no importmap."""
    text = importmap_text(frontend_dir, page)
    if text is None:
        return CSP_STRICT
    digest = base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode()
    return (
        f"default-src 'self'; script-src 'self' 'sha256-{digest}'; "
        "img-src 'self' data: blob:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
    )


BASE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
DOCS_PATHS = ("/docs", "/docs/oauth2-redirect")
UPLOAD_PATH_RE = re.compile(r"/api/v1/projects/[^/]+/documents")


class BodyTooLarge(HTTPException):
    def __init__(self, detail: str):
        super().__init__(status.HTTP_413_CONTENT_TOO_LARGE, detail)


class BodySizeLimit:
    """Caps every request body: by Content-Length up front, and by the bytes actually received, so a
    chunked body (no Content-Length) is stopped too before multipart parsing spools it to disk.
    The upload route gets the file cap, every other route `MAX_JSON_BODY_MB`."""

    def __init__(self, app: ASGIApp, upload_limit: int, body_limit: int):
        self.app = app
        self.upload_limit = upload_limit
        self.body_limit = body_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if UPLOAD_PATH_RE.fullmatch(scope["path"]):
            limit, detail = self.upload_limit, "File too large."
        else:
            limit, detail = self.body_limit, "Request body too large."

        length = Headers(scope=scope).get("content-length")
        if length and length.isdigit() and int(length) > limit:
            response = JSONResponse({"detail": detail}, status.HTTP_413_CONTENT_TOO_LARGE)
            return await response(scope, receive, send)

        received = 0
        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    if response_started:  # e.g. a FileResponse watching for disconnect: just end it
                        return {"type": "http.disconnect"}
                    raise BodyTooLarge(detail)  # FastAPI re-raises HTTPExceptions from body parsing -> 413
            return message

        await self.app(scope, limited_receive, tracking_send)


class SecurityHeaders:
    """Security headers + per-path CSP on every response, set on `http.response.start`.

    Pure ASGI (not BaseHTTPMiddleware), so long streaming responses (SSE) pass straight through and
    a client disconnect reaches the endpoint. An unhandled error before the response starts becomes
    the generic 500 with headers; once a response has started it can only be re-raised."""

    def __init__(self, app: ASGIApp, csp_by_path: dict[str, str]):
        self.app = app
        self.csp_by_path = csp_by_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        csp = self.csp_by_path.get(scope["path"], CSP_STRICT)
        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers.update(BASE_HEADERS)
                headers["Content-Security-Policy"] = csp
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception as exc:
            if started:
                raise
            response = internal_error_response(Request(scope, receive), exc)
            await response(scope, receive, send_with_headers)


def install_http_security(app: FastAPI, settings: Settings) -> None:
    csp_by_path = {path: CSP_DOCS for path in DOCS_PATHS} | {
        path: importmap_csp(settings.frontend_dir, page) for path, page in IMPORTMAP_PAGES.items()
    }

    # Added first = innermost, so its 413 still passes through the header middleware below.
    app.add_middleware(
        BodySizeLimit,
        upload_limit=settings.max_upload_bytes + 1024 * 1024,  # multipart overhead
        body_limit=settings.max_json_body_bytes,
    )

    app.add_middleware(SecurityHeaders, csp_by_path=csp_by_path)

    # Added after, so CORS is the outer layer and preflights are answered first.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Accept", "Content-Type"],
        allow_credentials=False,
    )
