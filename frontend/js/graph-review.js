// Graph review: page image + SVG overlay of node boxes, side panel to edit nodes and edges,
// save (PUT) and approve. Mounts only when the URL has ?job=<uuid>.
// Graph text is untrusted (it comes from the drawing via an LLM): it only goes through textContent,
// setAttribute and form values, never innerHTML.
import { api, pageImageUrl } from "./api.js";
import { el, isUuid, setMessage } from "./dom.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const KINDS = ["equipment", "valve", "instrument", "connector", "other"];
const DIM_FIELDS = {
  equipment: ["diameter_m", "length_m", "width_m", "height_m"],
  valve: ["line_size_in", "length_m"],
};
const ORIENTATIONS = ["", "horizontal", "vertical"];
const ZOOM_STEP = 1.25;
const MIN_ZOOM = 0.02;
const MAX_ZOOM = 8;
const FOCUS_ZOOM = 0.6; // zoom used when jumping to an item, if currently further out
const MIN_BOX = 4; // smallest drawn box side, in page-image pixels
const DRAG_PX = 3; // pointer moves less than this: a click, not a pan

const $ = (id) => document.getElementById(id);
const ui = {
  section: $("review"),
  state: $("review-state"),
  page: $("review-page"),
  zoomIn: $("zoom-in"),
  zoomOut: $("zoom-out"),
  zoomFit: $("zoom-fit"),
  addNode: $("add-node"),
  save: $("save-graph"),
  approve: $("approve-graph"),
  msg: $("review-msg"),
  viewer: $("viewer"),
  stage: $("stage"),
  img: $("page-img"),
  overlay: $("overlay"),
  editor: $("editor"),
  issueCount: $("issue-count"),
  issuesStale: $("issues-stale"),
  issueList: $("issue-list"),
  nodeCount: $("node-count"),
  nodeFilter: $("node-filter"),
  nodeList: $("node-list"),
  edgeCount: $("edge-count"),
  edgeAdd: $("edge-add"),
  edgeFrom: $("edge-from"),
  edgeTo: $("edge-to"),
  edgeList: $("edge-list"),
  fixCount: $("fix-count"),
  fixList: $("fix-list"),
};

const params = new URLSearchParams(window.location.search);
const projectId = params.get("id");
const jobId = params.get("job");

const st = {
  job: null,
  graph: null,
  report: null, // ValidationReport; null if the job has none
  pages: 1,
  page: 1,
  img: { w: 0, h: 0 },
  sel: null, // { type: "node" | "edge", id }
  dirty: false,
  drawing: false,
  draft: null, // box being drawn, page-image pixels
  view: { s: 1, tx: 0, ty: 0 },
};

const editable = () => st.job !== null && st.job.state === "review";
const nodeById = (nid) => st.graph.nodes.find((n) => n.id === nid);
const edgeById = (eid) => st.graph.edges.find((e) => e.id === eid);
const nodeName = (n) => (n ? n.tag || `(${n.kind} ${n.id})` : "?");
const optionLabel = (n) => `${n.tag || "(no tag)"} · ${n.kind} · ${n.id}`;
const kindClass = (kind) => `kind-${KINDS.includes(kind) ? kind : "other"}`;
const errorCount = () => (st.report ? st.report.issues.filter((i) => i.severity === "error").length : 0);
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

function svg(tag, attrs = {}, text) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  if (text !== undefined) node.textContent = String(text);
  return node;
}

function uniqueId(prefix, items) {
  const taken = new Set(items.map((x) => x.id));
  let n = 1;
  while (taken.has(`${prefix}${n}`)) n += 1;
  return `${prefix}${n}`;
}

function centre(node) {
  const b = node && node.bbox;
  return b && b.page === st.page ? { x: (b.x0 + b.x1) / 2, y: (b.y0 + b.y1) / 2 } : null;
}

// --- view: zoom / pan ---------------------------------------------------------------

function applyView() {
  const { s, tx, ty } = st.view;
  ui.stage.style.transform = `translate(${tx}px, ${ty}px) scale(${s})`;
}

function fit() {
  const r = ui.viewer.getBoundingClientRect();
  if (!st.img.w || !r.width) return;
  const s = clamp(Math.min(r.width / st.img.w, r.height / st.img.h), MIN_ZOOM, MAX_ZOOM);
  st.view = { s, tx: (r.width - st.img.w * s) / 2, ty: (r.height - st.img.h * s) / 2 };
  applyView();
}

