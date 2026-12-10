// Extraction view on the home page: the user's page image, then the job's symbol boxes, counters and
// issue badges on top of it. The SVG viewBox is the page image in pixels = the graph's bbox units.
// Only page 1 is drawn; the counters count every page.
import { el } from "./dom.js";
import { countUp, dur, ease, gsap, reducedMotion } from "./motion.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const KINDS = ["equipment", "valve", "instrument", "connector", "other"]; // also the pop-in order
const COUNTED = [
  { kind: "equipment", one: "equipment", many: "equipment" },
  { kind: "valve", one: "valve", many: "valves" },
  { kind: "instrument", one: "instrument", many: "instruments" },
];
const SEVERITY_RANK = { error: 0, warning: 1, info: 2 };
const SWEEP_S = 2.4; // one scan line pass over the page

const kindOf = (node) => (KINDS.includes(node.kind) ? node.kind : "other");

function svg(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  return node;
}

// root = <figure class="xview"> with .xview-img, .xview-overlay, .xview-scan, .xview-caption inside.
export function createExtractView(root) {
  const img = root.querySelector(".xview-img");
  const overlay = root.querySelector(".xview-overlay");
  const scan = root.querySelector(".xview-scan");
  const caption = root.querySelector(".xview-caption");
  const boxLayer = svg("g", { class: "xview-boxes" });
  const badgeLayer = svg("g", { class: "xview-badges" });
  overlay.append(boxLayer, badgeLayer);

  const counters = COUNTED.map((c) => {
    const n = el("b", { class: "count-n", text: "0" });
    const label = el("span", { text: c.many });
    return { ...c, n, label, value: 0, tween: null, node: el("span", { class: `count kind-${c.kind}` }, [n, " ", label]) };
  });
  const issueChip = el("span", { class: "chip chip-warn", attrs: { hidden: "" } });
  const pageNote = el("span", { class: "muted" });
  caption.replaceChildren(
    el("span", { class: "counts" }, counters.flatMap((c, i) => (i ? [" · ", c.node] : [c.node]))),
    issueChip,
    pageNote,
  );

  let gen = 0; // bumped by reset(): late async work of an old job is dropped
  let pageReady = null; // resolves to true once the page image is decoded
  let firstSweep = null; // resolves when the scan line has crossed the page once (symbols wait for it)
  let nodeKey = null; // ids of the boxes drawn, to skip identical re-renders
  let boxes = new Map(); // node id -> { rect, bbox }
  let popTl = null;
  let scanTween = null;

  function stopScan() {
    if (scanTween) scanTween.kill();
    scanTween = null;
    scan.hidden = true;
  }

  function startScan() {
    if (reducedMotion() || scanTween) return;
    scan.hidden = false;
    scanTween = gsap.fromTo(scan, { top: "0%" }, { top: "100%", duration: dur(SWEEP_S), ease: "none", repeat: -1 });
  }

  // Fade the page in and sweep a scan line over it until the symbols arrive.
  function showPage(url, pageCount) {
    if (pageReady) return pageReady;
    const mine = gen;
    root.hidden = false;
    pageNote.textContent = pageCount > 1 ? `Page 1 of ${pageCount}` : "";
    img.src = url;
    pageReady = img.decode().then(
      () => {
        if (mine !== gen) return false;
        const w = img.naturalWidth;
        const h = img.naturalHeight;
        overlay.setAttribute("viewBox", `0 0 ${w} ${h}`);
        gsap.fromTo(img, { autoAlpha: 0 }, { autoAlpha: 1, duration: dur(0.8), ease: ease.out });
        startScan();
        firstSweep = new Promise((resolve) => gsap.delayedCall(dur(SWEEP_S), resolve));
        return true;
      },
      () => {
        if (mine === gen) pageReady = null; // broken image: the next call loads it again
        return false;
      },
    );
    return pageReady;
  }

  function setCounts(graph) {
    counters.forEach((c, i) => {
      const to = graph.nodes.filter((n) => kindOf(n) === c.kind).length;
      if (to === c.value) return;
      if (c.tween) c.tween.kill();
      c.tween = countUp(c.value, to, (v) => {
        c.n.textContent = String(v);
        c.label.textContent = v === 1 ? c.one : c.many;
      }, { duration: 1.4, delay: 0.15 * i });
      c.value = to;
    });
  }

  // Symbol boxes (page 1) pop in by kind. A later graph (validator fixes) is redrawn without the pop.
  // Returns false when the view was reset meanwhile (nothing drawn).
  async function showGraph(graph) {
    const mine = gen;
    if (!(await pageReady) || mine !== gen) return false;
    await firstSweep; // a cached run has its symbols at once: still show one full scan first
    if (mine !== gen) return false;
    const nodes = graph.nodes.filter((n) => n.bbox && n.bbox.page === 1);
    const key = nodes.map((n) => n.id).join("|");
    setCounts(graph);
    if (key === nodeKey) return true;
    const first = nodeKey === null;
    nodeKey = key;
    stopScan();
    boxes = new Map();
    boxLayer.replaceChildren();
    badgeLayer.replaceChildren();

    const byKind = new Map(KINDS.map((k) => [k, []]));
    for (const n of nodes) {
      const b = n.bbox;
      const rect = svg("rect", {
        class: `xbox kind-${kindOf(n)}`,
        x: b.x0, y: b.y0, width: Math.max(b.x1 - b.x0, 1), height: Math.max(b.y1 - b.y0, 1),
      });
      boxLayer.append(rect);
      boxes.set(n.id, { rect, bbox: b });
      byKind.get(kindOf(n)).push(rect);
    }
    if (!first) return true;

    popTl = gsap.timeline();
    for (const rects of byKind.values()) {
      if (!rects.length) continue;
      popTl.fromTo(
        rects,
        { scale: 0, autoAlpha: 0, transformOrigin: "50% 50%" },
        { scale: 1, autoAlpha: 1, duration: dur(0.45), ease: ease.spring, stagger: dur(Math.min(0.04, 0.8 / rects.length)) },
        `>-${dur(0.2)}`,
      );
    }
    return true;
  }

  // One badge per flagged symbol (worst severity wins), flashed after the boxes are in.
  async function showIssues(report) {
    const mine = gen;
    if (!(await pageReady) || mine !== gen) return;
    badgeLayer.replaceChildren();
    const issues = [...report.issues].sort((a, b) => SEVERITY_RANK[a.severity] - SEVERITY_RANK[b.severity]);
    const r = Math.max(...overlay.getAttribute("viewBox").split(" ").map(Number)) * 0.008;
    const seen = new Set();
    const badges = [];
    for (const issue of issues) {
      for (const id of issue.node_ids) {
        const box = boxes.get(id);
        if (!box || seen.has(id)) continue;
        seen.add(id);
        const badge = svg("circle", { class: `xbadge sev-${issue.severity}`, cx: box.bbox.x1, cy: box.bbox.y0, r });
        badgeLayer.append(badge);
        badges.push(badge);
      }
    }
    const count = report.issues.length;
    issueChip.textContent = `${count} issue${count === 1 ? "" : "s"} flagged`;
    issueChip.hidden = count === 0;
    if (!badges.length) return;

    const wait = popTl && popTl.isActive() ? popTl.duration() - popTl.time() : 0;
    gsap.timeline({ delay: wait })
      .fromTo(badges, { scale: 0, autoAlpha: 0, transformOrigin: "50% 50%" },
        { scale: 1, autoAlpha: 1, duration: dur(0.4), ease: ease.spring, stagger: dur(0.03) })
      .to(badges, { autoAlpha: 0.3, duration: dur(0.22), ease: ease.inOut, repeat: 5, yoyo: true });
  }

  function reset() {
    gen += 1;
    stopScan();
    gsap.killTweensOf([img, ...boxLayer.children, ...badgeLayer.children]);
    if (popTl) popTl.kill();
    popTl = null;
    pageReady = null;
    firstSweep = null;
    nodeKey = null;
    boxes = new Map();
    boxLayer.replaceChildren();
    badgeLayer.replaceChildren();
    overlay.removeAttribute("viewBox");
    img.removeAttribute("src");
    for (const c of counters) {
      if (c.tween) c.tween.kill();
      c.tween = null;
      c.value = 0;
      c.n.textContent = "0";
      c.label.textContent = c.many;
    }
    issueChip.hidden = true;
    pageNote.textContent = "";
    root.hidden = true;
  }

  reset();
  return { showPage, showGraph, showIssues, reset };
}
