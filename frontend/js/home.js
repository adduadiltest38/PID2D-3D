// Home: hero video, drop box, then the drop-and-go run with the live extraction view and, once the
// job is built, the live 3D reveal of the user's drawing (reveal.js) in place of that view.
// URL `/?job=J&p=P&auto=1` resumes a run after a reload; auto=1 = started here, so it may auto-approve.
// URL `/?demo=sample01` replays the pre-built demo job (tools/seed_demo.py): no upload, no LLM calls.
import { animationButton } from "./animation-download.js";
import { api, isActive, modelUrl, pageImageUrl, precheckFile, showApiStatus, twinPageUrl } from "./api.js";
import { el, isUuid, setMessage } from "./dom.js";
import { createExtractView } from "./extract-view.js";
import { enableRipples, fadeUp, glow, lockIn, reducedMotion, tick, toast } from "./motion.js";
import { JobTracker, startPipeline } from "./pipeline-client.js";

const STAGES = [
  { step: null, label: "Upload" },
  { step: "ingest", label: "Read drawing" },
  { step: "extract", label: "Find symbols" },
  { step: "validate", label: "Check" },
  { step: "layout", label: "Layout" },
  { step: "build", label: "Build 3D" },
];
// Stages done once the job is in a state. Check stays active through review until approved.
const DONE = { uploaded: 1, ingested: 2, extracted: 3, validated: 3, review: 3, approved: 4, laid_out: 5, built: 6 };
// What the extraction view can show: 1 = page image, 2 = symbols, 3 = symbols after checks + issues.
const VIEW_LEVEL = { uploaded: 0, ingested: 1, extracted: 2, validated: 3, review: 3, approved: 3, laid_out: 3, built: 3 };
const FAILED_VIEW_LEVEL = { ingest: 0, extract: 1, validate: 2, layout: 3, build: 3 };
// What to do about the job errors a person can fix (exact server messages). Others: Retry only.
const FAIL_HINTS = {
  "3D builder not available.": [
    "Blender is not set up",
    "Set BLENDER_PATH in backend/.env to blender.exe, restart the server, then Retry.",
  ],
  "Extraction stopped: job token budget used up.": [
    "Token budget used up",
    "Raise JOB_TOKEN_BUDGET in backend/.env, restart the server, then Retry. Calls already made are cached and free.",
  ],
  "Extraction failed: LLM is not configured.": [
    "AI model not configured",
    "Set OPENROUTER_API_KEY and the model names in backend/.env, restart the server, then Retry.",
  ],
  "Extraction failed: LLM service unavailable.": [
    "AI service unreachable",
    "OpenRouter or the network is down. Retry later, or open the pre-built demo (/?demo=sample01).",
  ],
};

const $ = (id) => document.getElementById(id);
const video = $("hero-video");
const dropPanel = $("drop-panel");
const dropzone = $("dropzone");
const fileInput = $("file-input");
const dropMsg = $("drop-msg");
const proc = $("proc");
const procTitle = $("proc-title");
const rail = $("rail");
const status = $("proc-status");
const procNotice = $("proc-notice");
const dropNotice = $("drop-notice");
const actions = $("proc-actions");
const view = createExtractView($("xview"));
const revealRoot = $("reveal");

const railSteps = STAGES.map((s) => el("li", { class: "rail-step", text: s.label, attrs: { "data-state": "todo" } }));
rail.append(...railSteps);

let run = null; // the run on screen: { projectId, jobId, auto, pages, tracker, shown, chain, reveal }

const stageIndex = (step) => STAGES.findIndex((s) => s.step === step);
const viewerUrl = (r) => `viewer.html?id=${encodeURIComponent(r.projectId)}&job=${encodeURIComponent(r.jobId)}`;
const reviewUrl = (r) => `project.html?id=${encodeURIComponent(r.projectId)}&job=${encodeURIComponent(r.jobId)}`;

// --- hero video ----------------------------------------------------------------------

function playVideo() {
  if (reducedMotion() || document.hidden) return; // reduced motion: the poster stays
  if (!proc.hidden) return; // a run owns the page (the hero is hidden; the 3D reveal needs the GPU)
  video.play().catch(() => {}); // autoplay refused: the poster stays
}

document.addEventListener("visibilitychange", () => (document.hidden ? video.pause() : playVideo()));

// --- stage rail + status ---------------------------------------------------------------

// done = stages finished, current = index of the highlighted stage (-1: none), mark = its data-state.
function renderRail({ done, current, mark }) {
  railSteps.forEach((li, i) => {
    const state = i < done ? "done" : i === current ? mark : "todo";
    if (li.dataset.state === state) return;
    li.dataset.state = state;
    if (state === "done") tick(li);
  });
}

