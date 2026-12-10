// Shared three.js bits of the 3D viewer page and the home reveal: stage (renderer, lights, camera,
// controls, resize, dispose), glb loading, camera fit, click picking + highlight, and the details rows
// of a scene item. The glb is Y-up (Blender export); each object's glTF extras (`userData`) carry the
// scene item id / kind / tag, and its pivot is the item position (pipes: their first point).
import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { el } from "./dom.js";

export { THREE };

const CLICK_MOVE_PX = 5; // a press that moves further is an orbit / pan, not a click
export const FIT_DIRECTION = new THREE.Vector3(0.6, 0.5, 1).normalize(); // from front-right, above (front = +Z)
const FIT_MARGIN = 1.1; // room around the model box (labels sit above it)

export const cssToken = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#888888";

// SceneSpec point (metres, Z up, -Y front) -> glb / three.js frame (Y up, +Z front).
export const toYUp = ([x, y, z]) => new THREE.Vector3(x, z, -y);

// --- stage ---------------------------------------------------------------------------------------

// Renderer + one shadow-less light rig + camera + orbit controls inside `host`. Throws without WebGL.
// `overlays` (e.g. a CSS2DRenderer) are sized and rendered along with the canvas.
export function createStage(host, { maxPixelRatio = 2, alpha = false } = {}) {
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, maxPixelRatio));
  host.append(renderer.domElement);

  const scene = new THREE.Scene();
  scene.add(new THREE.HemisphereLight(0xffffff, 0x8a8f98, 2.2));
  const sun = new THREE.DirectionalLight(0xffffff, 2.0);
  sun.position.set(30, 50, 40);
  scene.add(sun);

  const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 1000);
  const controls = new OrbitControls(camera, renderer.domElement);

  const stage = {
    host, renderer, scene, camera, controls, overlays: [],
    render() {
      renderer.render(scene, camera);
      for (const overlay of stage.overlays) overlay.render(scene, camera);
    },
    // Match the canvas to the host now (the observer below also does it on every layout change).
    resize() {
      const { clientWidth: w, clientHeight: h } = host;
      if (!w || !h) return;
      renderer.setSize(w, h);
      for (const overlay of stage.overlays) overlay.setSize(w, h);
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      stage.render();
    },
    dispose() {
      observer.disconnect();
      controls.dispose();
      disposeTree(scene);
      renderer.dispose();
      renderer.forceContextLoss(); // Chrome caps live WebGL contexts per page (~16)
      renderer.domElement.remove();
      for (const overlay of stage.overlays) overlay.domElement.remove();
    },
  };
  controls.addEventListener("change", () => stage.render());
  const observer = new ResizeObserver(() => stage.resize());
  observer.observe(host);
  return stage;
}

// Free the GPU side of everything under `root`: geometries, materials and their textures.
export function disposeTree(root) {
  root.traverse((o) => {
    if (o.geometry) o.geometry.dispose();
    const materials = Array.isArray(o.material) ? o.material : o.material ? [o.material] : [];
    for (const m of materials) disposeMaterial(m);
  });
}

export function disposeMaterial(material) {
  for (const value of Object.values(material)) if (value && value.isTexture) value.dispose();
  material.dispose();
}

// --- model ---------------------------------------------------------------------------------------

// { model, nodes }: nodes = the glb objects that carry a scene item id.
export async function loadModel(url) {
  const gltf = await new GLTFLoader().loadAsync(url);
  const model = gltf.scene;
  const nodes = [];
  model.traverse((o) => {
    if (o.userData && o.userData.id) nodes.push(o);
  });
  return { model, nodes };
}

