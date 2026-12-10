// Thin API client. All backend calls go through here. No secrets live in the frontend.
const API_BASE = "/api/v1";

// Client-side pre-check only; the server re-validates everything (magic bytes, caps).
export const UPLOAD_EXTS = [".pdf", ".png", ".jpg", ".jpeg"];
export const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;

// Returns an error sentence, or "" when the file looks acceptable.
export function precheckFile(file) {
  const dot = file.name.lastIndexOf(".");
  const ext = dot >= 0 ? file.name.slice(dot).toLowerCase() : "";
  if (!UPLOAD_EXTS.includes(ext)) return "Unsupported file type. Allowed: PDF, PNG, JPG.";
  if (file.size === 0) return "Empty file.";
  if (file.size > MAX_UPLOAD_BYTES) return "File too large (max 20 MB).";
  return "";
}

// The background worker has the job (queued or running): poll it, no actions on it.
export const isActive = (job) => job.run_status === "queued" || job.run_status === "running";

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

// Turn any error body into one short, user-friendly sentence.
function messageFor(status, body) {
  if (status === 413) return "File too large (max 20 MB).";
  if (status >= 500) {
    const id = body && typeof body.error_id === "string" ? ` (error id ${body.error_id})` : "";
    return `Server error. Please try again${id}.`;
  }
  const detail = body && body.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail) && detail.length && typeof detail[0].msg === "string") {
    return `Invalid input: ${detail[0].msg}`;
  }
  return `Request failed (HTTP ${status}).`;
}

async function request(method, path, body) {
  const init = { method, headers: { Accept: "application/json" } };
  if (body instanceof FormData) {
    init.body = body; // browser sets the multipart boundary
  } else if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }

  let res;
  try {
    res = await fetch(API_BASE + path, init);
  } catch {
    throw new ApiError("Cannot reach the server.", 0);
  }
  if (res.status === 204) return null;

  let data = null;
  try {
    data = await res.json();
  } catch {
    // Non-JSON body; handled below.
  }
  if (!res.ok) throw new ApiError(messageFor(res.status, data), res.status);
  return data;
}

const id = (value) => encodeURIComponent(value);

export const api = {
  health: () => request("GET", "/health"),
  listProjects: () => request("GET", "/projects"),
  createProject: (name) => request("POST", "/projects", { name }),
  getProject: (projectId) => request("GET", `/projects/${id(projectId)}`),
  uploadDocument(projectId, file) {
    const form = new FormData();
    form.append("file", file);
    return request("POST", `/projects/${id(projectId)}/documents`, form);
  },
  createJob: (documentId) => request("POST", "/jobs", { document_id: documentId }),
  listJobs: (documentId) => request("GET", `/jobs?document_id=${id(documentId)}`),
  getJob: (jobId) => request("GET", `/jobs/${id(jobId)}`),
  runJob: (jobId) => request("POST", `/jobs/${id(jobId)}/run`),
  rerunJob: (jobId, fromStep) => request("POST", `/jobs/${id(jobId)}/rerun?from=${id(fromStep)}`),
  getGraph: (jobId) => request("GET", `/jobs/${id(jobId)}/graph`),
  getIssues: (jobId) => request("GET", `/jobs/${id(jobId)}/issues`),
  saveGraph: (jobId, graph) => request("PUT", `/jobs/${id(jobId)}/graph`, graph),
  approveJob: (jobId) => request("POST", `/jobs/${id(jobId)}/approve`),
  getScene: (jobId) => request("GET", `/jobs/${id(jobId)}/scene`),
  getDemo: (name) => request("GET", `/demo/${id(name)}`),
  requestAnimation: (jobId) => request("POST", `/jobs/${id(jobId)}/animation`),
  getAnimation: (jobId) => request("GET", `/jobs/${id(jobId)}/animation`),
  startTwin: (jobId) => request("POST", `/jobs/${id(jobId)}/twin`),
  getTwinHistory: (jobId, tags, seconds) =>
    request("GET", `/jobs/${id(jobId)}/twin/history?tags=${id(tags.join(","))}&seconds=${Number(seconds)}`),
};

export const pageImageUrl = (jobId, page) => `${API_BASE}/jobs/${id(jobId)}/page/${Number(page)}.png`;
export const modelUrl = (jobId) => `${API_BASE}/jobs/${id(jobId)}/model.glb`;
export const animationUrl = (jobId) => `${API_BASE}/jobs/${id(jobId)}/animation.mp4`;
export const twinStreamUrl = (jobId) => `${API_BASE}/jobs/${id(jobId)}/twin/stream`;
export const twinPageUrl = (projectId, jobId) =>
  `twin.html?${projectId ? `id=${id(projectId)}&` : ""}job=${id(jobId)}`;

// Fills the footer status; resolves true when the API answered "ok".
export async function showApiStatus() {
  const el = document.getElementById("api-status");
  let ok = false;
  let text = "unreachable";
  try {
    const data = await api.health();
    ok = Boolean(data && data.status === "ok");
    text = ok ? "ok" : "unexpected response";
  } catch {
    // stays "unreachable"
  }
  if (el) {
    el.textContent = text;
    el.className = ok ? "status-ok" : "status-err";
  }
  return ok;
}
