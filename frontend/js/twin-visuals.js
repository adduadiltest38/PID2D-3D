// Live twin dressing on top of the job's glb: liquid inside vessels (clipped at the simulated level),
// glowing dashes running along flowing pipes, valve / pump state tints and floating value labels.
// State comes in as snapshots (`apply`); motion runs per frame (`animate`). The glb's own materials
// are shared between meshes, so everything that changes colour gets its own clone first. Liquids and
// flow sleeves live in their own group, outside the model, so picking and highlight never see them.
import { el } from "./dom.js";
import { attachLabel } from "./labels3d.js";
import { THREE, cssToken, toYUp } from "./three-common.js";

const DASH_M = 0.6; // one dash + gap along the pipe
const FLOW_SPEED_MPS = 0.8; // dash speed at 100 % of the start flow
const FLOW_MIN_PCT = 0.5; // below this a pipe counts as still
const LEVEL_EASE = 6; // 1/s, liquid surface follows the 2 Hz snapshots smoothly
const SHELL_OPACITY = 0.3;

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

const isNum = (v) => typeof v === "number";

export function formatValue(value, unit) {
  if (value === null || value === undefined) return "BAD";
  const dp = Math.abs(value) >= 100 ? 0 : Math.abs(value) >= 10 ? 1 : 2;
  return `${value.toFixed(dp)} ${unit}`.trim();
}

// A snapshot tag value as text ("…" before the first snapshot).
export const formatTag = (tag) => (!tag ? "…" : tag.quality === "bad" ? "BAD" : formatValue(tag.value, tag.unit));

// [label, text] rows of one item's live state (vessel / valve / pump / pipe), for the side panel.
export function itemRows(s) {
  if (!s) return [];
  const rows = [];
  if (isNum(s.level_pct)) rows.push(["Level", `${s.level_pct.toFixed(1)} %`]);
  if (isNum(s.pressure_barg)) rows.push(["Pressure", formatValue(s.pressure_barg, "barg")]);
  if (isNum(s.temp_c)) rows.push(["Temperature", formatValue(s.temp_c, "°C")]);
  if (isNum(s.opening_pct)) rows.push(["Opening", `${s.opening_pct.toFixed(1)} %`]);
  if (typeof s.running === "boolean") rows.push(["Running", s.running ? "yes" : "no"]);
  if (isNum(s.flow_pct)) rows.push(["Flow", `${s.flow_pct.toFixed(1)} % of start`]);
  return rows;
}

// Each mesh under `node` gets its own copy of its material(s), once; returns the copies.
function ownMaterials(node, owned) {
  const mats = [];
  node.traverse((mesh) => {
    if (!mesh.isMesh) return;
    if (!owned.has(mesh)) {
      mesh.material = Array.isArray(mesh.material) ? mesh.material.map((m) => m.clone()) : mesh.material.clone();
      owned.add(mesh);
    }
    mats.push(...(Array.isArray(mesh.material) ? mesh.material : [mesh.material]));
  });
  return mats;
}

function dashTexture() {
  const canvas = document.createElement("canvas");
  canvas.width = 64;
  canvas.height = 4;
  const ctx = canvas.getContext("2d");
  const grad = ctx.createLinearGradient(0, 0, 64, 0);
  grad.addColorStop(0, "rgba(255,255,255,0)");
  grad.addColorStop(0.15, "rgba(255,255,255,1)");
  grad.addColorStop(0.45, "rgba(255,255,255,1)");
  grad.addColorStop(0.6, "rgba(255,255,255,0)");
  grad.addColorStop(1, "rgba(255,255,255,0)");
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, 64, 4);
  const texture = new THREE.CanvasTexture(canvas);
  texture.wrapS = THREE.RepeatWrapping;
  texture.colorSpace = THREE.SRGBColorSpace;
  return texture;
}

function polyline(points) {
  const path = new THREE.CurvePath();
  const pts = points.map(toYUp);
  let length = 0;
  for (let i = 1; i < pts.length; i += 1) {
    if (pts[i].distanceTo(pts[i - 1]) < 1e-6) continue;
    path.add(new THREE.LineCurve3(pts[i - 1], pts[i]));
    length += pts[i].distanceTo(pts[i - 1]);
  }
  return { path, length };
}

// Fill mesh for one vessel: the full liquid volume, cut by a horizontal clipping plane at the level.
function liquidMesh(vessel, equipment, material) {
  const d = vessel.diameter_m * 0.96;
  let geometry;
  if (vessel.shape === "horizontal") {
    geometry = new THREE.CylinderGeometry(d / 2, d / 2, vessel.length_m * 0.98, 40, 1);
    geometry.rotateZ(Math.PI / 2); // axis along X (scene X = flow direction)
  } else if (vessel.shape === "vertical") {
    geometry = new THREE.CylinderGeometry(d / 2, d / 2, vessel.height_m * 0.96, 40, 1);
  } else {
    const [sx, sy, sz] = equipment ? equipment.size : [vessel.diameter_m, vessel.diameter_m, vessel.height_m];
    geometry = new THREE.BoxGeometry(sx * 0.96, sz * 0.96, sy * 0.96);
  }
  const mesh = new THREE.Mesh(geometry, material);
  if (equipment) {
    mesh.position.copy(toYUp(equipment.position));
    mesh.rotation.y = THREE.MathUtils.degToRad(equipment.rotation_deg || 0); // Blender Z = three Y
  }
  mesh.renderOrder = 1;
  return mesh;
}

