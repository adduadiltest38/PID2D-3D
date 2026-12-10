// Live 3D reveal on the home page: the user's page 1 lies down as paper in 3D, the detected symbols
// glow on it, every model object flies from its drawn spot to its place in the glb, pipes grow out of
// their start item, the paper dims to a ghost grid and the camera settles on the fit view.
// Data: page image + graph (start points), scene.json (pipe paths, details), model.glb (end state).
// The glb is never changed: objects are moved / scaled and pipes clipped only while the reveal plays.
import { api, modelUrl, pageImageUrl } from "./api.js";
import { gsap, reducedMotion } from "./motion.js";
import {
  FIT_DIRECTION, THREE, applyView, createGrid, createHighlight, createStage, cssToken, disposeMaterial, enablePicking,
  fitView, indexScene, loadModel, screenPoint, showDetails, toYUp,
} from "./three-common.js";

const MAX_PIXEL_RATIO = 1.5; // integrated GPUs
const MAX_PAGE_TEXTURE_PX = 4096;
const PAPER_Y = -0.01; // just under grade, so the grid (y 0) and the model stay on top
const SMALL_KINDS = new Set(["valve", "instrument"]);
// Symbol colours on the white paper (same tones as the 2D extraction view).
const KIND_COLOR = { equipment: 0x0077b6, valve: 0x6a4ce0, instrument: 0x0f8a55, connector: 0x9a6400, other: 0x4b5878 };
const PAPER_DIM = 0.12;
const GRID_OPACITY = 0.35;

const START_VIEW = new THREE.Vector3(0, 0.12, 1); // front, paper standing
const PAPER_VIEW = new THREE.Vector3(0, 1.6, 1); // high front, paper lying flat

const smooth = (t) => t * t * (3 - 2 * t);
const rise = (t) => 1 - (1 - t) ** 3; // up off the paper first, then glide

async function loadPage(url, maxPx) {
  const img = new Image();
  img.src = url;
  await img.decode();
  const width = img.naturalWidth;
  const height = img.naturalHeight;
  const k = Math.min(1, maxPx / Math.max(width, height)); // a 200 DPI sheet is far above what the GPU needs
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(width * k));
  canvas.height = Math.max(1, Math.round(height * k));
  canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = 4;
  return { texture, width, height };
}

// Page px -> world: uniform scale s (m per px), page x along +X, page y (down) along +Z (front).
// The x-span of the drawn symbols is stretched over the model's X extent; the page is centred under it.
function fitPaper(page, centres, box) {
  const size = box.getSize(new THREE.Vector3());
  const centre = box.getCenter(new THREE.Vector3());
  const xs = centres.map((c) => c.x);
  const span = xs.length ? Math.max(...xs) - Math.min(...xs) : 0;
  const spread = span > page.width * 0.05;
  const ref = Math.max(size.x, size.z, 4);
  let s = spread ? Math.max(size.x, 1) / span : (Math.max(size.x, 1) * 1.2) / page.width;
  s = Math.min(Math.max(s, (ref * 0.8) / page.width), (ref * 3) / page.width);
  const midX = spread ? (Math.max(...xs) + Math.min(...xs)) / 2 : page.width / 2;
  return { s, ox: centre.x - midX * s, oz: centre.z - (page.height / 2) * s };
}

