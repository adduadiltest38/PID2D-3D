// Project page: documents + their jobs. Run / retry / re-run go to the background worker;
// polls every 3 s while any job is queued or running.
import { api, isActive, showApiStatus } from "./api.js";
import { el, formatDate, formatSize, isUuid, setMessage } from "./dom.js";
import { enableRipples } from "./motion.js";

const POLL_MS = 3000;
const KNOWN_STATES = new Set([
  "uploaded", "ingested", "extracted", "validated", "review",
  "approved", "laid_out", "built", "failed",
]);

const $ = (id) => document.getElementById(id);
const title = $("project-title");
const meta = $("project-meta");
const pageMsg = $("page-msg");
const docsMsg = $("docs-msg");
const docList = $("doc-list");
const pollStatus = $("poll-status");

const projectId = new URLSearchParams(window.location.search).get("id");
const jobsByDoc = new Map(); // document id -> job list (newest first)
const jobSlots = new Map(); // document id -> container element for its jobs
let pollTimer = null;
let polling = false; // a poll request is in flight

function stateBadge(state) {
  const known = KNOWN_STATES.has(state);
  return el("span", {
    class: known ? `badge badge-${state}` : "badge",
    text: known ? state.replace("_", " ") : "unknown",
  });
}

// Jobs whose graph can be opened in the review panel (graph-review.js).
const REVIEWABLE = new Set(["review", "approved", "laid_out", "built"]);

function progressCell(job) {
  const td = el("td", { class: "progress-cell", attrs: { "data-label": "Progress" } });
  if (!job.message && !job.progress) {
    td.textContent = "—";
    return td;
  }
  const bar = el("progress", { attrs: { max: "100", value: String(job.progress), "aria-label": "Pipeline progress" } });
  const text = job.message ? `${job.progress}% · ${job.message}` : `${job.progress}%`;
  td.append(bar, el("span", { class: "small", text }));
  return td;
}

function errorText(job) {
  if (!job.error) return "—";
  return job.error_id ? `${job.error} (error id ${job.error_id})` : job.error;
}

const EARLY_STEPS = new Set(["ingest", "extract", "validate"]); // re-run from these drops review edits

function runCell(job) {
  const td = el("td", { class: "run-cell", attrs: { "data-label": "Run" } });
  if (isActive(job)) {
    td.textContent = job.run_status === "queued" ? "Queued…" : "Running…";
    return td;
  }
  if (job.next_step) {
    const label = job.state === "failed" ? `Retry ${job.next_step}` : "Run";
    const button = el("button", { class: "secondary", text: label, attrs: { type: "button" } });
    button.addEventListener("click", () => queueRun(job, null, button));
    td.append(button);
  }
  const steps = job.rerun_steps.filter((s) => s !== job.next_step);
  if (steps.length) {
    const select = el("select", { class: "inline-select", attrs: { "aria-label": "Re-run from step" } },
      steps.map((s) => el("option", { text: s, attrs: { value: s } })));
    select.value = steps[steps.length - 1]; // latest step = least work redone
    const button = el("button", { class: "secondary", text: "Re-run", attrs: { type: "button" } });
    button.addEventListener("click", () => {
      const lost = EARLY_STEPS.has(select.value) && job.state !== "failed" ? " Review edits are lost." : "";
      if (!window.confirm(`Re-run from ${select.value}? Its output and every later one is replaced.${lost}`)) return;
      queueRun(job, select.value, button);
    });
    td.append(el("span", { class: "rerun" }, [select, button]));
  }
  if (!td.childNodes.length) td.textContent = "—";
  return td;
}

async function queueRun(job, fromStep, button) {
  button.disabled = true;
  try {
    await (fromStep ? api.rerunJob(job.id, fromStep) : api.runJob(job.id));
    setMessage(docsMsg, "");
  } catch (err) {
    setMessage(docsMsg, err.message, "error");
  }
  try {
    await refreshJobs([job.document_id]);
  } catch (err) {
    setMessage(docsMsg, err.message, "error");
  }
  schedulePoll();
}

function reviewCell(job) {
  if (!REVIEWABLE.has(job.state)) return el("td", { text: "—", attrs: { "data-label": "Graph" } });
  const href = `project.html?id=${encodeURIComponent(projectId)}&job=${encodeURIComponent(job.id)}`;
  const text = job.state === "review" ? "Review graph" : "View graph";
  return el("td", { attrs: { "data-label": "Graph" } }, [el("a", { text, attrs: { href, class: "review-link" } })]);
}

function modelCell(job) {
  if (job.state !== "built") return el("td", { text: "—", attrs: { "data-label": "3D" } });
  const href = `viewer.html?id=${encodeURIComponent(projectId)}&job=${encodeURIComponent(job.id)}`;
  return el("td", { attrs: { "data-label": "3D" } }, [el("a", { text: "View 3D", attrs: { href, class: "model-link" } })]);
}