function railFor(job) {
  if (job.state === "failed") {
    const i = Math.max(stageIndex(job.next_step), 0);
    return { done: i, current: i, mark: "failed" };
  }
  if (isActive(job) && stageIndex(job.step) >= 0) {
    const i = stageIndex(job.step);
    return { done: i, current: i, mark: "active" };
  }
  const done = DONE[job.state] ?? 0;
  return { done, current: done < STAGES.length ? done : -1, mark: "active" };
}

// Only changed text is written, so the role="status" line is announced once per change.
function say(text, kind = "info") {
  if (status.textContent === text && !status.hidden) return;
  setMessage(status, text, kind);
}

function statusFor(job) {
  const { current } = railFor(job);
  const stage = STAGES[current];
  if (job.message && isActive(job)) return `${stage ? stage.label : "Working"}: ${job.message}`;
  if (job.state === "review") return "Check: approving the graph…";
  return stage ? `${stage.label}…` : "Working…";
}

function setActions(...nodes) {
  actions.replaceChildren(...nodes);
}

// Styled empty / error state in `box`: a title, one line of what to do, optional buttons. null clears it.
function setNotice(box, notice) {
  if (!notice) {
    box.replaceChildren();
    box.hidden = true;
    return;
  }
  const { title, text, kind = "warn", buttons = [] } = notice;
  const body = [el("strong", { text: title }), el("p", { text })];
  if (buttons.length) body.push(el("div", { class: "hstack notice-actions" }, buttons));
  box.replaceChildren(el("div", { class: `notice notice-${kind}` }, body));
  box.hidden = false;
  fadeUp(box.firstChild, { y: 8, duration: 0.3 });
}

// --- extraction view -------------------------------------------------------------------

function viewLevel(job) {
  if (job.state === "failed") return FAILED_VIEW_LEVEL[job.next_step] ?? 0;
  return VIEW_LEVEL[job.state] ?? 0;
}

// Load whatever the job has reached and the view does not show yet. Calls are chained per run, so
// at most one load is in flight; a failed load is tried again on the next poll.
function syncView(r, job) {
  const level = viewLevel(job);
  r.chain = r.chain.then(async () => {
    if (run !== r || level <= r.shown) return;
    try {
      if (r.shown < 1) {
        if (!(await view.showPage(pageImageUrl(r.jobId, 1), r.pages))) return;
        r.shown = 1;
      }
      if (level >= 2 && r.shown < level) {
        const [graph, report] = await Promise.all([
          api.getGraph(r.jobId),
          level >= 3 ? api.getIssues(r.jobId) : null,
        ]);
        if (run !== r) return;
        if (!(await view.showGraph(graph)) || run !== r) return;
        if (report) await view.showIssues(report);
        r.shown = level;
      }
    } catch {
      // The view is decoration; the job status line carries any real problem.
    }
  });
}

// --- run lifecycle ---------------------------------------------------------------------

function showProcessing(name) {
  procTitle.textContent = name ? `Working on ${name}` : "Working on your drawing";
  dropPanel.hidden = true;
  proc.hidden = false;
  video.pause();
  window.scrollTo(0, 0);
  fadeUp(proc);
}

function track(r) {
  r.tracker = new JobTracker(r.jobId, {
    auto: r.auto,
    onJob(job) {
      if (run !== r) return;
      renderRail(railFor(job));
      say(statusFor(job));
      syncView(r, job);
    },
    onOutcome(outcome) {
      if (run !== r) return;
      showOutcome(r, outcome);
    },
    onError(err) {
      if (run === r) say(`${err.message} Retrying…`, "error");
    },
  });
  r.tracker.start();
}

function showOutcome(r, { kind, job, message }) {
  if (kind === "built") {
    renderRail({ done: STAGES.length, current: -1, mark: "active" });
    say("Done: your 3D model is ready.", "ok");
    showBuilt(r);
  } else if (kind === "failed") {
    const id = job.error_id ? ` (error id ${job.error_id})` : "";
    say(`Failed: ${job.error || "the pipeline stopped."}${id}`, "error");
    const hint = FAIL_HINTS[job.error];
    if (hint) setNotice(procNotice, { title: hint[0], text: hint[1], kind: "err" });
    const retry = el("button", { class: "btn btn-glow", text: "Retry", attrs: { type: "button" } });
    retry.addEventListener("click", async () => {
      retry.disabled = true;
      try {
        await r.tracker.retry();
        setActions();
        setNotice(procNotice, null);
        say("Retrying…");
      } catch (err) {
        say(err.message, "error");
        retry.disabled = false;
      }
    });
    setActions(retry);
  } else if (kind === "needs-review" || kind === "waiting-review") {
    renderRail({ done: DONE.review, current: DONE.review, mark: "blocked" });
    say(kind === "needs-review" ? `Needs review: ${message}` : "Waiting for review.", "warn");
    setActions(el("a", { class: "btn btn-glow", text: "Open review", attrs: { href: reviewUrl(r) } }));
  } else {
    say(message || "Job not found.", "error");
    setActions(button("Drop a drawing", "btn btn-glow", reset));
  }
}