function zoomAt(factor, cx, cy) {
  const v = st.view;
  const s = clamp(v.s * factor, MIN_ZOOM, MAX_ZOOM);
  v.tx = cx - (cx - v.tx) * (s / v.s);
  v.ty = cy - (cy - v.ty) * (s / v.s);
  v.s = s;
  applyView();
}

function zoomCentre(factor) {
  const r = ui.viewer.getBoundingClientRect();
  zoomAt(factor, r.width / 2, r.height / 2);
}

function focusBox(b) {
  const r = ui.viewer.getBoundingClientRect();
  const s = Math.max(st.view.s, FOCUS_ZOOM);
  st.view = { s, tx: r.width / 2 - ((b.x0 + b.x1) / 2) * s, ty: r.height / 2 - ((b.y0 + b.y1) / 2) * s };
  applyView();
}

function toImage(ev) {
  const r = ui.viewer.getBoundingClientRect();
  return {
    x: clamp((ev.clientX - r.left - st.view.tx) / st.view.s, 0, st.img.w),
    y: clamp((ev.clientY - r.top - st.view.ty) / st.view.s, 0, st.img.h),
  };
}

// --- overlay ----------------------------------------------------------------------

function selectedEdges() {
  if (!st.sel) return [];
  if (st.sel.type === "edge") return st.graph.edges.filter((e) => e.id === st.sel.id);
  return st.graph.edges.filter((e) => e.from === st.sel.id || e.to === st.sel.id);
}

function renderOverlay() {
  const { w, h } = st.img;
  ui.overlay.setAttribute("viewBox", `0 0 ${w} ${h}`);
  ui.overlay.setAttribute("width", w);
  ui.overlay.setAttribute("height", h);
  const parts = [];

  for (const e of selectedEdges()) {
    const a = centre(nodeById(e.from));
    const b = centre(nodeById(e.to));
    if (a && b) {
      const cls = `edge-line${e.service === "signal" ? " signal" : ""}`;
      parts.push(svg("line", { class: cls, x1: a.x, y1: a.y, x2: b.x, y2: b.y }));
    }
  }

  const selNode = st.sel && st.sel.type === "node" ? st.sel.id : null;
  for (const n of st.graph.nodes) {
    const b = n.bbox;
    if (!b || b.page !== st.page) continue;
    const group = svg("g", {
      class: `box ${kindClass(n.kind)}${n.id === selNode ? " selected" : ""}`,
      "data-node-id": n.id,
    });
    group.append(svg("rect", { x: b.x0, y: b.y0, width: Math.max(b.x1 - b.x0, 1), height: Math.max(b.y1 - b.y0, 1) }));
    if (n.tag) group.append(svg("text", { x: b.x0, y: Math.max(b.y0 - 6, 20) }, n.tag));
    parts.push(group);
  }

  if (st.draft) {
    const d = st.draft;
    parts.push(svg("rect", { class: "draft", x: d.x0, y: d.y0, width: d.x1 - d.x0, height: d.y1 - d.y0 }));
  }
  ui.overlay.replaceChildren(...parts);
}

// --- side panel -------------------------------------------------------------------

function field(labelText, input) {
  const id = `f-${labelText.replace(/\W+/g, "-")}`;
  input.id = id;
  return el("div", { class: "field" }, [el("label", { text: labelText, attrs: { for: id } }), input]);
}

function textInput(value, onChange, maxLength = 200) {
  const input = el("input", { attrs: { type: "text", maxlength: String(maxLength), autocomplete: "off" } });
  input.value = value ?? "";
  input.disabled = !editable();
  input.addEventListener("change", () => onChange(input.value.trim() || null));
  return input;
}

function selectInput(options, value, onChange) {
  const select = el("select", {}, options.map(([v, text]) => el("option", { text, attrs: { value: v } })));
  select.value = value;
  select.disabled = !editable();
  select.addEventListener("change", () => onChange(select.value));
  return select;
}

function nodeOptions() {
  return [...st.graph.nodes]
    .sort((a, b) => optionLabel(a).localeCompare(optionLabel(b)))
    .map((n) => [n.id, optionLabel(n)]);
}

function setDim(node, key, raw) {
  const value = Number(raw);
  if (raw === "") delete node.attrs[key];
  else if (Number.isFinite(value) && value > 0) node.attrs[key] = value;
  else {
    setMessage(ui.msg, `${key} must be a number above 0.`, "error");
    renderEditor();
    return;
  }
  node.attrs.dims_source = "user";
  changed();
}