export function createTwinVisuals({ stage, nodes, items, summary }) {
  const owned = new WeakSet();
  const overlay = new THREE.Group();
  overlay.name = "twin-overlay";
  stage.scene.add(overlay);
  stage.renderer.localClippingEnabled = true;
  const nodeById = new Map(nodes.map((n) => [n.userData.id, n]));
  const readColours = () => Object.fromEntries(
    [["accent", "--accent"], ["ok", "--ok"], ["warn", "--warn"], ["err", "--err"], ["liquid", "--accent-2"]]
      .map(([name, token]) => [name, new THREE.Color(cssToken(token))]),
  );
  let colours = readColours();
  let flowVisible = true;
  const valveColour = new THREE.Color(); // scratch

  // --- vessels: ghosted shell + clipped liquid ---------------------------------------------------
  const vessels = [];
  for (const v of summary.vessels) {
    const node = nodeById.get(v.id);
    const equipment = items.get(v.id)?.data;
    if (!node || !equipment) continue;
    for (const m of ownMaterials(node, owned)) {
      m.transparent = true;
      m.opacity = SHELL_OPACITY;
      m.depthWrite = false;
    }
    const plane = new THREE.Plane(new THREE.Vector3(0, -1, 0), 0);
    const material = new THREE.MeshStandardMaterial({
      color: colours.liquid, roughness: 0.25, metalness: 0, transparent: true, opacity: 0.8,
      side: THREE.DoubleSide, clippingPlanes: [plane], emissive: colours.liquid, emissiveIntensity: 0.25,
    });
    const mesh = liquidMesh(v, equipment, material);
    overlay.add(mesh);
    const bottom = toYUp(equipment.position).y - v.height_m / 2;
    const start = clamp(v.level_pct, 0, 100);
    vessels.push({ v, plane, material, mesh, bottom, level: start, target: start });
  }

  // --- pipes: dash sleeves ---------------------------------------------------------------------
  const baseDash = dashTexture();
  const sleeves = new Map();
  for (const pid of summary.pipe_ids) {
    const pipe = items.get(pid)?.data;
    if (!pipe || pipe.points.length < 2) continue;
    const { path, length } = polyline(pipe.points);
    if (length < 0.05) continue;
    const radius = Math.max(0.03, (pipe.diameter_m || 0.1) / 2) * 1.35;
    // Straight runs need few rings; ~1 per 0.2 m keeps the bends tight enough at a fraction of the cost.
    const segments = clamp(Math.ceil(length / 0.2), 8, 300);
    const geometry = new THREE.TubeGeometry(path, segments, radius, 6, false);
    const map = baseDash.clone();
    map.needsUpdate = true;
    map.repeat.set(length / DASH_M, 1);
    // Unlit, so the dashes read as glowing light along the pipe.
    const material = new THREE.MeshBasicMaterial({
      map, color: colours.accent, transparent: true, opacity: 0, depthWrite: false, toneMapped: false,
    });
    const mesh = new THREE.Mesh(geometry, material);
    mesh.visible = false;
    mesh.renderOrder = 2;
    overlay.add(mesh);
    sleeves.set(pid, { mesh, material, map, flow: 0 });
  }

  // --- valves + pumps: own material copies for tinting ----------------------------------------
  const valves = new Map();
  for (const v of summary.valves) {
    const node = nodeById.get(v.id);
    if (node) valves.set(v.id, { role: v.role, mats: ownMaterials(node, owned).filter((m) => m.emissive) });
  }
  const pumps = new Map();
  for (const p of summary.pumps) {
    const node = nodeById.get(p.id);
    if (node) pumps.set(p.id, { mats: ownMaterials(node, owned).filter((m) => m.emissive), everRan: p.duty });
  }

  // --- value labels: one per 3D object, one row per tag bound to it ----------------------------
  const labelRows = new Map(); // binding key -> {row, value}
  const vesselRows = new Map(); // vessel id -> value span
  const unanchored = [];
  const groups = new Map(); // node -> [rows]
  const rowFor = (tag, cls = "") => {
    const value = el("span", { class: "vl-val", text: "…" });
    const row = el("span", { class: `vl-row ${cls}`.trim() }, [el("span", { class: "vl-tag", text: tag }), value]);
    return { row, value };
  };
  for (const v of summary.vessels) {
    const node = nodeById.get(v.id);
    if (!node) continue;
    const r = rowFor(v.tag || v.id, "vl-vessel");
    vesselRows.set(v.id, r.value);
    groups.set(node, [r.row]);
  }
  for (const b of summary.bindings) {
    const node = nodeById.get(b.id) || nodeById.get(b.target_id);
    if (!node) {
      unanchored.push(b.key);
      continue;
    }
    const r = rowFor(b.tag || b.key);
    labelRows.set(b.key, { ...r, binding: b, text: "" });
    if (!groups.has(node)) groups.set(node, []);
    groups.get(node).push(r.row);
  }
  const labels = [...groups].map(([node, rows]) => attachLabel(node, el("div", { class: "label3d value-label" }, rows)));

  const setText = (span, text) => {
    if (span.textContent !== text) span.textContent = text;
  };

  function tint(mats, colour, intensity) {
    for (const m of mats) {
      m.emissive.copy(colour);
      m.emissiveIntensity = intensity;
    }
  }

  return {
    unanchored,

    apply(snap) {
      for (const ves of vessels) {
        const s = snap.items[ves.v.id];
        if (s && isNum(s.level_pct)) ves.target = clamp(s.level_pct, 0, 100);
        const span = vesselRows.get(ves.v.id);
        if (span && s) {
          const parts = [];
          if (isNum(s.level_pct) && !ves.v.level_held) parts.push(`L ${s.level_pct.toFixed(1)} %`);
          if (isNum(s.pressure_barg) && !ves.v.gas_held) parts.push(`P ${formatValue(s.pressure_barg, "barg")}`);
          setText(span, parts.join("  ") || "—");
        }
      }
      for (const [pid, sl] of sleeves) {
        const s = snap.items[pid];
        sl.flow = s && isNum(s.flow_pct) ? s.flow_pct : 0;
      }
      for (const [vid, valve] of valves) {
        const s = snap.items[vid];
        if (!s || !isNum(s.opening_pct) || !valve.mats.length) continue;
        const open = s.opening_pct / 100;
        if (valve.role === "relief") {
          tint(valve.mats, open > 0.01 ? colours.err : colours.ok, open > 0.01 ? 0.8 : 0);
        } else {
          tint(valve.mats, valveColour.lerpColors(colours.err, colours.ok, open), 0.45);
        }
      }
      for (const [pid, pump] of pumps) {
        const s = snap.items[pid];
        if (!s || typeof s.running !== "boolean" || !pump.mats.length) continue;
        if (s.running) pump.everRan = true;
        if (s.running) tint(pump.mats, colours.ok, 0.45);
        else if (pump.everRan) tint(pump.mats, colours.err, 0.7); // was running: tripped / stopped
        else tint(pump.mats, colours.warn, 0); // standby, never started
      }
      const alarmed = new Set(snap.alarms.filter((a) => a.status !== "normal").map((a) => a.key));
      for (const [key, r] of labelRows) {
        const tag = snap.tags[key];
        if (!tag) continue;
        setText(r.value, formatTag(tag));
        r.row.classList.toggle("vl-bad", tag.quality === "bad");
        r.row.classList.toggle("vl-alarm", alarmed.has(key));
      }
    },

    // Per frame: ease liquid levels, scroll flow dashes. dt in seconds.
    animate(dt) {
      const k = 1 - Math.exp(-LEVEL_EASE * dt);
      for (const ves of vessels) {
        ves.level += (ves.target - ves.level) * k;
        ves.plane.constant = ves.bottom + (ves.level / 100) * ves.v.height_m;
      }
      for (const sl of sleeves.values()) {
        const on = sl.flow >= FLOW_MIN_PCT;
        sl.mesh.visible = on && flowVisible;
        if (!on) continue;
        const f = clamp(sl.flow / 100, 0, 2);
        sl.material.opacity = 0.35 + 0.5 * Math.min(1, f);
        // Points run in the drawn flow direction (from -> to), so dashes move toward increasing u.
        sl.map.offset.x = (sl.map.offset.x - (FLOW_SPEED_MPS * f * dt) / DASH_M) % 1;
      }
    },

    setFlowVisible(visible) {
      flowVisible = visible;
    },

    // A restarted session (t back to 0): forget which pumps ran.
    reset() {
      for (const p of summary.pumps) {
        const pump = pumps.get(p.id);
        if (pump) pump.everRan = p.duty;
      }
    },

    retheme() {
      colours = readColours();
      for (const ves of vessels) {
        ves.material.color.copy(colours.liquid);
        ves.material.emissive.copy(colours.liquid);
      }
      for (const sl of sleeves.values()) sl.material.color.copy(colours.accent);
    },

    // For the browser demo: how much is moving right now.
    stats() {
      let flowing = 0;
      let offset = 0;
      for (const sl of sleeves.values()) {
        if (sl.mesh.visible) {
          flowing += 1;
          offset += Math.abs(sl.map.offset.x);
        }
      }
      return { sleeves: sleeves.size, flowing, offset, vessels: vessels.length, labels: labels.length };
    },

    labelText(tag) {
      for (const r of labelRows.values()) if ((r.binding.tag || r.binding.key) === tag) return r.value.textContent;
      return null;
    },
  };
}