// Camera pose that keeps all 8 corners of `box` in view, seen from `direction` (centre -> camera).
export function fitView(camera, box, direction = FIT_DIRECTION, margin = FIT_MARGIN) {
  const centre = box.getCenter(new THREE.Vector3());
  const back = direction.clone().normalize();
  const right = new THREE.Vector3().crossVectors(camera.up, back).normalize();
  const up = new THREE.Vector3().crossVectors(back, right);
  const tanV = Math.tan(THREE.MathUtils.degToRad(camera.fov / 2));
  const tanH = tanV * camera.aspect;
  let distance = 1;
  const offset = new THREE.Vector3();
  for (const x of [box.min.x, box.max.x]) {
    for (const y of [box.min.y, box.max.y]) {
      for (const z of [box.min.z, box.max.z]) {
        offset.set(x, y, z).sub(centre);
        const depth = offset.dot(back); // > 0: corner is nearer the camera than the centre
        distance = Math.max(distance, depth + Math.abs(offset.dot(right)) / tanH,
          depth + Math.abs(offset.dot(up)) / tanV);
      }
    }
  }
  distance *= margin;
  return { position: centre.clone().addScaledVector(back, distance), target: centre, distance };
}

// Ground grid (1 m cells) under `box`, at grade (Blender z 0); the caller sets its colour.
export function createGrid(box) {
  const size = box.getSize(new THREE.Vector3());
  const center = box.getCenter(new THREE.Vector3());
  const span = Math.max(4, Math.ceil(Math.max(size.x, size.z) * 1.4));
  const grid = new THREE.GridHelper(span, span);
  grid.material.vertexColors = false;
  grid.position.set(Math.round(center.x), 0, Math.round(center.z));
  return grid;
}

// Accent-coloured, see-through ground grid under `model`, added to the stage (viewer + live twin).
export function addThemedGrid(stage, model) {
  const grid = createGrid(new THREE.Box3().setFromObject(model));
  grid.material.color.set(cssToken("--accent"));
  grid.material.transparent = true;
  grid.material.opacity = 0.35;
  grid.material.depthWrite = false;
  stage.scene.add(grid);
  return grid;
}

// Put the camera at a fitView() pose and point the orbit controls at it.
export function applyView(camera, controls, view) {
  camera.near = view.distance / 100;
  camera.far = view.distance * 20;
  camera.position.copy(view.position);
  camera.updateProjectionMatrix();
  controls.target.copy(view.target);
  controls.maxDistance = view.distance * 5;
  controls.update();
}

// --- picking -------------------------------------------------------------------------------------

export function visibleInScene(object) {
  for (let o = object; o; o = o.parent) if (!o.visible) return false;
  return true;
}

// The object holding the extras: the hit mesh itself, or its group (multi-material nodes).
export function itemNode(object) {
  for (let o = object; o; o = o.parent) if (o.userData && o.userData.id) return o;
  return null;
}

// A left click (not a drag) on the canvas calls onPick(item node | null). Hidden objects are skipped.
export function enablePicking(stage, root, onPick) {
  const raycaster = new THREE.Raycaster();
  const canvas = stage.renderer.domElement;
  let pressAt = null;
  canvas.addEventListener("pointerdown", (event) => {
    pressAt = event.button === 0 ? { x: event.clientX, y: event.clientY } : null;
  });
  canvas.addEventListener("pointerup", (event) => {
    if (!pressAt) return;
    const moved = Math.hypot(event.clientX - pressAt.x, event.clientY - pressAt.y);
    pressAt = null;
    if (moved >= CLICK_MOVE_PX) return;
    const rect = canvas.getBoundingClientRect();
    const pointer = new THREE.Vector2(
      ((event.clientX - rect.left) / rect.width) * 2 - 1,
      -((event.clientY - rect.top) / rect.height) * 2 + 1,
    );
    raycaster.setFromCamera(pointer, stage.camera);
    // Raycaster ignores `visible`: skip hidden layers (e.g. pipes switched off).
    const hit = raycaster.intersectObject(root, true).find((h) => visibleInScene(h.object));
    onPick(hit ? itemNode(hit.object) : null);
  });
}

// Swaps a picked object's materials for one highlight material; set(null) restores them.
export function createHighlight() {
  const material = new THREE.MeshStandardMaterial({ color: 0xe11d48, emissive: 0xe11d48, emissiveIntensity: 0.35 });
  let current = null; // { node, materials: Map(mesh -> original material) }
  return {
    get node() {
      return current ? current.node : null;
    },
    set(node) {
      if (current) for (const [mesh, original] of current.materials) mesh.material = original;
      current = null;
      if (!node) return;
      const materials = new Map();
      node.traverse((o) => {
        if (o.isMesh) {
          materials.set(o, o.material);
          o.material = material;
        }
      });
      current = { node, materials };
    },
    dispose() {
      this.set(null);
      material.dispose();
    },
  };
}

