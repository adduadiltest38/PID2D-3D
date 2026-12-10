"""Mesh builder shared by all parts: primitives are added to one bmesh, then written out as one object.

Pure geometry from numbers: no bpy.ops (no UI context needed in background mode), no text as code.
"""
import math

import bmesh
import bpy
from mathutils import Matrix, Vector

SEG = 24  # circle segments, small parts
SEG_BIG = 40  # vessels
UP = Vector((0, 0, 1))


def frame(u, w) -> Matrix:
    """3x3 rotation whose X = `u` (flow axis) and Z = `w` (stem / up); Y completes it."""
    u, w = Vector(u).normalized(), Vector(w).normalized()
    v = w.cross(u).normalized()
    w = u.cross(v).normalized()
    return Matrix((u, v, w)).transposed()


def align_z(direction) -> Matrix:
    """4x4 rotation taking +Z onto `direction`."""
    return UP.rotation_difference(Vector(direction).normalized()).to_matrix().to_4x4()


class Part:
    """One scene item = one mesh object; sub-shapes keep their own material slot."""

    def __init__(self):
        self.bm = bmesh.new()
        self.materials: list = []

    def _slot(self, mat) -> int:
        if mat not in self.materials:
            self.materials.append(mat)
        return self.materials.index(mat)

    def _finish(self, verts, mat, smooth: str) -> None:
        idx = self._slot(mat)
        for f in {f for v in verts for f in v.link_faces}:
            f.material_index = idx
            # "sides": only quads (cylinder walls) smooth, flat caps stay flat; "all": spheres
            f.smooth = smooth == "all" or (smooth == "sides" and len(f.verts) == 4)

    # --- primitives (matrix = placement in world space) ---------------------------------

    def cone(self, a, b, r1: float, r2: float, mat, seg: int = SEG) -> None:
        """Frustum from point `a` (radius r1) to point `b` (radius r2)."""
        a, b = Vector(a), Vector(b)
        d = b - a
        if d.length < 1e-6:
            return
        m = Matrix.Translation((a + b) / 2) @ align_z(d)
        out = bmesh.ops.create_cone(self.bm, cap_ends=True, cap_tris=False, segments=seg,
                                    radius1=max(r1, 1e-4), radius2=max(r2, 1e-4), depth=d.length, matrix=m)
        self._finish(out["verts"], mat, "sides")

    def cylinder(self, a, b, r: float, mat, seg: int = SEG) -> None:
        self.cone(a, b, r, r, mat, seg)

    def box(self, centre, size, mat, rot: Matrix | None = None) -> None:
        m = Matrix.Translation(centre) @ (rot.to_4x4() if rot is not None else Matrix.Identity(4))
        m = m @ Matrix.Diagonal((*[max(s, 1e-4) for s in size], 1))
        out = bmesh.ops.create_cube(self.bm, size=1.0, matrix=m)
        self._finish(out["verts"], mat, "none")

    def ellipsoid(self, centre, radii, mat, rot: Matrix | None = None, seg: int = SEG) -> None:
        m = Matrix.Translation(centre) @ (rot.to_4x4() if rot is not None else Matrix.Identity(4))
        m = m @ Matrix.Diagonal((*[max(r, 1e-4) for r in radii], 1))
        out = bmesh.ops.create_uvsphere(self.bm, u_segments=seg, v_segments=max(seg // 2, 6), radius=1.0, matrix=m)
        self._finish(out["verts"], mat, "all")

    def sphere(self, centre, r: float, mat, seg: int = SEG) -> None:
        self.ellipsoid(centre, (r, r, r), mat, seg=seg)

    def tube(self, rings: list[tuple], r: float, mat, seg: int = 16) -> None:
        """Swept circle along (point, tangent, normal) rings (geom.frames); capped ends."""
        if len(rings) < 2:
            return
        loops = []
        for p, t, n in rings:
            p, t, n = Vector(p), Vector(t), Vector(n)
            b = t.cross(n)
            loops.append([self.bm.verts.new(p + r * (math.cos(2 * math.pi * k / seg) * n
                                                     + math.sin(2 * math.pi * k / seg) * b)) for k in range(seg)])
        verts = [v for loop in loops for v in loop]
        for l0, l1 in zip(loops, loops[1:]):
            for k in range(seg):
                self.bm.faces.new((l0[k], l0[(k + 1) % seg], l1[(k + 1) % seg], l1[k]))
        self.bm.faces.new(list(reversed(loops[0])))
        self.bm.faces.new(loops[-1])
        self._finish(verts, mat, "sides")

    # --- output -----------------------------------------------------------------------------

    def to_object(self, name: str, collection, props: dict, origin=(0, 0, 0)) -> bpy.types.Object:
        """Mesh object with its pivot at `origin` (the item position); `props` become glTF extras."""
        bmesh.ops.recalc_face_normals(self.bm, faces=self.bm.faces)
        bmesh.ops.translate(self.bm, vec=-Vector(origin), verts=self.bm.verts)
        mesh = bpy.data.meshes.new(name)
        self.bm.to_mesh(mesh)
        self.bm.free()
        for mat in self.materials:
            mesh.materials.append(mat)
        obj = bpy.data.objects.new(name, mesh)
        obj.location = origin
        for k, v in props.items():  # exported as glTF node extras
            if v is not None:
                obj[k] = v
        collection.objects.link(obj)
        return obj
