// Live twin page: the job's 3D model with simulated process values streamed from the server (SSE).
// POST /twin starts (or joins) the job's simulation and returns what to draw; the stream sends one
// snapshot per tick. The stream closes while the tab is hidden and reconnects when it shows again.
import { api, modelUrl, showApiStatus, twinStreamUrl } from "./api.js";
import { el, isUuid, setMessage } from "./dom.js";
import { createLabelLayer } from "./labels3d.js";
import { enableRipples } from "./motion.js";
import {
  THREE, addThemedGrid, applyView, createHighlight, createStage, cssToken, enablePicking, fitView, indexScene, loadModel,
  screenPoint, showDetails,
} from "./three-common.js";
import { createTwinVisuals, formatTag, itemRows } from "./twin-visuals.js";

const DEMOS = new Set(["sample01"]);
const MAX_RETRIES = 5;
const RETRYABLE = new Set([0, 429, 503]); // no network, too many streams, all twin slots busy
const reconnectDelay = (attempt) => Math.min(30, 2 ** (attempt + 1)) * 1000; // doubles from 2 s, at most 30 s

const $ = (id) => document.getElementById(id);
const view = $("twin-view");
const msg = $("twin-msg");
const details = $("twin-details");
const live = $("twin-live");
const stateChip = $("twin-state");
const clock = $("twin-clock");
const restartButton = $("twin-restart");

const params = new URLSearchParams(window.location.search);
let projectId = params.get("id");
let jobId = params.get("job");

let stage, labelRenderer, model, grid, items, summary, visuals;
let nodes = [];
let es = null;
let lastSnap = null;
let retries = 0;
let retryTimer = null;
let rafId = 0;
let lastFrame = 0;
let frames = 0;
let state = "connecting";
const highlight = createHighlight();

const STATE_TEXT = {
  connecting: "Connecting…", live: "Live", reconnecting: "Reconnecting…", paused: "Paused (tab hidden)",
  lost: "Stream lost", stopped: "Stopped",
};

function setState(next, text) {
  state = next;
  stateChip.dataset.state = next;
  stateChip.textContent = text || STATE_TEXT[next];
  restartButton.hidden = !(next === "lost" || next === "stopped");
}

function formatClock(t) {
  const s = Math.floor(t);
  const parts = [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60];
  if (!parts[0]) parts.shift(); // m:ss below an hour, h:mm:ss above
  return `t = ${parts.map((v, i) => (i ? String(v).padStart(2, "0") : String(v))).join(":")}`;
}

// --- side panel: live values of the selected object -----------------------------------------------

function liveRows(id) {
  const rows = itemRows(lastSnap && lastSnap.items[id]);
  for (const b of summary.bindings) {
    if (b.id === id || b.target_id === id) rows.push([b.tag || b.key, formatTag(lastSnap && lastSnap.tags[b.key])]);
  }
  return rows;
}

