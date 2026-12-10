// 3D viewer: loads the job's model.glb (three.js via the importmap in viewer.html) + scene.json for the
// details panel. Stage, fit, picking and the details rows are shared with the home reveal (three-common.js).
import { animationButton } from "./animation-download.js";
import { api, modelUrl, showApiStatus, twinPageUrl } from "./api.js";
import { el, isUuid, setMessage } from "./dom.js";
import { attachLabel, createLabelLayer } from "./labels3d.js";
import { enableRipples, toast } from "./motion.js";
import {
  THREE, addThemedGrid, applyView, createHighlight, createStage, cssToken, enablePicking, fitView, indexScene, loadModel,
  screenPoint, showDetails, visibleInScene,
} from "./three-common.js";

const LABEL_KINDS = new Set(["equipment", "valve", "instrument", "connector", "other"]);

const $ = (id) => document.getElementById(id);
const view = $("model-view");
const msg = $("model-msg");
const details = $("model-details");
const download = $("download-model");
const toggles = { pipes: $("show-pipes"), instruments: $("show-instruments"), labels: $("show-labels") };

const params = new URLSearchParams(window.location.search);
const projectId = params.get("id");
const jobId = params.get("job");

let stage, labelRenderer, model, grid, items;
let nodes = []; // glb objects that carry a scene item id
const highlight = createHighlight();

function render() {
  if (stage) stage.render();
}

function select(node) {
  highlight.set(node);
  showDetails(details, items, node);
  render();
}

// --- scene setup ---------------------------------------------------------------------------------

// The canvas is transparent (the view's CSS background shows through); only the grid follows the theme.
function applyTheme() {
  if (grid) grid.material.color.set(cssToken("--accent"));
  render();
}

function fit() {
  applyView(stage.camera, stage.controls, fitView(stage.camera, new THREE.Box3().setFromObject(model)));
  render();
}

function addLabels() {
  for (const node of nodes) {
    const { kind, tag } = node.userData;
    if (tag && LABEL_KINDS.has(kind)) attachLabel(node, el("div", { class: `label3d ${kind}`, text: tag }));
  }
}

function applyToggles() {
  for (const node of nodes) {
    const kind = node.userData.kind;
    if (kind === "pipe") node.visible = toggles.pipes.checked;
    if (kind === "instrument") node.visible = toggles.instruments.checked;
  }
  labelRenderer.domElement.hidden = !toggles.labels.checked;
  if (highlight.node && !visibleInScene(highlight.node)) select(null);
  render();
}

function initStage() {
  stage = createStage(view, { alpha: true });
  labelRenderer = createLabelLayer(stage);
  document.addEventListener("themechange", applyTheme);
  applyTheme();
}

// Read-only hook for the visible browser demo (tests/ui/demo_s10.py): page xy of an object's centre.
window.pidViewer = {
  screenPoint(tag) {
    const node = nodes.find((n) => n.userData.tag === tag);
    return node ? screenPoint(stage, node) : null;
  },
};

// --- load ----------------------------------------------------------------------------------------

async function load() {
  if (isUuid(projectId)) $("back-link").href = `project.html?id=${encodeURIComponent(projectId)}`;
  if (!isUuid(jobId)) {
    setMessage(msg, "This link has no valid job id.", "error");
    return;
  }

  let spec;
  try {
    const job = await api.getJob(jobId);
    if (job.state !== "built") {
      setMessage(msg, `No 3D model yet (job state: ${job.state.replace("_", " ")}).`, "info");
      return;
    }
    spec = await api.getScene(jobId);
  } catch (err) {
    setMessage(msg, err.message, "error");
    return;
  }
  items = indexScene(spec);
  const sheet = [spec.meta.drawing_no, spec.meta.sheet_title].filter(Boolean).join(" · ");

  try {
    initStage();
  } catch {
    setMessage(msg, "3D view needs WebGL, which this browser could not start.", "error");
    return;
  }

  setMessage(msg, "Loading model…", "info");
  try {
    ({ model, nodes } = await loadModel(modelUrl(jobId)));
  } catch {
    setMessage(msg, "Could not load the 3D model.", "error");
    return;
  }
  if (new THREE.Box3().setFromObject(model).isEmpty()) { // no geometry: fit() would give NaN
    setMessage(msg, "The 3D model is empty (no items were built).", "info");
    return;
  }
  stage.scene.add(model);
  grid = addThemedGrid(stage, model);
  addLabels();
  enablePicking(stage, model, select);

  $("model-meta").textContent = `${nodes.length} objects${sheet ? ` · ${sheet}` : ""}`;
  download.href = modelUrl(jobId);
  download.hidden = false;
  download.addEventListener("click", () => toast("The .glb model is on its way to your downloads.", { kind: "ok", title: "Download started" }));
  const twinLink = el("a", {
    class: "button-link", text: "Open live twin",
    attrs: { id: "open-twin", href: twinPageUrl(isUuid(projectId) ? projectId : null, jobId) },
  });
  download.after(animationButton(jobId, "secondary"), twinLink);
  setMessage(msg, "");

  for (const box of Object.values(toggles)) box.addEventListener("change", applyToggles);
  $("fit-view").addEventListener("click", fit);
  fit();
  view.dataset.ready = "true";
}

enableRipples(document, "button:not(.list-button):not(.theme-toggle), .button-link");
showApiStatus();
load();
