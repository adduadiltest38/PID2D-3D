import base64
import hashlib
import json
import logging
import re

from app.core.config import PROJECT_DIR
from app.core.security import BASE_HEADERS, IMPORTMAP_PAGES, importmap_csp, importmap_text
from app.db.session import get_db

LOCAL = "http://localhost:8000"


def assert_security_headers(res, csp_contains="default-src 'self'"):
    for key, value in BASE_HEADERS.items():
        assert res.headers.get(key) == value, key
    assert csp_contains in res.headers["content-security-policy"]


def test_headers_on_api_static_and_errors(client):
    for path in ("/api/v1/health", "/", "/api/v1/projects/nope", "/no-such-file.js"):
        res = client.get(path)
        assert_security_headers(res)
        assert "unsafe-inline" not in res.headers["content-security-policy"], path


def test_docs_csp_relaxed_only_on_docs(client):
    res = client.get("/docs")
    assert res.status_code == 200
    assert_security_headers(res, "https://cdn.jsdelivr.net")
    assert client.get("/redoc").status_code == 404


def test_importmap_pages_csp_allows_only_self_and_their_importmap(client):
    for path, page in IMPORTMAP_PAGES.items():
        res = client.get(path)
        assert res.status_code == 200, path
        csp = res.headers["content-security-policy"]
        assert_security_headers(res)
        text = importmap_text(PROJECT_DIR / "frontend", page)
        digest = base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()
        script_src = re.search(r"script-src ([^;]+)", csp).group(1).split()
        assert script_src == ["'self'", f"'sha256-{digest}'"], path
        assert "unsafe-inline" not in csp and "unsafe-eval" not in csp and "http" not in csp, path
    # The importmap hash stays on the pages that carry one.
    for path in ("/advanced.html", "/project.html", "/js/viewer.js", "/js/reveal.js", "/js/twin.js", "/api/v1/health"):
        assert "sha256-" not in client.get(path).headers["content-security-policy"], path


def test_importmaps_point_to_vendored_three(client):
    for page in ("viewer.html", "twin.html", "index.html"):
        imports = json.loads(importmap_text(PROJECT_DIR / "frontend", page))
        assert imports == {"imports": {
            "three": "/vendor/three/build/three.module.js",
            "three/addons/": "/vendor/three/examples/jsm/",
        }}, page
    for path in ("/vendor/three/build/three.module.js", "/vendor/three/build/three.core.js",
                 "/vendor/three/examples/jsm/loaders/GLTFLoader.js",
                 "/vendor/three/examples/jsm/controls/OrbitControls.js"):
        res = client.get(path)
        assert res.status_code == 200 and res.headers["content-type"].startswith("text/javascript"), path


def test_importmap_csp_hash_matches_parsed_importmap(tmp_path):
    lf, crlf = tmp_path / "lf", tmp_path / "crlf"
    for folder, nl in ((lf, b"\n"), (crlf, b"\r\n")):
        folder.mkdir()
        for page in ("viewer.html", "index.html"):
            (folder / page).write_bytes(b'<script type="importmap">' + nl + b'{"imports": {}}' + nl + b"</script>")
    # The browser hashes the parsed text (CRLF -> LF), so a CRLF checkout must give the LF hash.
    digest = base64.b64encode(hashlib.sha256(b'\n{"imports": {}}\n').digest()).decode()
    for page in ("viewer.html", "index.html"):
        assert f"'sha256-{digest}'" in importmap_csp(lf, page)
        assert importmap_csp(crlf, page) == importmap_csp(lf, page)
    assert "sha256-" not in importmap_csp(tmp_path / "missing")  # no page -> strict policy
    (lf / "plain.html").write_text("<p>no importmap</p>")
    assert "sha256-" not in importmap_csp(lf, "plain.html")


def test_unhandled_error_is_generic(client, caplog):
    def boom():
        raise RuntimeError("secret detail C:\\data\\app.db")

    client.app.dependency_overrides[get_db] = boom
    with caplog.at_level(logging.ERROR):
        res = client.get("/api/v1/projects")
    assert res.status_code == 500
    body = res.json()
    assert body["detail"] == "Internal server error." and len(body["error_id"]) == 32
    assert "secret" not in res.text and "Traceback" not in res.text
    assert_security_headers(res)
    assert any(getattr(r, "error_id", None) == body["error_id"] for r in caplog.records)


def test_cors_localhost_only(client):
    preflight = {"Access-Control-Request-Method": "POST"}
    ok = client.options("/api/v1/projects", headers={"Origin": LOCAL, **preflight})
    assert ok.headers.get("access-control-allow-origin") == LOCAL

    bad = client.options("/api/v1/projects", headers={"Origin": "https://evil.example", **preflight})
    assert "access-control-allow-origin" not in bad.headers