// root = <figure class="reveal"> with .reveal-view (canvas host) and .reveal-details inside.
// Resolves once everything is loaded (throws when the data, the model or WebGL is not available).
export async function createReveal(root, { jobId, onState = () => {} }) {
  const host = root.querySelector(".reveal-view");
  const details = root.querySelector(".reveal-details");
  const stage = createStage(host, { maxPixelRatio: MAX_PIXEL_RATIO, alpha: true });
  let disposed = false;
  try {
    return await build();
  } catch (err) {
    stage.dispose();
    throw err;
  }

  async function build() {
    const { renderer, scene, camera, controls } = stage;
    renderer.setClearColor(0x000000, 0);
    renderer.localClippingEnabled = true;
    controls.enabled = false;

    const [graph, spec, loaded, page] = await Promise.all([
      api.getGraph(jobId),
      api.getScene(jobId),
      loadModel(modelUrl(jobId)),
      loadPage(pageImageUrl(jobId, 1), Math.min(MAX_PAGE_TEXTURE_PX, renderer.capabilities.maxTextureSize)),
    ]);
    const { model, nodes } = loaded;
    const items = indexScene(spec);
    const box = new THREE.Box3().setFromObject(model);
    if (box.isEmpty()) throw new Error("The 3D model is empty.");
    scene.add(model);
    model.updateMatrixWorld(true);

    // --- paper + symbol glow -----------------------------------------------------------------
    const drawn = graph.nodes.filter((n) => n.bbox && n.bbox.page === 1);
    const centreOf = (b) => ({ x: (b.x0 + b.x1) / 2, y: (b.y0 + b.y1) / 2 });
    const byId = new Map(drawn.map((n) => [n.id, n]));
    const matched = nodes.filter((n) => n.userData.kind !== "pipe" && byId.has(n.userData.id));
    const { s, ox, oz } = fitPaper(page, matched.map((n) => centreOf(byId.get(n.userData.id).bbox)), box);
    const pageW = page.width * s;
    const pageH = page.height * s;
    const pagePoint = (px, py) => new THREE.Vector3(ox + px * s, PAPER_Y, oz + py * s);

    // The pivot sits on the paper's front edge: rotation.x 0 = standing, -PI/2 = lying flat.
    const pivot = new THREE.Group();
    pivot.position.set(ox + pageW / 2, PAPER_Y, oz + pageH);
    const paperMat = new THREE.MeshBasicMaterial({
      map: page.texture, transparent: true, opacity: 0, side: THREE.DoubleSide, depthWrite: false,
    });
    const paper = new THREE.Mesh(new THREE.PlaneGeometry(pageW, pageH), paperMat);
    paper.position.y = pageH / 2;
    paper.renderOrder = 1;
    pivot.add(paper);
    scene.add(pivot);

    const fillGeo = new THREE.PlaneGeometry(1, 1);
    const lineGeo = new THREE.BufferGeometry().setFromPoints(
      [[-0.5, -0.5], [0.5, -0.5], [0.5, 0.5], [-0.5, 0.5]].map(([x, y]) => new THREE.Vector3(x, y, 0)),
    );
    const glowByKind = new Map(Object.entries(KIND_COLOR).map(([kind, color]) => [kind, {
      fill: new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.3, depthWrite: false, side: THREE.DoubleSide }),
      line: new THREE.LineBasicMaterial({ color, transparent: true, opacity: 1, depthWrite: false }),
    }]));
    const glows = drawn.map((n) => {
      const mats = glowByKind.get(n.kind) || glowByKind.get("other");
      const b = n.bbox;
      const c = centreOf(b);
      const w = Math.max(b.x1 - b.x0, 2) * s;
      const h = Math.max(b.y1 - b.y0, 2) * s;
      const g = new THREE.Group();
      g.position.set((c.x - page.width / 2) * s, (page.height / 2 - c.y) * s, 0.003);
      const fill = new THREE.Mesh(fillGeo, mats.fill);
      const line = new THREE.LineLoop(lineGeo, mats.line);
      fill.scale.set(w, h, 1);
      line.scale.set(w, h, 1);
      fill.renderOrder = 2;
      line.renderOrder = 3;
      g.add(fill, line);
      paper.add(g);
      return g;
    });

    const grid = createGrid(box);
    grid.material.color.set(cssToken("--accent"));
    grid.material.transparent = true;
    grid.material.depthWrite = false;
    scene.add(grid);
    const recolorGrid = () => {
      grid.material.color.set(cssToken("--accent"));
      stage.render();
    };
    document.addEventListener("themechange", recolorGrid);

    // --- objects: start (drawn spot) and end (glb) states ------------------------------------
    const flights = []; // { node, from, to, scale, kind, drawn }
    const pipeClips = []; // { node, plane, from, to }
    const clonedFrom = []; // original pipe materials, freed on dispose
    for (const node of nodes) {
      const kind = node.userData.kind;
      const end = node.position.clone();
      const scale = node.scale.clone();
      if (kind === "pipe") {
        const clip = pipeClip(node, items.get(node.userData.id));
        if (clip) {
          pipeClips.push(clip);
          continue;
        }
      }
      // Equipment, valves and instruments fly from their drawn spot; connectors / others pop in at their end.
      const symbol = kind === "equipment" || SMALL_KINDS.has(kind) ? byId.get(node.userData.id) : null;
      let from = end;
      if (symbol) {
        const c = centreOf(symbol.bbox);
        from = node.parent.worldToLocal(pagePoint(c.x, c.y));
      }
      flights.push({ node, from, to: end, scale, kind, drawn: Boolean(symbol) });
    }

    // Each pipe gets its own clipping plane, swept from its start point along start -> end.
    // Kept: points with dir . p <= constant. The planes live on cloned materials; the glb's stay untouched.
    function pipeClip(node, item) {
      if (!item || item.kind !== "pipe") return null;
      const points = item.data.points.map(toYUp);
      const dir = points[points.length - 1].clone().sub(points[0]);
      if (dir.lengthSq() < 1e-8) dir.set(1, 0, 0);
      dir.normalize();
      const along = points.map((p) => dir.dot(p));
      const margin = item.data.diameter_m + 0.6; // pipe ends reach into equipment bodies + flanges
      const plane = new THREE.Plane(dir.clone().negate(), 0);
      node.traverse((o) => {
        if (!o.isMesh) return;
        const swap = (m) => {
          clonedFrom.push(m);
          const copy = m.clone();
          copy.clippingPlanes = [plane];
          return copy;
        };
        o.material = Array.isArray(o.material) ? o.material.map(swap) : swap(o.material);
      });
      return { node, plane, from: Math.min(...along) - margin, to: Math.max(...along) + margin };
    }

    const equipment = flights.filter((f) => f.drawn && f.kind === "equipment");
    const small = flights.filter((f) => f.drawn && SMALL_KINDS.has(f.kind));
    const popIns = flights.filter((f) => !equipment.includes(f) && !small.includes(f)); // connectors, tees, undrawn

    // --- camera poses --------------------------------------------------------------------------
    let poses = null;
    function computePoses() {
      stage.resize();
      const standing = new THREE.Box3(
        new THREE.Vector3(ox, PAPER_Y, pivot.position.z - 0.01),
        new THREE.Vector3(ox + pageW, PAPER_Y + pageH, pivot.position.z + 0.01),
      );
      const flat = new THREE.Box3(new THREE.Vector3(ox, PAPER_Y, oz), new THREE.Vector3(ox + pageW, 0, oz + pageH));
      poses = {
        start: fitView(camera, standing, START_VIEW, 1.05),
        paper: fitView(camera, flat.clone().union(box), PAPER_VIEW, 1.0),
        end: fitView(camera, box, FIT_DIRECTION),
      };
      const distances = Object.values(poses).map((p) => p.distance);
      camera.near = Math.min(...distances) / 100;
      camera.far = Math.max(...distances) * 20;
      camera.updateProjectionMatrix();
    }

    const look = new THREE.Vector3();
    function setCamera(a, b, t) {
      camera.position.lerpVectors(a.position, b.position, t);
      look.lerpVectors(a.target, b.target, t);
      camera.lookAt(look);
    }

    function placeFlight(f, t) {
      const k = smooth(t);
      f.node.position.set(
        f.from.x + (f.to.x - f.from.x) * k,
        f.from.y + (f.to.y - f.from.y) * rise(t),
        f.from.z + (f.to.z - f.from.z) * k,
      );
    }

    function setGlow(opacity) {
      for (const m of glowByKind.values()) {
        m.fill.opacity = 0.3 * opacity;
        m.line.opacity = opacity;
      }
    }

    // --- start / end states (set explicitly, so replay and skip never depend on tween history) ---
    function applyStart() {
      pivot.rotation.x = -0.12;
      paperMat.opacity = 0;
      pivot.visible = true;
      setGlow(1);
      for (const g of glows) g.scale.setScalar(0.001);
      grid.material.opacity = 0;
      for (const f of flights) {
        placeFlight(f, 0);
        f.node.scale.copy(f.scale).multiplyScalar(0.001);
      }
      for (const c of pipeClips) c.plane.constant = c.from;
      setCamera(poses.start, poses.start, 0);
    }

    function applyEnd() {
      pivot.rotation.x = -Math.PI / 2;
      paperMat.opacity = PAPER_DIM;
      setGlow(0);
      for (const g of glows) g.scale.setScalar(1);
      grid.material.opacity = GRID_OPACITY;
      for (const f of flights) {
        f.node.position.copy(f.to);
        f.node.scale.copy(f.scale);
      }
      for (const c of pipeClips) c.plane.constant = c.to;
      applyView(camera, controls, poses.end);
    }

    // --- timeline (~6.5 s) -----------------------------------------------------------------------
    // immediateRender off: start states come from applyStart(), not from tweens built ahead of time.
    const tl = gsap.timeline({
      paused: true, defaults: { immediateRender: false }, onUpdate: () => stage.render(), onComplete: finish,
    });
    const stagger = (n, max, each) => (n > 1 ? Math.min(each, max / (n - 1)) : 0);
    const camMove = (a, b, at, duration) => {
      const p = { t: 0 };
      tl.fromTo(p, { t: 0 }, { t: 1, duration, ease: "power2.inOut", onUpdate: () => setCamera(poses[a], poses[b], p.t) }, at);
    };
    const fly = (list, at, duration, each, max) => list.forEach((f, i) => {
      const p = { t: 0 };
      const start = at + i * stagger(list.length, max, each);
      tl.fromTo(p, { t: 0 }, { t: 1, duration, ease: "none", onUpdate: () => placeFlight(f, p.t) }, start);
      tl.fromTo(f.node.scale, { x: f.scale.x * 0.001, y: f.scale.y * 0.001, z: f.scale.z * 0.001 },
        { x: f.scale.x, y: f.scale.y, z: f.scale.z, duration: duration * 0.7, ease: "back.out(1.4)" }, start);
    });

    tl.fromTo(pivot.rotation, { x: -0.12 }, { x: -Math.PI / 2, duration: 1.3, ease: "power2.inOut" }, 0);
    tl.fromTo(paperMat, { opacity: 0 }, { opacity: 1, duration: 0.6, ease: "power1.out" }, 0);
    camMove("start", "paper", 0.2, 1.6);
    glows.forEach((g, i) => {
      tl.fromTo(g.scale, { x: 0.001, y: 0.001, z: 0.001 }, { x: 1, y: 1, z: 1, duration: 0.45, ease: "back.out(1.6)" },
        1.1 + i * stagger(glows.length, 0.8, 0.03));
    });
    fly(equipment, 2.0, 1.1, 0.15, 0.6);
    fly(small, 2.7, 0.9, 0.03, 0.9);
    popIns.forEach((f, i) => {
      tl.fromTo(f.node.scale, { x: f.scale.x * 0.001, y: f.scale.y * 0.001, z: f.scale.z * 0.001 },
        { x: f.scale.x, y: f.scale.y, z: f.scale.z, duration: 0.5, ease: "back.out(1.6)" },
        3.4 + i * stagger(popIns.length, 0.5, 0.03));
    });
    pipeClips.forEach((c, i) => {
      tl.fromTo(c.plane, { constant: c.from }, { constant: c.to, duration: 0.7, ease: "power1.inOut" },
        3.9 + i * stagger(pipeClips.length, 1.2, 0.04));
    });
    const fade = { v: 1 };
    tl.fromTo(fade, { v: 1 }, { v: 0, duration: 1.2, ease: "power1.inOut", onUpdate: () => {
      paperMat.opacity = PAPER_DIM + (1 - PAPER_DIM) * fade.v;
      setGlow(fade.v);
      grid.material.opacity = GRID_OPACITY * (1 - fade.v);
    } }, 4.6);
    camMove("paper", "end", 2.3, 4.0);

    // --- controls --------------------------------------------------------------------------------
    let state = "ready";
    const highlight = createHighlight();
    const setState = (next) => {
      state = next;
      root.dataset.state = next;
      onState(next);
    };

    function finish() {
      if (disposed) return;
      tl.pause();
      applyEnd();
      controls.enabled = true;
      stage.render();
      setState("done");
    }

    function play() {
      if (disposed) return;
      highlight.set(null);
      showDetails(details, items, null);
      controls.enabled = false;
      computePoses();
      tl.pause(0, true);
      applyStart();
      stage.render();
      if (reducedMotion()) {
        finish(); // final state, no tween
        return;
      }
      setState("playing");
      tl.play();
    }

    enablePicking(stage, model, (node) => {
      if (state !== "done") return;
      highlight.set(node);
      showDetails(details, items, node);
      stage.render();
    });

    // Read-only hooks for the visible browser demo (tests/ui/demo_s16.py).
    const ends = new Map(nodes.map((n) => [n, n.position.clone()]));
    const hook = {
      get state() {
        return state;
      },
      screenPoint(tag) {
        const node = nodes.find((n) => n.userData.tag === tag);
        return node && state === "done" ? screenPoint(stage, node) : null;
      },
      // Largest distance (m) of any object from its glb position, and of any scene item from its scene.json spot.
      check() {
        let glb = 0;
        let sceneJson = 0;
        let items3d = 0;
        for (const n of nodes) {
          glb = Math.max(glb, n.position.distanceTo(ends.get(n)));
          const item = items.get(n.userData.id);
          if (item && item.kind !== "pipe") {
            sceneJson = Math.max(sceneJson, n.position.distanceTo(toYUp(item.data.position)));
            items3d += 1;
          }
        }
        const clipped = pipeClips.filter((c) => c.plane.constant < c.to).length;
        return { objects: nodes.length, items: items3d, drawn: matched.length, glows: glows.length,
          pipes: pipeClips.length, clipped, glb, scene: sceneJson };
      },
    };
    window.pidReveal = hook;

    return {
      play,
      skip() {
        if (state === "playing") finish();
      },
      dispose() {
        if (disposed) return;
        disposed = true;
        document.removeEventListener("themechange", recolorGrid);
        tl.kill();
        highlight.dispose();
        stage.dispose();
        for (const m of clonedFrom) disposeMaterial(m);
        fillGeo.dispose();
        lineGeo.dispose();
        delete root.dataset.state;
        if (window.pidReveal === hook) delete window.pidReveal; // a newer reveal keeps its own hook
      },
    };
  }
}