// Screen (page) xy of an object's box centre, for the visible browser demos.
export function screenPoint(stage, node) {
  const centre = new THREE.Box3().setFromObject(node).getCenter(new THREE.Vector3()).project(stage.camera);
  const rect = stage.renderer.domElement.getBoundingClientRect();
  return { x: rect.left + ((centre.x + 1) / 2) * rect.width, y: rect.top + ((1 - centre.y) / 2) * rect.height };
}

// --- details panel -------------------------------------------------------------------------------

// scene item id -> { kind, data } (from scene.json)
export function indexScene(spec) {
  const items = new Map();
  for (const e of spec.equipment) items.set(e.id, { kind: "equipment", data: e });
  for (const v of spec.valves) items.set(v.id, { kind: "valve", data: v });
  for (const i of spec.instruments) items.set(i.id, { kind: "instrument", data: i });
  for (const m of spec.markers) items.set(m.id, { kind: m.kind, data: m });
  for (const p of spec.pipes) items.set(p.id, { kind: "pipe", data: p });
  return items;
}

const metres = (value) => (typeof value === "number" ? `${value.toFixed(2)} m` : "—");
const inches = (value) => (typeof value === "number" ? `${value} in` : "—");
const text = (value) => (value === null || value === undefined || value === "" ? "—" : String(value));

function pipeLength(points) {
  let total = 0;
  for (let i = 1; i < points.length; i += 1) {
    total += Math.hypot(...points[i].map((v, k) => v - points[i - 1][k]));
  }
  return total;
}

function rowsFor(items, kind, d) {
  const itemTag = (id) => {
    const item = items.get(id);
    return item ? item.data.tag || id : id;
  };
  switch (kind) {
    case "equipment":
      return [
        ["Tag", text(d.tag)], ["Type", text(d.subtype)], ["Part", text(d.part)],
        ["Diameter", metres(d.diameter_m)], ["Length", metres(d.length_m)],
        ["Size", d.size.map((v) => v.toFixed(2)).join(" × ") + " m"],
        ["Elevation", metres(d.elevation_m)], ["Dims source", text(d.dims_source)],
      ];
    case "valve":
      return [
        ["Tag", text(d.tag)], ["Type", text(d.subtype)], ["Size", inches(d.size_in)],
        ["Length", metres(d.length_m)], ["Pipes", String(d.pipe_ids.length)],
      ];
    case "instrument":
      return [
        ["Tag", text(d.tag)], ["Type", text(d.subtype)],
        ["Mount", d.mount === "on_pipe" ? "on pipe" : "own node"],
      ];
    case "pipe":
      return [
        ["Line", text(d.line_tag)], ["Service", text(d.service)], ["Kind", text(d.kind)],
        ["Size", inches(d.size_in)], ["Run length", metres(pipeLength(d.points))],
        ["From", itemTag(d.from_id)], ["To", itemTag(d.to_id)], ["Routed", d.routed ? "yes" : "no (straight)"],
      ];
    default: // connector / other markers
      return [["Tag", text(d.tag)], ["Kind", text(d.kind)]];
  }
}

// Fill `container` with the picked object's details (or the click hint when node is null).
export function showDetails(container, items, node) {
  if (!node) {
    container.replaceChildren(el("p", { class: "muted", text: "Click an object in the model." }));
    return;
  }
  const { id, kind } = node.userData;
  const item = items.get(id);
  const rows = item ? rowsFor(items, item.kind, item.data) : [["Tag", text(node.userData.tag)], ["Kind", text(kind)]];
  rows.push(["Id", id]);
  const list = el("dl", { class: "details", attrs: { "data-id": id } });
  for (const [label, value] of rows) list.append(el("dt", { text: label }), el("dd", { text: value }));
  container.replaceChildren(el("p", { class: "small muted", text: item ? item.kind : text(kind) }), list);
}