function nodeEditor(n) {
  const parts = [
    el("p", { class: "muted small", text: `Node ${n.id}` + (n.bbox ? ` · page ${n.bbox.page}` : " · no box") }),
    field("Tag", textInput(n.tag, (v) => { n.tag = v; changed(); })),
    field("Kind", selectInput(KINDS.map((k) => [k, k]), n.kind, (v) => { n.kind = v; changed({ editor: true }); })),
    field("Subtype", textInput(n.subtype, (v) => { n.subtype = v; changed(); })),
  ];

  const dims = DIM_FIELDS[n.kind];
  if (dims) {
    for (const key of dims) {
      const input = el("input", { attrs: { type: "number", min: "0", step: "any", inputmode: "decimal" } });
      input.value = n.attrs[key] ?? "";
      input.disabled = !editable();
      input.addEventListener("change", () => setDim(n, key, input.value.trim()));
      parts.push(field(key, input));
    }
    if (n.kind === "equipment") {
      parts.push(field("orientation", selectInput(
        ORIENTATIONS.map((o) => [o, o || "—"]), n.attrs.orientation ?? "",
        (v) => {
          if (v) n.attrs.orientation = v;
          else delete n.attrs.orientation;
          n.attrs.dims_source = "user";
          changed();
        },
      )));
    }
    parts.push(el("p", { class: "muted small", text: `Dims source: ${n.attrs.dims_source ?? "—"}` }));
  }

  const links = st.graph.edges.filter((e) => e.from === n.id || e.to === n.id);
  parts.push(el("p", { class: "small", text: `Connections (${links.length})` }));
  parts.push(el("ul", { class: "side-list short" }, links.map((e) => {
    const other = nodeById(e.from === n.id ? e.to : e.from);
    return el("li", {}, [listButton(`${e.from === n.id ? "→" : "←"} ${nodeName(other)}${e.service === "signal" ? " (signal)" : ""}`,
      () => select({ type: "edge", id: e.id }), false)]);
  })));

  if (editable()) {
    const del = el("button", { class: "danger", text: "Delete node", attrs: { type: "button" } });
    del.addEventListener("click", () => removeNode(n.id));
    parts.push(del);
  }
  return parts;
}

function edgeEditor(e) {
  const options = nodeOptions();
  const parts = [
    el("p", { class: "muted small", text: `Edge ${e.id}` }),
    field("From", selectInput(options, e.from, (v) => { e.from = v; changed(); })),
    field("To", selectInput(options, e.to, (v) => { e.to = v; changed(); })),
    field("Service", selectInput([["", "pipe"], ["signal", "signal"]], e.service === "signal" ? "signal" : "", (v) => {
      e.service = v || null;
      changed();
    })),
    el("p", { class: "muted small", text: `Line tag: ${e.line_tag ?? "—"} · size: ${e.size ?? "—"}` }),
  ];
  if (editable()) {
    const del = el("button", { class: "danger", text: "Remove edge", attrs: { type: "button" } });
    del.addEventListener("click", () => removeEdge(e.id));
    parts.push(del);
  }
  return parts;
}

function renderEditor() {
  const node = st.sel && st.sel.type === "node" ? nodeById(st.sel.id) : null;
  const edge = st.sel && st.sel.type === "edge" ? edgeById(st.sel.id) : null;
  if (node) ui.editor.replaceChildren(...nodeEditor(node));
  else if (edge) ui.editor.replaceChildren(...edgeEditor(edge));
  else ui.editor.replaceChildren(el("p", { class: "muted", text: "Click a box on the drawing or an item in a list." }));
}

function listButton(text, onClick, selected) {
  const button = el("button", { class: `list-button${selected ? " selected" : ""}`, text, attrs: { type: "button" } });
  button.addEventListener("click", onClick);
  return button;
}

function renderNodeList() {
  const q = ui.nodeFilter.value.trim().toLowerCase();
  const shown = st.graph.nodes.filter((n) => !q || optionLabel(n).toLowerCase().includes(q));
  ui.nodeCount.textContent = String(st.graph.nodes.length);
  ui.nodeList.replaceChildren(...shown.map((n) => el("li", {}, [
    el("span", { class: `swatch ${kindClass(n.kind)}` }),
    listButton(optionLabel(n), () => select({ type: "node", id: n.id }, { focus: true }),
      st.sel && st.sel.type === "node" && st.sel.id === n.id),
  ])));
}