function renderLive() {
  const node = highlight.node;
  const rows = node ? liveRows(node.userData.id) : [];
  if (!rows.length) {
    live.replaceChildren(el("dt", { class: "muted", text: node ? "No simulated values" : "—" }), el("dd"));
    return;
  }
  live.replaceChildren(...rows.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", { text: v })]));
}

function select(node) {
  highlight.set(node);
  showDetails(details, items, node);
  renderLive();
}

// --- stream ---------------------------------------------------------------------------------------

function onSnapshot(event) {
  let snap;
  try {
    snap = JSON.parse(event.data);
  } catch {
    return;
  }
  if (lastSnap && snap.t_s < lastSnap.t_s) visuals.reset(); // a fresh session started at t = 0
  lastSnap = snap;
  retries = 0;
  if (state !== "live") setState("live");
  visuals.apply(snap);
  clock.textContent = formatClock(snap.t_s);
  if (highlight.node) renderLive();
}

function onEnd(event) {
  let body = {};
  try {
    body = JSON.parse(event.data);
  } catch {
    // treated as a plain end
  }
  closeStream();
  if (body.reason === "refresh") {
    if (!document.hidden) connect(); // hidden: reopened when the tab shows again
  } else if (body.reason === "replaced") {
    window.location.reload(); // the job was laid out again: new model, new twin
  } else if (body.reason === "error") {
    setState("stopped", "Simulation stopped");
    setMessage(msg, `The simulation stopped with an error (error id ${body.error_id || "unknown"}).`, "error");
  } else {
    restart(); // idle / evicted / shutdown: start a fresh session
  }
}

function connect() {
  closeStream();
  es = new EventSource(twinStreamUrl(jobId));
  es.addEventListener("snapshot", onSnapshot);
  es.addEventListener("end", onEnd);
  es.addEventListener("error", () => {
    if (!es) return;
    if (es.readyState === EventSource.CONNECTING) {
      setState("reconnecting"); // the browser retries by itself (retry: hint)
    } else {
      scheduleRestart(); // HTTP error (e.g. the session is gone): the browser gave up
    }
  });
}

function closeStream() {
  if (es) {
    es.close();
    es = null;
  }
}

function scheduleRestart() {
  closeStream();
  clearTimeout(retryTimer);
  if (retries >= MAX_RETRIES) {
    setState("lost");
    return;
  }
  setState("reconnecting");
  retryTimer = setTimeout(restart, reconnectDelay(retries));
  retries += 1;
}

async function restart() {
  clearTimeout(retryTimer);
  if (document.hidden) return;
  try {
    await api.startTwin(jobId);
    if (document.hidden) return; // tab hidden while the request ran: reconnect when it shows
    setMessage(msg, "");
    connect();
  } catch (err) {
    if (RETRYABLE.has(err.status)) {
      setMessage(msg, err.message, "warn");
      scheduleRestart();
    } else {
      setState("stopped");
      setMessage(msg, err.message, "error");
    }
  }
}

// --- render loop ----------------------------------------------------------------------------------

function frame(now) {
  rafId = requestAnimationFrame(frame);
  const dt = lastFrame ? Math.min(0.1, (now - lastFrame) / 1000) : 0;
  lastFrame = now;
  visuals.animate(dt);
  // Canvas only: labels sit on fixed objects, so their layer is redrawn on camera moves and
  // resizes (stage.render via the controls / resize observer), not on every frame.
  stage.renderer.render(stage.scene, stage.camera);
  frames += 1;
}

function startLoop() {
  if (!rafId) {
    lastFrame = 0;
    rafId = requestAnimationFrame(frame);
  }
}

function stopLoop() {
  cancelAnimationFrame(rafId);
  rafId = 0;
}

function onVisibility() {
  if (document.hidden) {
    closeStream();
    clearTimeout(retryTimer);
    stopLoop();
    setState("paused");
  } else {
    startLoop();
    retries = 0;
    restart();
  }
}

// --- scene setup ----------------------------------------------------------------------------------

function applyTheme() {
  if (grid) grid.material.color.set(cssToken("--accent"));
  if (visuals) visuals.retheme();
}

function fit() {
  applyView(stage.camera, stage.controls, fitView(stage.camera, new THREE.Box3().setFromObject(model)));
  stage.render();
}

function initStage() {
  stage = createStage(view, { alpha: true, maxPixelRatio: 1.5 }); // integrated GPUs: keep fill rate low
  labelRenderer = createLabelLayer(stage);
  document.addEventListener("themechange", applyTheme);
}

// Read-only hook for the visible browser demo (tests/ui/demo_twin_stream.py).
window.pidTwin = {
  get state() {
    return state;
  },
  get frames() {
    return frames;
  },
  get t() {
    return lastSnap ? lastSnap.t_s : null;
  },
  labelText: (tag) => (visuals ? visuals.labelText(tag) : null),
  stats: () => (visuals ? visuals.stats() : null),
  tags: () => (summary ? summary.bindings.map((b) => b.tag || b.key) : []),
  screenPoint(tag) {
    const node = nodes.find((n) => n.userData.tag === tag);
    return node && stage ? screenPoint(stage, node) : null;
  },
};

async function resolveIds() {
  const demo = params.get("demo");
  if (!jobId && demo && DEMOS.has(demo)) {
    const found = await api.getDemo(demo);
    projectId = found.project_id;
    jobId = found.job_id;
  }
}

async function load() {
  try {
    await resolveIds();
  } catch (err) {
    setMessage(msg, `Demo not available: ${err.message}`, "error");
    setState("stopped");
    return;
  }
  if (!isUuid(jobId)) {
    setMessage(msg, "This link has no valid job id.", "error");
    setState("stopped");
    return;
  }
  $("back-link").href = `viewer.html?${isUuid(projectId) ? `id=${encodeURIComponent(projectId)}&` : ""}job=${encodeURIComponent(jobId)}`;

  let spec;
  try {
    const job = await api.getJob(jobId);
    if (job.state !== "built") {
      setMessage(msg, `No 3D model yet (job state: ${job.state.replace("_", " ")}).`, "info");
      setState("stopped");
      return;
    }
    [spec, summary] = await Promise.all([api.getScene(jobId), api.startTwin(jobId)]);
  } catch (err) {
    setMessage(msg, err.message, "error");
    setState("stopped");
    return;
  }
  items = indexScene(spec);

  try {
    initStage();
  } catch {
    setMessage(msg, "3D view needs WebGL, which this browser could not start.", "error");
    setState("stopped");
    return;
  }
  setMessage(msg, "Loading model…", "info");
  try {
    ({ model, nodes } = await loadModel(modelUrl(jobId)));
  } catch {
    setMessage(msg, "Could not load the 3D model.", "error");
    setState("stopped");
    return;
  }
  if (new THREE.Box3().setFromObject(model).isEmpty()) {
    setMessage(msg, "The 3D model is empty (no items were built).", "info");
    setState("stopped");
    return;
  }
  stage.scene.add(model);
  grid = addThemedGrid(stage, model);
  visuals = createTwinVisuals({ stage, nodes, items, summary });
  enablePicking(stage, model, select);
  setMessage(msg, "");

  const sheet = [spec.meta.drawing_no, spec.meta.sheet_title].filter(Boolean).join(" · ");
  $("twin-meta").textContent = `${summary.bindings.length} live tags${sheet ? ` · ${sheet}` : ""}`;
  const notBound = summary.unbound.length + visuals.unanchored.length;
  if (notBound) {
    const unbound = $("twin-unbound");
    unbound.textContent = `${summary.unbound.length} instrument(s) not simulated (e.g. analysers, gauges)`
      + (visuals.unanchored.length ? `; ${visuals.unanchored.length} tag(s) without a 3D object.` : ".");
    unbound.hidden = false;
  }

  $("show-values").addEventListener("change", (e) => {
    labelRenderer.domElement.hidden = !e.target.checked;
  });
  $("show-flow").addEventListener("change", (e) => visuals.setFlowVisible(e.target.checked));
  $("fit-view").addEventListener("click", fit);
  restartButton.addEventListener("click", () => {
    retries = 0;
    restart();
  });
  document.addEventListener("visibilitychange", onVisibility);
  window.addEventListener("pagehide", closeStream); // closing the tab frees the stream at once

  fit();
  startLoop();
  connect();
  view.dataset.ready = "true";
}

enableRipples(document, "button:not(.list-button):not(.theme-toggle), .button-link");
showApiStatus();
load();
