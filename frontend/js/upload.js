// Advanced page: project list, create project, upload a P&ID (then start its job).
import { api, precheckFile, showApiStatus } from "./api.js";
import { el, formatDate, setMessage } from "./dom.js";

const $ = (id) => document.getElementById(id);

const projectForm = $("project-form");
const projectName = $("project-name");
const projectMsg = $("project-msg");
const uploadForm = $("upload-form");
const projectSelect = $("upload-project");
const dropzone = $("dropzone");
const fileInput = $("file-input");
const fileName = $("file-name");
const uploadBtn = $("upload-btn");
const uploadMsg = $("upload-msg");
const projectList = $("project-list");
const projectsMsg = $("projects-msg");

let selectedFile = null;
let busy = false;

const projectUrl = (id) => `project.html?id=${encodeURIComponent(id)}`;

function updateUploadButton() {
  uploadBtn.disabled = busy || !selectedFile || !projectSelect.value;
}

function chooseFile(file) {
  selectedFile = null;
  fileName.hidden = true;
  setMessage(uploadMsg, "");
  if (file) {
    const problem = precheckFile(file);
    if (problem) {
      setMessage(uploadMsg, problem, "error");
    } else {
      selectedFile = file;
      fileName.textContent = file.name;
      fileName.hidden = false;
    }
  }
  updateUploadButton();
}

function renderProjects(projects, selectId) {
  const previous = selectId || projectSelect.value;
  projectSelect.replaceChildren();
  projectList.replaceChildren();

  if (!projects.length) {
    projectSelect.append(el("option", { text: "Create a project first", attrs: { value: "" } }));
    setMessage(projectsMsg, "No projects yet.", "info");
  } else {
    setMessage(projectsMsg, "");
    for (const p of projects) {
      projectSelect.append(el("option", { text: p.name, attrs: { value: p.id } }));
      const link = el("a", { text: p.name, attrs: { href: projectUrl(p.id) } });
      const date = el("span", { class: "muted", text: formatDate(p.created_at) });
      projectList.append(el("li", {}, [link, date]));
    }
    if (projects.some((p) => p.id === previous)) projectSelect.value = previous;
  }
  updateUploadButton();
}

async function loadProjects(selectId) {
  try {
    renderProjects(await api.listProjects(), selectId);
  } catch (err) {
    setMessage(projectsMsg, err.message, "error");
  }
}

projectForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = projectName.value.trim();
  if (!name) {
    setMessage(projectMsg, "Enter a project name.", "error");
    return;
  }
  const button = projectForm.querySelector("button");
  button.disabled = true;
  try {
    const project = await api.createProject(name);
    projectName.value = "";
    setMessage(projectMsg, `Created “${project.name}”.`, "ok");
    await loadProjects(project.id);
  } catch (err) {
    setMessage(projectMsg, err.message, "error");
  } finally {
    button.disabled = false;
  }
});

uploadForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (busy || !selectedFile || !projectSelect.value) return;
  busy = true;
  updateUploadButton();
  const projectId = projectSelect.value;
  setMessage(uploadMsg, `Uploading ${selectedFile.name}…`, "info");
  try {
    const doc = await api.uploadDocument(projectId, selectedFile);
    const job = await api.createJob(doc.id);
    await api.runJob(job.id); // the worker runs the pipeline up to the graph review
    setMessage(uploadMsg, "Uploaded. Opening job status…", "ok");
    window.location.href = projectUrl(projectId);
  } catch (err) {
    setMessage(uploadMsg, err.message, "error");
    busy = false;
    updateUploadButton();
  }
});

fileInput.addEventListener("change", () => {
  chooseFile(fileInput.files[0]);
  fileInput.value = ""; // so picking the same file again still fires "change"
});
projectSelect.addEventListener("change", updateUploadButton);

for (const type of ["dragenter", "dragover"]) {
  dropzone.addEventListener(type, (event) => {
    event.preventDefault();
    dropzone.classList.add("dragging");
  });
}
for (const type of ["dragleave", "drop"]) {
  dropzone.addEventListener(type, () => dropzone.classList.remove("dragging"));
}
dropzone.addEventListener("drop", (event) => {
  event.preventDefault();
  const files = event.dataTransfer && event.dataTransfer.files;
  if (files && files.length > 1) {
    setMessage(uploadMsg, "Drop one file at a time.", "error");
    return;
  }
  chooseFile(files && files[0]);
});

showApiStatus();
loadProjects();
