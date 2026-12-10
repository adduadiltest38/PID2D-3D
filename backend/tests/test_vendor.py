import hashlib
import re

from app.core.config import PROJECT_DIR

FRONTEND = PROJECT_DIR / "frontend"
VERSIONS = FRONTEND / "vendor" / "VERSIONS.md"
ROW_RE = re.compile(r"^\| `([^`]+)` \| `([0-9a-f]{64})` \| (\d+) \| (https://\S+) \|$", re.MULTILINE)


def listed_files() -> dict[str, tuple[str, int, str]]:
    return {path: (sha, int(size), url) for path, sha, size, url in ROW_RE.findall(VERSIONS.read_text(encoding="utf-8"))}


def test_every_vendor_file_matches_versions_md():
    rows = listed_files()
    assert len(rows) == 16
    for path, (sha, size, url) in rows.items():
        body = (FRONTEND / path).read_bytes()
        assert len(body) == size and hashlib.sha256(body).hexdigest() == sha, path
        assert url.startswith("https://cdn.jsdelivr.net/npm/") and "@" in url, path  # pinned version


def test_no_unlisted_vendor_files():
    rows = listed_files()
    on_disk = {
        p.relative_to(FRONTEND).as_posix()
        for folder in ("vendor", "fonts")
        for p in (FRONTEND / folder).rglob("*")
        if p.is_file()
    }
    assert on_disk - {"vendor/VERSIONS.md"} == set(rows)


def test_fonts_served_as_woff2(client):
    for name in ("space-grotesk-latin-wght-normal.woff2", "jetbrains-mono-latin-wght-normal.woff2"):
        res = client.get(f"/fonts/{name}")
        assert res.status_code == 200 and res.headers["content-type"] == "font/woff2", name
