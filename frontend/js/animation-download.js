// "Download animation" button: asks the server to render the job's MP4 clip (headless Blender, minutes
// on a CPU), shows the render progress on the button, and downloads the clip once it is ready. A clip
// rendered before downloads at once. Polls every 3 s while a render runs, paused while the tab is hidden.
import { animationUrl, api } from "./api.js";
import { el } from "./dom.js";
import { toast } from "./motion.js";

const POLL_MS = 3000;
const LABEL = "Download animation";

function saveClip(jobId) {
  const link = el("a", { attrs: { href: animationUrl(jobId), download: "" } });
  document.body.append(link);
  link.click();
  link.remove();
  toast("The .mp4 animation is on its way to your downloads.", { kind: "ok", title: "Download started" });
}

export function animationButton(jobId, cls = "btn") {
  const button = el("button", { class: cls, text: LABEL, attrs: { type: "button" } });
  let state = "none";
  let timer = null;
  let wanted = false; // clicked here: download when the render finishes

  function show(next) {
    state = next.status;
    const busy = state === "queued" || state === "rendering";
    button.disabled = busy;
    button.setAttribute("aria-busy", String(busy));
    if (state === "queued") button.textContent = "Animation queued…";
    else if (state === "rendering") button.textContent = `Rendering ${next.progress} %`;
    else if (state === "failed") button.textContent = "Retry animation";
    else button.textContent = LABEL;
  }

  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(poll, POLL_MS);
  }

  async function poll() {
    if (!button.isConnected) return; // page part replaced (new drop): stop
    if (document.hidden) {
      document.addEventListener("visibilitychange", poll, { once: true });
      return;
    }
    let next;
    try {
      next = await api.getAnimation(jobId);
    } catch (err) {
      if (err.status >= 400 && err.status < 500) { // job gone: stop, nothing to wait for
        wanted = false;
        show({ status: "none", progress: 0 });
      } else {
        schedule(); // network blip or server error: keep trying
      }
      return;
    }
    settle(next);
  }

  function settle(next) {
    show(next);
    if (state === "queued" || state === "rendering") {
      schedule();
    } else if (state === "ready" && wanted) {
      wanted = false;
      saveClip(jobId);
    } else if (state === "failed" && wanted) {
      wanted = false;
      const id = next.error_id ? ` (error id ${next.error_id})` : "";
      toast(`The animation could not be rendered${id}. Try again.`, { kind: "err", title: "Render failed" });
    } else if (state === "none" && wanted) { // re-layout / rebuild during the render: clip thrown away
      wanted = false;
      toast("The model changed while rendering. Click again for the new model.", { kind: "warn", title: "Animation not saved" });
    }
  }

  button.addEventListener("click", async () => {
    if (state === "ready") { // still there? a rebuild since the page loaded drops it
      const now = await api.getAnimation(jobId).catch(() => null);
      if (now && now.status === "ready") {
        saveClip(jobId);
        return;
      }
    }
    wanted = true;
    button.disabled = true;
    try {
      const next = await api.requestAnimation(jobId);
      if (next.status !== "ready") {
        toast("Rendering takes a few minutes. The .mp4 downloads by itself when it is ready.", { title: "Rendering animation" });
      }
      settle(next);
    } catch (err) {
      wanted = false;
      show({ status: state, progress: 0 });
      toast(err.message, { kind: "err", title: "Animation not started" });
    }
  });

  // A render may already run (started on another page, or before a reload): pick up its progress.
  api.getAnimation(jobId).then(settle, () => {});
  return button;
}