function renderEdgeList() {
  ui.edgeCount.textContent = String(st.graph.edges.length);
  ui.edgeList.replaceChildren(...st.graph.edges.map((e) => el("li", {}, [
    listButton(`${nodeName(nodeById(e.from))} → ${nodeName(nodeById(e.to))}${e.service === "signal" ? " (signal)" : ""}`,
      () => select({ type: "edge", id: e.id }, { focus: true }),
      st.sel && st.sel.type === "edge" && st.sel.id === e.id),
  ])));
  for (const select of [ui.edgeFrom, ui.edgeTo]) {
    const keep = select.value;
    select.replaceChildren(...nodeOptions().map(([v, text]) => el("option", { text, attrs: { value: v } })));
    if (keep && nodeById(keep)) select.value = keep;
    select.disabled = !editable();
  }
  ui.edgeAdd.querySelector("button").disabled = !editable();
}

function renderIssues() {
  const issues = st.report ? st.report.issues : [];
  ui.issueCount.textContent = String(issues.length);
  ui.issuesStale.hidden = !st.dirty;
  if (!issues.length) {
    ui.issueList.replaceChildren(el("li", { class: "muted", text: st.report ? "No issues." : "No validation report." }));
    return;
  }
  ui.issueList.replaceChildren(...issues.map((issue) => {
    const badge = el("span", { class: `sev sev-${issue.severity}`, text: issue.severity });
    const nid = issue.node_ids.find((x) => nodeById(x));
    const eid = issue.edge_ids.find((x) => edgeById(x));
    const edgeIssue = issue.code === "self_loop" || issue.code === "duplicate_edge";
    const node = nid ? { type: "node", id: nid } : null;
    const edge = eid ? { type: "edge", id: eid } : null;
    const target = edgeIssue ? edge || node : node || edge;
    if (!target) return el("li", { class: "issue" }, [badge, el("span", { text: ` ${issue.message}` })]);
    const button = listButton("", () => select(target, { focus: true }), false);
    button.append(badge, ` ${issue.message}`);
    return el("li", { class: "issue" }, [button]);
  }));
}

function renderFixes() {
  const fixes = st.report ? st.report.fixes : [];
  ui.fixCount.textContent = String(fixes.length);
  if (!fixes.length) {
    ui.fixList.replaceChildren(el("li", { class: "muted", text: "No validator fixes." }));
    return;
  }
  ui.fixList.replaceChildren(...fixes.map((f) => {
    const change = f.op.startsWith("set_") ? `: ${f.old ?? "—"} → ${f.new ?? "—"}` : "";
    const parts = [
      el("span", { class: `sev ${f.status === "applied" ? "sev-ok" : "sev-info"}`, text: f.status }),
      el("span", { text: ` ${f.op} ${f.node_id ?? f.edge_id ?? ""}${change}` }),
    ];
    const why = [f.reason, f.why].filter(Boolean).join(" · ");
    if (why) parts.push(el("span", { class: "muted small block", text: why }));
    return el("li", { class: "fix" }, parts);
  }));
}

function renderControls() {
  const state = st.job ? st.job.state : "";
  ui.state.replaceChildren(el("span", { class: `badge badge-${state}`, text: state.replace("_", " ") }));
  ui.save.disabled = !editable() || !st.dirty;
  ui.addNode.disabled = !editable();
  const errors = errorCount();
  ui.approve.disabled = !editable() || st.dirty || errors > 0;
  ui.approve.title = !editable() ? "Only a graph in review can be approved."
    : st.dirty ? "Save your edits first."
      : errors ? `Fix ${errors} blocking issue(s) first.` : "Approve the graph for 3D layout.";
  ui.viewer.classList.toggle("drawing", st.drawing);
  ui.addNode.setAttribute("aria-pressed", String(st.drawing));
}

// Something in the graph changed: re-render all but the editor (keeps focus while tabbing
// between fields), unless the editor itself must change (kind change, delete).
function changed({ editor = false } = {}) {
  st.dirty = true;
  render({ editor });
}

function render({ editor = true } = {}) {
  renderOverlay();
  if (editor) renderEditor();
  renderNodeList();
  renderEdgeList();
  renderIssues();
  renderFixes();
  renderControls();
}

// --- actions ----------------------------------------------------------------------

