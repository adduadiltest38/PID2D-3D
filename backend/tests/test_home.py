"""Home (drop-and-go + 3D reveal) and Advanced pages: CSP, no inline code but the importmap, assets present."""
import re
from html.parser import HTMLParser

from app.core.config import PROJECT_DIR
from app.core.security import CSP_STRICT, importmap_csp

FRONTEND = PROJECT_DIR / "frontend"
HOME_MODULES = (
    "home.js", "pipeline-client.js", "extract-view.js", "motion.js", "api.js", "dom.js", "reveal.js", "three-common.js",
)


class _Page(HTMLParser):
    """Collects what the CSP cares about: scripts, inline styles / handlers, asset references."""

    def __init__(self):
        super().__init__()
        self.scripts: list[dict] = []
        self.inline_attrs: list[str] = []
        self.refs: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script":
            self.scripts.append(a)
        if tag == "style":
            self.inline_attrs.append("<style>")
        self.inline_attrs += [k for k in a if k == "style" or k.startswith("on")]
        for key in ("src", "href", "poster"):
            value = a.get(key)
            if value and not value.startswith(("data:", "/", "#", "http")) and "?" not in value:
                self.refs.append(value)


def _parse(text: str) -> _Page:
    page = _Page()
    page.feed(text)
    return page


def test_home_csp_is_strict_plus_its_importmap(client):
    home_csp = importmap_csp(FRONTEND, "index.html")
    assert home_csp != CSP_STRICT and "unsafe-inline" not in home_csp
    for path in ("/", "/index.html"):
        res = client.get(path)
        assert res.status_code == 200, path
        assert res.headers["content-security-policy"] == home_csp, path
    res = client.get("/advanced.html")
    assert res.status_code == 200
    assert res.headers["content-security-policy"] == CSP_STRICT


def test_home_page_has_no_inline_code_and_its_assets_exist(client):
    page = _parse(client.get("/").text)
    assert page.scripts == [{"src": "js/theme-switch.js"}, {"type": "importmap"}, {"type": "module", "src": "js/home.js"}]
    assert page.inline_attrs == []
    assert 'id="reveal"' in client.get("/").text
    assert {"css/theme.css", "media/hero.webm", "media/hero.mp4", "media/hero-poster.jpg"} <= set(page.refs)
    for ref in page.refs:
        assert (FRONTEND / ref).is_file(), ref
    assert 'id="api-status"' in client.get("/").text


def test_home_video_is_muted_looping_and_started_by_script(client):
    text = client.get("/").text
    video = re.search(r"<video[^>]*>", text).group(0)
    for attr in ("muted", "loop", "playsinline", 'poster="media/hero-poster.jpg"'):
        assert attr in video, attr
    assert "autoplay" not in video  # home.js plays it only when motion is allowed


def test_home_modules_served_as_javascript(client):
    for name in HOME_MODULES:
        res = client.get(f"/js/{name}")
        assert res.status_code == 200 and res.headers["content-type"].startswith("text/javascript"), name


def test_home_modules_set_text_safely():
    """Dynamic text goes through textContent / el(); no HTML string sinks in the new modules."""
    for name in ("home.js", "pipeline-client.js", "extract-view.js", "reveal.js", "three-common.js", "viewer.js",
                 "motion.js", "theme-switch.js"):
        source = (FRONTEND / "js" / name).read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
            assert sink not in source, f"{name}: {sink}"


def test_advanced_page_keeps_the_old_home(client):
    text = client.get("/advanced.html").text
    page = _parse(text)
    assert page.scripts == [{"src": "js/theme-switch.js"}, {"type": "module", "src": "js/upload.js"}]
    assert page.inline_attrs == []
    for marker in ('id="project-form"', 'id="upload-form"', 'id="project-list"', 'id="api-status"'):
        assert marker in text, marker
    assert 'href="advanced.html"' in client.get("/project.html").text  # back link to the project list


def test_three_loaded_only_for_the_reveal():
    """A plain home visit must not pull three.js: home.js imports reveal.js dynamically, nothing else static."""
    home = (FRONTEND / "js" / "home.js").read_text(encoding="utf-8")
    assert 'import("./reveal.js")' in home
    static = re.findall(r'^import .* from "([^"]+)";', home, re.MULTILINE)
    assert "./reveal.js" not in static and "three" not in static and "./three-common.js" not in static


def test_review_and_viewer_pages_use_the_theme(client):
    """Same frame as home: theme stylesheets, theme switch first, top bar with the toggle; no inline code."""
    for path, modules in (("/project.html", ["js/jobs.js", "js/graph-review.js"]), ("/viewer.html", ["js/viewer.js"])):
        text = client.get(path).text
        page = _parse(text)
        assert page.inline_attrs == [], path
        assert page.scripts[0] == {"src": "js/theme-switch.js"}, path
        assert [s["src"] for s in page.scripts if s.get("type") == "module"] == modules, path
        assert {"css/main.css", "css/theme.css", "css/app.css"} <= set(page.refs), path
        assert page.refs.index("css/theme.css") < page.refs.index("css/app.css"), path
        for marker in ('class="topbar"', 'id="theme-toggle"', 'class="sky"', 'id="api-status"'):
            assert marker in text, (path, marker)
        for ref in page.refs:
            assert (FRONTEND / ref).is_file(), ref


def test_theme_switch_is_a_classic_script_with_guarded_storage():
    """Runs before first paint (no module), and blocked storage never breaks the page."""
    source = (FRONTEND / "js" / "theme-switch.js").read_text(encoding="utf-8")
    assert "import " not in source and "export " not in source
    assert source.count("localStorage") == source.count("try {") == 2