function renderJobs(docId) {
  const slot = jobSlots.get(docId);
  const jobs = jobsByDoc.get(docId) || [];
  slot.replaceChildren();

  if (!jobs.length) {
    const button = el("button", { class: "secondary", text: "Start job", attrs: { type: "button" } });
    button.addEventListener("click", () => startJob(docId, button));
    slot.append(el("p", { class: "muted", text: "No job yet." }), button);
    return;
  }

  const rows = jobs.map((job) => {
    const cells = [
      el("td", { attrs: { "data-label": "State" } }, [stateBadge(job.state)]),
      el("td", { text: formatDate(job.created_at), attrs: { "data-label": "Created" } }),
      el("td", { text: formatDate(job.updated_at), attrs: { "data-label": "Updated" } }),
      progressCell(job),
      el("td", { class: "error-text", text: errorText(job), attrs: { "data-label": "Error" } }),
      runCell(job),
      reviewCell(job),
      modelCell(job),
    ];
    return el("tr", { attrs: { "data-job-id": job.id } }, cells);
  });
  const head = el("tr", {}, ["State", "Created", "Updated", "Progress", "Error", "Run", "Graph", "3D"].map((h) => el("th", { text: h })));
  slot.append(el("table", { class: "jobs" }, [el("thead", {}, [head]), el("tbody", {}, rows)]));
}

function renderDocument(doc) {
  const kind = doc.mime === "application/pdf" ? "PDF" : doc.mime.replace("image/", "").toUpperCase();
  const pages = `${doc.pages} page${doc.pages === 1 ? "" : "s"}`;
  const slot = el("div", { class: "doc-jobs" });
  jobSlots.set(doc.id, slot);
  return el("li", { class: "doc", attrs: { "data-doc-id": doc.id } }, [
    el("h3", { class: "doc-name", text: doc.orig_name }),
    el("p", {
      class: "muted",
      text: `${kind} · ${formatSize(doc.size)} · ${pages} · uploaded ${formatDate(doc.created_at)}`,
    }),
    slot,
  ]);
}

const activeDocs = () =>
  [...jobsByDoc].filter(([, jobs]) => jobs.some(isActive)).map(([id]) => id);

async function refreshJobs(docIds) {
  const lists = await Promise.all(docIds.map((id) => api.listJobs(id)));
  docIds.forEach((id, i) => {
    jobsByDoc.set(id, lists[i]);
    renderJobs(id);
  });
}

function schedulePoll() {
  clearTimeout(pollTimer);
  pollTimer = null;
  if (!activeDocs().length) {
    pollStatus.textContent = jobsByDoc.size ? "No job running." : "";
    return;
  }
  pollStatus.textContent = `Auto-refresh every ${POLL_MS / 1000} s`;
  pollTimer = setTimeout(poll, POLL_MS);
}

async function poll() {
  pollTimer = null;
  if (polling || document.hidden) return; // hidden: resumed by the visibilitychange listener
  polling = true;
  try {
    await refreshJobs(activeDocs());
    setMessage(docsMsg, "");
  } catch (err) {
    setMessage(docsMsg, `${err.message} Retrying…`, "error");
  } finally {
    polling = false;
  }
  schedulePoll();
}

async function startJob(docId, button) {
  button.disabled = true;
  try {
    const job = await api.createJob(docId);
    await api.runJob(job.id);
    await refreshJobs([docId]);
    setMessage(docsMsg, "");
    schedulePoll();
  } catch (err) {
    setMessage(docsMsg, err.message, "error");
    button.disabled = false;
  }
}

async function load() {
  if (!isUuid(projectId)) {
    title.textContent = "Project not found";
    setMessage(pageMsg, "This link has no valid project id.", "error");
    return;
  }
  let project;
  try {
    project = await api.getProject(projectId);
  } catch (err) {
    title.textContent = err.status === 404 ? "Project not found" : "Could not load project";
    setMessage(pageMsg, err.message, "error");
    return;
  }

  document.title = `${project.name} · PID_3D`;
  title.textContent = project.name;
  meta.textContent = `Created ${formatDate(project.created_at)}`;

  if (!project.documents.length) {
    setMessage(docsMsg, "No documents yet. Upload one from the home page.", "info");
    return;
  }
  docList.replaceChildren(...project.documents.map(renderDocument));
  try {
    await refreshJobs(project.documents.map((d) => d.id));
  } catch (err) {
    setMessage(docsMsg, `${err.message} Reload the page to retry.`, "error");
  }
  schedulePoll();
}

// graph-review.js approved + queued the job shown in the review panel.
document.addEventListener("jobs-changed", async () => {
  try {
    await refreshJobs([...jobsByDoc.keys()]);
  } catch (err) {
    setMessage(docsMsg, err.message, "error");
  }
  schedulePoll();
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && pollTimer === null && !polling && activeDocs().length) poll();
});

enableRipples(document, "button:not(.list-button):not(.theme-toggle)");
showApiStatus();
load();