function select(sel, { focus = false } = {}) {
  st.sel = sel;
  if (focus && sel) {
    const node = sel.type === "node" ? nodeById(sel.id) : nodeById((edgeById(sel.id) || {}).from);
    if (node && node.bbox) {
      if (node.bbox.page !== st.page) {
        setPage(node.bbox.page, () => focusBox(node.bbox));
        return render();
      }
      focusBox(node.bbox);
    }
  }
  render();
}

function removeNode(nid) {
  st.graph.nodes = st.graph.nodes.filter((n) => n.id !== nid);
  st.graph.edges = st.graph.edges.filter((e) => e.from !== nid && e.to !== nid);
  st.sel = null;
  changed({ editor: true });
}

function removeEdge(eid) {
  st.graph.edges = st.graph.edges.filter((e) => e.id !== eid);
  st.sel = null;
  changed({ editor: true });
}

function addNode(box) {
  const node = {
    id: uniqueId("u", st.graph.nodes), tag: null, kind: "other", subtype: null,
    bbox: { page: st.page, ...box }, attrs: {},
  };
  st.graph.nodes.push(node);
  st.sel = { type: "node", id: node.id };
  setDrawing(false);
  changed({ editor: true });
  setMessage(ui.msg, "Node added: set its tag and kind.", "info");
}

function addEdge(ev) {
  ev.preventDefault();
  const from = ui.edgeFrom.value;
  const to = ui.edgeTo.value;
  if (!editable() || !from || !to) return;
  if (from === to) {
    setMessage(ui.msg, "An edge needs two different nodes.", "error");
    return;
  }
  const edge = { id: uniqueId("ue", st.graph.edges), from, to, line_tag: null, size: null, service: null };
  st.graph.edges.push(edge);
  st.sel = { type: "edge", id: edge.id };
  changed({ editor: true });
}

function setDrawing(on) {
  st.drawing = on && editable();
  st.draft = null;
  renderControls();
}

function setPage(n, then) {
  st.page = n;
  ui.page.value = String(n);
  ui.img.onload = () => {
    st.img = { w: ui.img.naturalWidth, h: ui.img.naturalHeight };
    fit();
    renderOverlay();
    if (then) then();
  };
  ui.img.onerror = () => setMessage(ui.msg, `Page ${n} image could not be loaded.`, "error");
  ui.img.src = pageImageUrl(jobId, n);
}

async function save() {
  ui.save.disabled = true;
  setMessage(ui.msg, "Saving…", "info");
  try {
    st.report = await api.saveGraph(jobId, st.graph);
    st.dirty = false;
    const errors = errorCount();
    setMessage(ui.msg, errors ? `Saved. ${errors} blocking issue(s) left.` : "Saved.", errors ? "error" : "ok");
  } catch (err) {
    setMessage(ui.msg, err.message, "error");
    if (err.status === 409) st.job = await api.getJob(jobId).catch(() => st.job);
  }
  render();
}

async function approve() {
  if (!window.confirm("Approve this graph? It becomes read-only and goes on to 3D layout.")) return;
  ui.approve.disabled = true;
  try {
    st.job = await api.approveJob(jobId);
    setDrawing(false);
    try {
      st.job = await api.runJob(jobId); // layout + 3D build in the background
      setMessage(ui.msg, "Graph approved. 3D build started.", "ok");
    } catch (err) {
      setMessage(ui.msg, `Graph approved, but the 3D build did not start: ${err.message}`, "error");
    }
    document.dispatchEvent(new CustomEvent("jobs-changed")); // jobs.js refreshes + polls
  } catch (err) {
    setMessage(ui.msg, err.message, "error");
  }
  render();
}

// --- events -----------------------------------------------------------------------

let drag = null;

function onPointerDown(ev) {
  if (ev.button !== 0 || !st.graph) return;
  ui.viewer.setPointerCapture(ev.pointerId);
  const hit = ev.target.closest && ev.target.closest("[data-node-id]");
  drag = {
    x: ev.clientX, y: ev.clientY, tx: st.view.tx, ty: st.view.ty, moved: false,
    nodeId: hit ? hit.getAttribute("data-node-id") : null,
    start: st.drawing ? toImage(ev) : null,
  };
}

