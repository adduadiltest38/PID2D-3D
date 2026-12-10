// Shared motion helpers on top of the vendored GSAP core.
// Every duration goes through dur(): with prefers-reduced-motion it is 0, so elements jump to their end state.
import { gsap } from "../vendor/gsap/index.js";

const reduceQuery = window.matchMedia("(prefers-reduced-motion: reduce)");

export { gsap };
export const reducedMotion = () => reduceQuery.matches;
export const dur = (seconds) => (reducedMotion() ? 0 : seconds);

// Same curves as the CSS tokens (--ease-out, --ease-in-out, --ease-spring).
export const ease = { out: "expo.out", inOut: "power2.inOut", spring: "back.out(1.6)" };

// Rise + fade in. Inline transform/opacity are cleared afterwards so CSS hover states keep working.
export function fadeUp(targets, { y = 24, duration = 0.6, delay = 0, stagger = 0 } = {}) {
  return gsap.fromTo(
    targets,
    { y, autoAlpha: 0 },
    {
      y: 0,
      autoAlpha: 1,
      duration: dur(duration),
      delay: dur(delay),
      stagger: dur(stagger),
      ease: ease.out,
      clearProps: "transform,opacity,visibility",
    },
  );
}

// fadeUp over a list, one after another.
export function stagger(targets, { each = 0.08, ...opts } = {}) {
  return fadeUp(targets, { ...opts, stagger: each });
}

// Endless soft "breathing" glow for one element; returns the tween (kill() it to stop), or null when motion is reduced.
export function pulse(target, { scale = 1.04, duration = 1.2 } = {}) {
  if (reducedMotion()) return null;
  return gsap.to(target, { scale, duration, ease: ease.inOut, repeat: -1, yoyo: true });
}

// Short springy "tick" (a step just finished): scale up, settle back.
export function pop(target, { scale = 1.18, duration = 0.5 } = {}) {
  return gsap.fromTo(target, { scale }, { scale: 1, duration: dur(duration), ease: ease.spring, clearProps: "transform" });
}

// Count a number from `from` to `to`; onUpdate gets the rounded value (the final one included).
export function countUp(from, to, onUpdate, { duration = 1.2, delay = 0 } = {}) {
  const state = { v: from };
  return gsap.to(state, {
    v: to,
    duration: dur(duration),
    delay: dur(delay),
    ease: ease.out,
    onUpdate: () => onUpdate(Math.round(state.v)),
    onComplete: () => onUpdate(to),
  });
}

// Timeline with the shared defaults; use dur() for any explicit duration added to it.
export function timeline(vars = {}) {
  return gsap.timeline({ ...vars, defaults: { duration: dur(0.5), ease: ease.out, ...vars.defaults } });
}

// --- micro-interactions (each <= 400 ms) ------------------------------------------------

// Short springy "tick" for a pipeline stage that just finished.
export function tick(target) {
  return pop(target, { scale: 1.12, duration: 0.35 });
}

// Drop box hover / drag-over: the CSS class carries the glow, GSAP the small lift.
export function glow(target, on) {
  return gsap.to(target, { scale: on ? 1.012 : 1, duration: dur(0.25), ease: ease.out, overwrite: "auto" });
}

// A file was accepted: squeeze + "ok" flash, then `done()` (at once under reduced motion).
export function lockIn(target, done) {
  gsap.killTweensOf(target); // a running hover / drag glow must not fight the squeeze
  target.classList.add("is-locked");
  return gsap
    .timeline({
      onComplete() {
        target.classList.remove("is-locked");
        gsap.set(target, { clearProps: "transform" });
        done();
      },
    })
    .to(target, { scale: 0.97, duration: dur(0.12), ease: ease.inOut })
    .to(target, { scale: 1, duration: dur(0.26), ease: ease.spring });
}

// Ripple from the pointer on every enabled button matching `selector` (one delegated listener). Decoration only.
export function enableRipples(root = document, selector = ".btn") {
  root.addEventListener("pointerdown", (event) => {
    if (reducedMotion() || event.button !== 0) return;
    const btn = event.target.closest(selector);
    if (!btn || btn.disabled || btn.getAttribute("aria-disabled") === "true") return;
    const box = btn.getBoundingClientRect();
    const size = Math.max(box.width, box.height) * 2;
    const dot = document.createElement("span");
    dot.className = "ripple";
    dot.setAttribute("aria-hidden", "true");
    Object.assign(dot.style, {
      width: `${size}px`,
      height: `${size}px`,
      left: `${event.clientX - box.left - size / 2}px`,
      top: `${event.clientY - box.top - size / 2}px`,
    });
    btn.append(dot);
    gsap.fromTo(dot, { scale: 0, opacity: 0.35 }, {
      scale: 1, opacity: 0, duration: 0.4, ease: ease.out, onComplete: () => dot.remove(),
    });
  });
}

let toastStack = null;

// Short notice in the corner, inside one polite live region. kind: info | ok | warn | err.
// The region is added empty one frame before its first message: screen readers skip content
// that arrives together with a new live region.
export function toast(text, { kind = "info", title = "", ms = 4000 } = {}) {
  if (!toastStack) {
    toastStack = document.createElement("div");
    toastStack.className = "toast-stack";
    toastStack.setAttribute("role", "status");
    toastStack.setAttribute("aria-live", "polite");
    document.body.append(toastStack);
    requestAnimationFrame(() => toast(text, { kind, title, ms }));
    return null;
  }
  const node = document.createElement("div");
  node.className = kind === "info" ? "toast" : `toast toast-${kind}`;
  node.style.animation = "none"; // GSAP runs the entrance instead of the CSS keyframes
  const body = document.createElement("div");
  if (title) {
    const strong = document.createElement("strong");
    strong.textContent = title;
    body.append(strong);
  }
  body.append(text);
  node.append(body);
  toastStack.append(node);
  gsap.fromTo(node, { y: 12, autoAlpha: 0 }, { y: 0, autoAlpha: 1, duration: dur(0.3), ease: ease.out });
  setTimeout(() => {
    gsap.to(node, { y: 8, autoAlpha: 0, duration: dur(0.25), ease: ease.inOut, onComplete: () => node.remove() });
  }, ms);
  return node;
}
