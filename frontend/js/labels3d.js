// Floating HTML labels over the 3D view (viewer + live twin): one CSS2D layer per stage, labels pinned
// just above an object's box. Labels are children of their object, so hiding the object hides them.
import { CSS2DObject, CSS2DRenderer } from "three/addons/renderers/CSS2DRenderer.js";
import { THREE } from "./three-common.js";

// A label layer over `stage` (sized + rendered with it); its element can be hidden as a whole.
export function createLabelLayer(stage) {
  const layer = new CSS2DRenderer();
  layer.domElement.className = "label-layer";
  stage.host.append(layer.domElement);
  stage.overlays.push(layer);
  return layer;
}

// Pin `element` at the top centre of `node`'s box.
export function attachLabel(node, element) {
  const box = new THREE.Box3().setFromObject(node);
  const top = new THREE.Vector3((box.min.x + box.max.x) / 2, box.max.y, (box.min.z + box.max.z) / 2);
  const label = new CSS2DObject(element);
  label.center.set(0.5, 1); // sits just above the object
  label.position.copy(node.worldToLocal(top));
  node.add(label);
  return label;
}