function onPointerMove(ev) {
  if (!drag) return;
  const dx = ev.clientX - drag.x;
  const dy = ev.clientY - drag.y;
  if (Math.hypot(dx, dy) > DRAG_PX) drag.moved = true;
  if (drag.start) {
    const p = toImage(ev);
    st.draft = {
      x0: Math.min(drag.start.x, p.x), y0: Math.min(drag.start.y, p.y),
      x1: Math.max(drag.start.x, p.x), y1: Math.max(drag.start.y, p.y),
    };
    renderOverlay();
  } else if (drag.moved) {
    st.view.tx = drag.tx + dx;
    st.view.ty = drag.ty + dy;
    applyView();
  }
}

function onPointerUp() {
  if (!drag) return;
  const { start, moved, nodeId } = drag;
  drag = null;
  if (start) {
    const d = st.draft;
    st.draft = null;
    if (d && d.x1 - d.x0 >= MIN_BOX && d.y1 - d.y0 >= MIN_BOX) {
      const round = (v) => Math.round(v * 10) / 10;
      addNode({ x0: round(d.x0), y0: round(d.y0), x1: round(d.x1), y1: round(d.y1) });
    } else renderOverlay();
  } else if (!moved) {
    select(nodeId ? { type: "node", id: nodeId } : null);
  }
}

function onWheel(ev) {
  ev.preventDefault();
  const r = ui.viewer.getBoundingClientRect();
  zoomAt(ev.deltaY < 0 ? 1.15 : 1 / 1.15, ev.clientX - r.left, ev.clientY - r.top);
}

function onKey(ev) {
  if (!st.graph) return;
  const typing = ev.target.closest && ev.target.closest("input, select, textarea");
  if (ev.key === "Escape") {
    if (st.drawing) setDrawing(false);
    else if (!typing) select(null);
  } else if (ev.key === "Delete" && !typing && editable() && st.sel) {
    ev.preventDefault();
    if (st.sel.type === "node") removeNode(st.sel.id);
    else removeEdge(st.sel.id);
  }
}

function bindEvents() {
  ui.viewer.addEventListener("pointerdown", onPointerDown);
  ui.viewer.addEventListener("pointermove", onPointerMove);
  ui.viewer.addEventListener("pointerup", onPointerUp);
  ui.viewer.addEventListener("pointercancel", () => { drag = null; st.draft = null; renderOverlay(); });
  ui.viewer.addEventListener("wheel", onWheel, { passive: false });
  ui.zoomIn.addEventListener("click", () => zoomCentre(ZOOM_STEP));
  ui.zoomOut.addEventListener("click", () => zoomCentre(1 / ZOOM_STEP));
  ui.zoomFit.addEventListener("click", fit);
  ui.addNode.addEventListener("click", () => setDrawing(!st.drawing));
  ui.save.addEventListener("click", save);
  ui.approve.addEventListener("click", approve);
  ui.page.addEventListener("change", () => setPage(Number(ui.page.value)));
  ui.nodeFilter.addEventListener("input", renderNodeList);
  ui.edgeAdd.addEventListener("submit", addEdge);
  document.addEventListener("keydown", onKey);
  window.addEventListener("beforeunload", (ev) => {
    if (st.dirty) ev.preventDefault();
  });
}

async function load() {
  if (!isUuid(jobId) || !isUuid(projectId)) return; // no review requested (jobs.js reports a bad project id)
  ui.section.hidden = false;
  try {
    const [job, graph, project, report] = await Promise.all([
      api.getJob(jobId),
      api.getGraph(jobId),
      api.getProject(projectId),
      api.getIssues(jobId).catch((err) => (err.status === 404 ? null : Promise.reject(err))),
    ]);
    const doc = project.documents.find((d) => d.id === job.document_id);
    if (!doc) throw new Error("This job does not belong to this project.");
    Object.assign(st, { job, graph, report, pages: Math.max(1, doc.pages) });
  } catch (err) {
    setMessage(ui.msg, err.status === 404 ? "No graph for this job yet." : err.message, "error");
    return;
  }

  ui.page.replaceChildren(...Array.from({ length: st.pages }, (_, i) => el("option", {
    text: String(i + 1), attrs: { value: String(i + 1) },
  })));
  ui.page.disabled = st.pages === 1;
  if (!editable()) setMessage(ui.msg, `Read-only: job is ${st.job.state.replace("_", " ")}.`, "info");
  bindEvents();
  const first = st.graph.nodes.find((n) => n.bbox);
  setPage(first ? first.bbox.page : 1);
  render();
  ui.section.scrollIntoView({ block: "start" });
}

load();
