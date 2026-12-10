// Drop-and-go driver for the home page: create project -> upload -> job, then a tracker polls the job
// and pushes it on (run, auto-approve at review) until it is built, failed or needs a human review.
import { api, isActive } from "./api.js";

export const POLL_MS = 3000;

// Project name = file name without its extension (server cap 200 chars).
function projectName(fileName) {
  const dot = fileName.lastIndexOf(".");
  const stem = (dot > 0 ? fileName.slice(0, dot) : fileName).trim();
  return (stem || "Untitled").slice(0, 200);
}

// The tracker's first poll starts the run, so a reload before it still resumes the same way.
export async function startPipeline(file) {
  const project = await api.createProject(projectName(file.name));
  const doc = await api.uploadDocument(project.id, file);
  const job = await api.createJob(doc.id);
  return { project, doc, job };
}

// Polls one job every POLL_MS (one request in flight at most, paused while the tab is hidden).
// `auto` = this screen started the job: approve it at review (once) and keep it running.
// Callbacks: onJob(job) on every poll, onOutcome({ kind, job, message }) when polling stops
// (kind: built | failed | needs-review | waiting-review | missing), onError(err) on a failed request (polling goes on).
export class JobTracker {
  #timer = null;
  #busy = false;
  #stopped = false;
  #gen = 0; // bumped by stop(): a retry still in flight then stays stopped
  #ran = new Set(); // states this tracker already sent `run` for (one run per transition)

  constructor(jobId, { auto, onJob, onOutcome, onError }) {
    this.jobId = jobId;
    this.auto = auto;
    this.onJob = onJob;
    this.onOutcome = onOutcome;
    this.onError = onError;
    this.onVisible = () => {
      if (!document.hidden && this.#timer === null && !this.#busy && !this.#stopped) this.#tick();
    };
  }

  start() {
    document.addEventListener("visibilitychange", this.onVisible);
    this.#tick();
  }

  stop() {
    this.#stopped = true;
    this.#gen += 1;
    clearTimeout(this.#timer);
    this.#timer = null;
    document.removeEventListener("visibilitychange", this.onVisible);
  }

  // Retry a failed job (the worker continues from its failed step); errors go to the caller.
  async retry() {
    const gen = this.#gen;
    await api.runJob(this.jobId);
    if (gen !== this.#gen) return; // stopped ("Drop another") while the request ran
    this.#ran.clear();
    this.#stopped = false;
    document.addEventListener("visibilitychange", this.onVisible);
    this.#schedule();
  }

  #schedule() {
    clearTimeout(this.#timer);
    this.#timer = this.#stopped ? null : setTimeout(() => this.#tick(), POLL_MS);
  }

  async #tick() {
    this.#timer = null;
    if (this.#stopped || this.#busy || document.hidden) return; // hidden: resumed by onVisible
    this.#busy = true;
    let again = true;
    try {
      const job = await api.getJob(this.jobId);
      if (this.#stopped) return;
      this.onJob(job);
      again = await this.#advance(job);
    } catch (err) {
      if (this.#stopped) return;
      if (err.status === 404) {
        again = false;
        this.#finish({ kind: "missing", message: err.message });
      } else {
        this.onError(err);
      }
    } finally {
      this.#busy = false;
    }
    if (again) this.#schedule();
  }

  #finish(outcome) {
    this.stop();
    this.onOutcome(outcome);
  }

  // Decide what this job needs now. Returns true to keep polling.
  async #advance(job) {
    if (isActive(job)) return true;
    if (job.state === "built" || job.state === "failed") {
      this.#finish({ kind: job.state, job });
      return false;
    }
    if (job.state === "review") {
      if (!this.auto) {
        this.#finish({ kind: "waiting-review", job });
        return false;
      }
      try {
        await api.approveJob(job.id);
        if (this.#stopped) return false;
      } catch (err) {
        if (err.status !== 409) throw err; // transient: tried again on the next poll
        this.#finish({ kind: "needs-review", job, message: err.message });
        return false;
      }
      return this.#runOnce("approved");
    }
    if (!job.next_step) return true;
    return this.#runOnce(job.state);
  }

  async #runOnce(state) {
    if (this.#stopped) return false;
    if (this.#ran.has(state)) return true;
    await api.runJob(this.jobId);
    this.#ran.add(state);
    return true;
  }
}