// --- 3D reveal -------------------------------------------------------------------------

function button(text, cls = "btn", onClick = null) {
  const node = el("button", { class: cls, text, attrs: { type: "button" } });
  if (onClick) node.addEventListener("click", onClick);
  return node;
}

function downloadLink(r) {
  const link = el("a", { class: "btn", text: "Download .glb", attrs: { href: modelUrl(r.jobId), download: "" } });
  link.addEventListener("click", () => toast("The .glb model is on its way to your downloads.", { kind: "ok", title: "Download started" }));
  return link;
}

// Controls bar for a built job, then the reveal of the user's drawing in place of the 2D view.
function showBuilt(r) {
  const replay = button("Replay");
  const skip = button("Skip");
  replay.disabled = true;
  skip.disabled = true;
  const links = [
    downloadLink(r),
    animationButton(r.jobId),
    el("a", { class: "btn btn-glow", text: "Open full viewer", attrs: { href: viewerUrl(r) } }),
    el("a", { class: "btn", text: "Open live twin", attrs: { href: twinPageUrl(r.projectId, r.jobId) } }),
    el("a", { class: "btn", text: "Review graph", attrs: { href: reviewUrl(r) } }),
  ];
  setActions(replay, skip, ...links);
  fadeUp([...actions.children], { stagger: 0.05 });
  startReveal(r, replay, skip);
}

// three.js (~2 MB) is imported only here, so a plain visit to the home page never loads it.
async function startReveal(r, replay, skip) {
  if (r.reveal) return;
  r.reveal = "loading";
  let reveal;
  try {
    const { createReveal } = await import("./reveal.js");
    if (run !== r) return;
    reveal = await createReveal(revealRoot, {
      jobId: r.jobId,
      onState(state) {
        skip.disabled = state !== "playing";
      },
    });
  } catch {
    if (run !== r) return;
    r.reveal = null;
    replay.remove();
    skip.remove();
    say("Done: your 3D model is ready. (The 3D preview could not start here; open the full viewer.)", "ok");
    return;
  }
  if (run !== r) {
    reveal.dispose(); // "Drop another" pressed while it loaded
    return;
  }
  r.reveal = reveal;
  video.pause();
  proc.classList.add("is-reveal");
  revealRoot.hidden = false;
  replay.disabled = false;
  replay.addEventListener("click", () => reveal.play());
  skip.addEventListener("click", () => reveal.skip());
  reveal.play();
}

function closeReveal(r) {
  if (r && r.reveal && typeof r.reveal === "object") r.reveal.dispose();
  if (r) r.reveal = null;
  proc.classList.remove("is-reveal");
  revealRoot.hidden = true;
}

async function begin(file) {
  const r = { projectId: null, jobId: null, auto: true, pages: 1, tracker: null, shown: 0, chain: Promise.resolve() };
  run = r;
  showProcessing(file.name);
  renderRail({ done: 0, current: 0, mark: "active" });
  say(`Uploading ${file.name}…`);
  setActions();
  try {
    const { project, doc, job } = await startPipeline(file);
    if (run !== r) return; // "Drop another" pressed meanwhile
    Object.assign(r, { projectId: project.id, jobId: job.id, pages: doc.pages });
    window.history.replaceState(null, "", `/?job=${encodeURIComponent(job.id)}&p=${encodeURIComponent(project.id)}&auto=1`);
    track(r);
  } catch (err) {
    if (run !== r) return;
    renderRail({ done: 0, current: 0, mark: "failed" });
    say(err.message, "error");
    if (err.status === 0) {
      setNotice(procNotice, { title: "Server unreachable", text: "Start it with python run.py, then drop the file again.", kind: "err" });
    } else {
      setNotice(procNotice, { title: "Upload refused", text: "Nothing was processed. Check the file and try another one." });
    }
    setActions(button("Try another file", "btn btn-glow", reset));
  }
}

// demo = the pre-built demo job: its title says so and it never auto-approves.
async function resume(jobId, projectId, auto, demo = false) {
  const r = { projectId, jobId, auto, pages: 1, tracker: null, shown: 0, chain: Promise.resolve() };
  run = r;
  showProcessing("");
  if (demo) procTitle.textContent = "Demo: sample sheet 01";
  say("Loading…");
  try {
    const project = await api.getProject(projectId);
    if (run !== r) return;
    const job = await api.getJob(jobId);
    const doc = project.documents.find((d) => d.id === job.document_id);
    if (doc) {
      r.pages = doc.pages;
      procTitle.textContent = demo ? `Demo: ${doc.orig_name}` : `Working on ${doc.orig_name}`;
    }
  } catch {
    // Name and page count are cosmetic; the tracker reports a missing job.
  }
  if (run === r) track(r);
}

async function startDemo(name) {
  try {
    const { project_id: projectId, job_id: jobId } = await api.getDemo(name);
    resume(jobId, projectId, false, true);
    toast("Pre-built model of sample sheet 01: no upload, no AI calls.", { title: "Demo mode" });
  } catch (err) {
    window.history.replaceState(null, "", "/");
    setNotice(dropNotice, { title: "Demo not available", text: err.message, kind: "info" });
  }
}

function reset() {
  if (run && run.tracker) run.tracker.stop();
  closeReveal(run);
  run = null;
  view.reset();
  setActions();
  setMessage(status, "");
  setNotice(procNotice, null);
  renderRail({ done: 0, current: -1, mark: "active" });
  proc.hidden = true;
  dropPanel.hidden = false;
  setMessage(dropMsg, "");
  if (!apiDown) setNotice(dropNotice, null);
  window.history.replaceState(null, "", "/");
  fadeUp(dropPanel);
  playVideo();
}

// --- drop box --------------------------------------------------------------------------

let locking = false; // a file is being locked in (<= 0.4 s); ignore a second one meanwhile
let apiDown = false;

function chooseFile(file) {
  setMessage(dropMsg, "");
  if (!file || locking) return;
  const problem = precheckFile(file);
  if (problem) {
    setMessage(dropMsg, problem, "error");
    return;
  }
  locking = true;
  lockIn(dropzone, () => {
    locking = false;
    begin(file);
  });
}

// Server down: the drop box takes no files and says how to fix it; "Check again" re-tests.
// Focus follows the user's "Check again": onto the new button, or the file input once the server is back.
async function checkApi() {
  const hadFocus = dropNotice.contains(document.activeElement);
  const ok = await showApiStatus();
  apiDown = !ok;
  dropzone.classList.toggle("is-disabled", apiDown);
  fileInput.disabled = apiDown;
  if (apiDown) {
    const again = button("Check again", "btn btn-sm", checkApi);
    setNotice(dropNotice, { title: "Server unreachable", text: "Start it with python run.py, then check again.", kind: "err", buttons: [again] });
    if (hadFocus) again.focus();
  } else if (dropNotice.querySelector(".notice-err")) {
    setNotice(dropNotice, null);
    if (hadFocus) fileInput.focus();
  }
  return ok;
}

fileInput.addEventListener("change", () => {
  const file = fileInput.files[0];
  fileInput.value = ""; // so picking the same file again still fires "change"
  chooseFile(file);
});

function setOver(on) {
  if (locking || dropzone.classList.contains("is-over") === on) return;
  dropzone.classList.toggle("is-over", on);
  glow(dropzone, on);
}

for (const type of ["dragenter", "dragover"]) {
  dropzone.addEventListener(type, (event) => {
    event.preventDefault();
    setOver(true);
  });
}
dropzone.addEventListener("dragleave", (event) => {
  if (!dropzone.contains(event.relatedTarget)) setOver(false); // not when moving onto a child
});
dropzone.addEventListener("pointerenter", () => locking || glow(dropzone, true));
dropzone.addEventListener("pointerleave", () => locking || glow(dropzone, false));
dropzone.addEventListener("drop", (event) => {
  event.preventDefault();
  setOver(false);
  const files = event.dataTransfer && event.dataTransfer.files;
  if (files && files.length > 1) {
    setMessage(dropMsg, "Drop one file at a time.", "error");
    return;
  }
  chooseFile(files && files[0]);
});
// A file dropped next to the box must not make the browser navigate to it.
for (const type of ["dragover", "drop"]) window.addEventListener(type, (event) => event.preventDefault());

$("drop-another").addEventListener("click", reset);

// --- start -----------------------------------------------------------------------------

const params = new URLSearchParams(window.location.search);
const jobParam = params.get("job");
const projectParam = params.get("p");
const demoParam = params.get("demo");

enableRipples();
playVideo();
checkApi();
if (isUuid(jobParam) && isUuid(projectParam)) {
  resume(jobParam, projectParam, params.get("auto") === "1");
} else if (demoParam) {
  startDemo(demoParam);
} else if (jobParam || projectParam) {
  window.history.replaceState(null, "", "/");
}
