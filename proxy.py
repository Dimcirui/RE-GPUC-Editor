"""Generate Proxy over Mesh: a low-poly proxy laid over the selected faces of a render mesh, as the game's proxies are, a
quad grid about 5 cm a side on the mesh's mid-surface, skinned with the mesh's own weights where each particle sits.

The grid is laid on a cylinder round the vertical axis, or round its own where the faces make a tube that lies flat (a
sleeve in a T pose) (rows along the axis, columns by angle round each row's centre, a ring unless the faces leave a gap) or on a plane (capes, panels: the faces' flattest
direction its normal, its outside where their normals face). Each grid point casts a ray across the faces, by
``surface``: OUTSIDE from outside inward, the first hit; MIDDLE the same, or the middle of it and the next one within
``project.THICK`` (an outside and its lining); INSIDE from the axis (or the plane's inside) outward, the first hit. A
point on
the grid's border that misses carries on from the two inside it; a cell with a corner that still misses is left out
(an opening, a slit). The proxy then goes through ``structure.from_mesh``, so it is an ordinary Part made from a mesh.

Maintenance constraints:
- The grid is laid in world space, +Z up, whichever way the armature's own axes point; ``lay`` returns the
  armature's space, as a Part's positions are.
- The faces are the mesh's own data at rest (no modifiers), so its selection is the one Edit Mode shows."""
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree

from . import project
from .modules import grid as lattice
from .modules import topology

EDGE = 0.05              # m: the proxy's edge, the game's RE4 proxies' median
GAP = np.radians(20)     # an empty arc this wide round the axis makes the cylinder open
FLAT = 0.35              # the faces are a plane when their thinnest spread is under this share of the next one
TUBE = 0.3               # the faces are a tube when their normals' spread along its axis is under this share of the next
SLOTS = 8                # skin bones kept per particle before structure.from_mesh trims to the game's
LEAST = 0.03             # a smaller share of a particle's skin is dropped: a neighbouring triangle's corner, not its own


def _faces(sources, arm, use_selection) -> tuple:
    """The faces to cover, in world space. Apply the fallback to all faces once across the selection, before reading
    skin weights."""
    meshes = []
    for src in sources:
        if src.mode == "EDIT":
            src.update_from_editmode()
        if len(src.data.polygons):
            sel = np.zeros(len(src.data.polygons), bool)
            if use_selection:
                src.data.polygons.foreach_get("select", sel)
            meshes.append((src, sel))
    if not meshes:
        raise ValueError("no faces to cover")
    selected = [(src, sel) for src, sel in meshes if sel.any()]
    meshes = selected or meshes
    names = sorted({g.name for src, _ in meshes for g in src.vertex_groups if g.name in arm.data.bones})
    columns = {name: k for k, name in enumerate(names)}
    points, triangles, weights = [], [], []
    offset = 0
    for src, sel in meshes:
        me = src.data
        me.calc_loop_triangles()
        tris = np.empty(3 * len(me.loop_triangles), np.int64)
        me.loop_triangles.foreach_get("vertices", tris)
        tris = tris.reshape(-1, 3)
        if selected:
            poly = np.empty(len(tris), np.int64)
            me.loop_triangles.foreach_get("polygon_index", poly)
            tris = tris[sel[poly]]
        ids, local = np.unique(tris, return_inverse=True)
        triangles.append(local.reshape(-1, 3) + offset)
        offset += len(ids)
        co = np.empty(3 * len(me.vertices), np.float32)
        me.vertices.foreach_get("co", co)
        m = np.array(src.matrix_world, float)
        points.append(co.reshape(-1, 3)[ids] @ m[:3, :3].T + m[:3, 3])
        col = {g.index: columns[g.name] for g in src.vertex_groups if g.name in columns}
        if not col:
            raise ValueError(f"{src.name} has no vertex group matching a bone of {arm.name}")
        w = np.zeros((len(ids), len(names)), np.float32)
        for i, v in enumerate(ids.tolist()):
            for ge in me.vertices[v].groups:
                k = col.get(ge.group)
                if k is not None:
                    w[i, k] = ge.weight
        weights.append(w)
    label = meshes[0][0].name if len(meshes) == 1 else f"{len(meshes)} meshes"
    return np.concatenate(points), np.concatenate(triangles), np.concatenate(weights), names, label


def _ray(bvh, outside, inward, reach, surface):
    """The point ``surface`` picks on the line from ``outside`` along ``inward`` (``reach`` long); (point, face
    normal), or (None, None)."""
    d = Vector(inward)
    if surface == "INSIDE":
        start, d = Vector(outside) + d * reach, -d
    else:
        start = Vector(outside)
    loc, nrm, _, _ = bvh.ray_cast(start, d, reach)
    if loc is None:
        return None, None
    p = np.array(loc)
    if surface == "MIDDLE":
        loc2, _, _, _ = bvh.ray_cast(loc + d * 1e-4, d, project.THICK)
        if loc2 is not None:
            p = (p + np.array(loc2)) / 2
    return p, np.array(nrm)


def _count(span, edge, least=2) -> int:
    return max(least, int(round(span / edge)) + 1)


def flat(pts) -> bool:
    """Whether the points spread as a plane rather than round an axis."""
    ev = np.linalg.eigvalsh(np.cov((pts - pts.mean(0)).T))
    return bool(np.sqrt(max(ev[0], 0.0) / max(ev[1], 1e-12)) < FLAT)


def _axis(co, tris, sure=True):
    """The way along a tube of faces (its normals all lie across it), towards its top (``_topward``). With ``sure``,
    None when they make no clear tube."""
    n = np.cross(co[tris[:, 1]] - co[tris[:, 0]], co[tris[:, 2]] - co[tris[:, 0]])
    area = np.linalg.norm(n, axis=1)
    n = n[area > 1e-12] / np.sqrt(area[area > 1e-12, None])      # squared, each face counts by its area
    ev, vec = np.linalg.eigh(n.T @ n)
    if sure and (ev[0] > TUBE * ev[1] or ev[1] < 0.15 * ev.sum()):
        return None
    return _topward(vec[:, 0], co)


def _topward(a, co) -> np.ndarray:
    """The unit axis ``a`` pointing up, or, where it lies flat, towards the body's middle."""
    mid = co.mean(0)
    top = a[2] if abs(a[2]) >= np.cos(lattice.TILT) else a @ np.array([-mid[0], -mid[1], 1.0])
    return a if top >= 0 else -a


def _turn(co, tris, axis) -> np.ndarray:
    """The rotation that stands the cylinder's axis up: ``axis`` AUTO (vertical, or a tube's own where it lies flat),
    ALONG (the faces' own at any tilt), or the world's X, Y or Z."""
    if axis == "AUTO":
        return lattice.upright(np.eye(3), _axis(co, tris))
    a = _axis(co, tris, False) if axis == "ALONG" else _topward(np.eye(3)["XYZ".index(axis)], co)
    return lattice.upright(np.eye(3), a, 0.0)


def _cylinder(bvh, pts, edge, surface) -> tuple:
    """Grid points (rows, cols, 3; NaN where a ray misses), hit normals, whether it is a ring."""
    z = pts[:, 2]
    top, bottom = float(z.max()), float(z.min())
    rows = _count(top - bottom, edge)
    hz = np.linspace(top, bottom, rows)
    centre = np.full((rows, 2), np.nan)
    for r, h in enumerate(hz):
        band = pts[np.abs(z - h) <= edge / 2, :2]
        if len(band):
            centre[r] = (band.min(0) + band.max(0)) / 2
    have = ~np.isnan(centre[:, 0])
    for k in range(2):
        centre[:, k] = np.interp(np.arange(rows), np.where(have)[0], centre[have, k])
    near = np.argmin(np.abs(z[:, None] - hz[None]), axis=1)
    rel = pts[:, :2] - centre[near]
    radius = float(np.median(np.linalg.norm(rel, axis=1)))
    ang = np.arctan2(rel[:, 1], rel[:, 0])
    bins = 72
    full = np.zeros(bins, bool)
    full[((ang + np.pi) / (2 * np.pi) * bins).astype(int) % bins] = True
    run, best, start = 0, 0, 0
    for k in range(2 * bins):                         # the widest empty arc, round the circle
        if full[k % bins]:
            run = 0
            continue
        run += 1
        if run > best:
            best, start = run, k - run + 1
    ring = best * 2 * np.pi / bins < GAP
    if ring:
        cols = max(3, int(round(2 * np.pi * radius / edge)))
        theta = -np.pi + 2 * np.pi * np.arange(cols) / cols
    else:
        a0 = -np.pi + (start + best) * 2 * np.pi / bins    # from the gap's end round to its start
        span = 2 * np.pi - best * 2 * np.pi / bins
        cols = _count(span * radius, edge)
        theta = a0 + np.linspace(0, span, cols)
    reach = 2 * float(np.linalg.norm(rel, axis=1).max()) + 0.5     # from outside to the axis, not past it
    co = np.full((rows, cols, 3), np.nan)
    nrm = np.zeros((rows, cols, 3))
    for r in range(rows):
        o = np.array((centre[r, 0], centre[r, 1], hz[r]))
        for c, t in enumerate(theta):
            out = np.array((np.cos(t), np.sin(t), 0.0))
            p, n = _ray(bvh, o + reach * out, -out, reach, surface)
            if p is not None:
                co[r, c], nrm[r, c] = p, n
    return co, nrm, ring


def _plane(bvh, pts, edge, surface, face_n) -> tuple:
    """Grid points (rows, cols, 3; NaN where a ray misses), hit normals, False (never a ring)."""
    mid = pts.mean(0)
    _, vec = np.linalg.eigh(np.cov((pts - mid).T))
    normal = vec[:, 0] * (1.0 if float(vec[:, 0] @ face_n) >= 0 else -1.0)    # toward the outside
    down = np.array([0.0, 0.0, -1.0]) - normal * -normal[2]
    if np.linalg.norm(down) < 0.3:                   # a level plane: down its longest spread
        down = vec[:, 2]
    down /= np.linalg.norm(down)
    across = np.cross(down, normal)
    u, v, d = (pts - mid) @ across, (pts - mid) @ down, (pts - mid) @ normal
    rows, cols = _count(np.ptp(v), edge), _count(np.ptp(u), edge)
    back = float(np.abs(d).max()) + 0.1
    co = np.full((rows, cols, 3), np.nan)
    nrm = np.zeros((rows, cols, 3))
    for r, vv in enumerate(np.linspace(v.min(), v.max(), rows)):
        for c, uu in enumerate(np.linspace(u.min(), u.max(), cols)):
            o = mid + uu * across + vv * down + back * normal
            p, n = _ray(bvh, o, -normal, 2 * back, surface)
            if p is not None:
                co[r, c], nrm[r, c] = p, n
    return co, nrm, False


def _extend(co, ring) -> np.ndarray:
    """A border point that misses, carried on from the two inside it (rows; columns too when open)."""
    co = co.copy()
    rows, cols = co.shape[:2]
    for _ in range(2):
        miss = np.isnan(co[..., 0])
        for r, c in zip(*np.where(miss)):
            for dr, dc in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                if (dr == 1 and r != 0) or (dr == -1 and r != rows - 1):
                    continue
                if dc and (ring or (dc == 1 and c != 0) or (dc == -1 and c != cols - 1)):
                    continue
                r1, c1, r2, c2 = r + dr, c + dc, r + 2 * dr, c + 2 * dc
                if not (0 <= r2 < rows and 0 <= c2 < cols):
                    continue
                if not (miss[r1, c1] or miss[r2, c2]):
                    co[r, c] = 2 * co[r1, c1] - co[r2, c2]
                    break
    return co


def lay(src, arm, edge=EDGE, kind="AUTO", surface="MIDDLE", *, others=(), use_selection=True, separate=False,
        axis="AUTO") -> dict:
    """Fit each piece in isolation so rays and skin samples cannot land on another piece."""
    co, tris, w, names, label = _faces([src, *others], arm, use_selection)
    inv = np.linalg.inv(np.array(arm.matrix_world, float))
    local = lambda p: p @ inv[:3, :3].T + inv[:3, 3]  # noqa: E731
    if not separate:
        g = _grid(co, tris, w, names, edge, kind, surface, axis)
        return dict(g, co=local(g["co"]), label=label)
    roots = topology.vertex_roots(len(co), tris.tolist())
    pieces = {}
    for i, root in enumerate(roots[tris[:, 0]]):
        pieces.setdefault(root, []).append(i)
    grids, faces = [], []
    offset = 0
    for i, indices in enumerate(pieces.values(), 1):
        ids, corner = np.unique(tris[indices], return_inverse=True)
        try:
            g = _grid(co[ids], corner.reshape(-1, 3), w[ids], names, edge, kind, surface, axis)
        except ValueError as e:
            raise ValueError(f"Piece {i} of {len(pieces)}: {e}") from e
        grids.append(g)
        faces.extend([v + offset for v in f] for f in g["faces"])
        offset += len(g["co"])
    return {"names": names, "faces": faces, "pieces": len(grids), "label": label,
            "co": local(np.concatenate([g["co"] for g in grids])),
            **{key: np.concatenate([g[key] for g in grids]) for key in ("face_uv", "weight")}}


def _grid(co, tris, w, names, edge, kind, surface, axis="AUTO"):
    pts = co
    bvh = BVHTree.FromPolygons(co.tolist(), tris.tolist(), all_triangles=True)
    round_ = not flat(pts) if kind == "AUTO" else kind == "CYLINDER"
    if round_:
        turn = _turn(co, tris, axis)
        turned = pts @ turn.T
        grid, hit_n, ring = _cylinder(BVHTree.FromPolygons(turned.tolist(), tris.tolist(), all_triangles=True), turned,
                                      edge, surface)
        grid, hit_n = grid @ turn, hit_n @ turn
    else:
        face_n = np.cross(co[tris[:, 1]] - co[tris[:, 0]], co[tris[:, 2]] - co[tris[:, 0]]).sum(0)
        grid, hit_n, ring = _plane(bvh, pts, edge, surface, face_n)
    grid = _extend(grid, ring)
    rows, cols = grid.shape[:2]
    ok = ~np.isnan(grid[..., 0])
    span = cols if ring else cols - 1
    cells = [(r, c) for r in range(rows - 1) for c in range(span)
             if ok[r, c] and ok[r + 1, c] and ok[r, (c + 1) % cols] and ok[r + 1, (c + 1) % cols]]
    if not cells:
        raise ValueError("the grid finds too little of its faces: select more faces or choose the other Shape")
    corners = lambda r, c: ((r, c), (r + 1, c), (r + 1, (c + 1) % cols), (r, (c + 1) % cols))  # noqa: E731
    used = sorted({p for r, c in cells for p in corners(r, c)})
    index = {p: k for k, p in enumerate(used)}
    pos = np.array([grid[p] for p in used])
    faces = [tuple(index[p] for p in corners(r, c)) for r, c in cells]
    out = 0.0                                          # wound so that the faces turn as the mesh's do
    for f in faces:
        a, b, c = pos[f[0]], pos[f[1]], pos[f[2]]
        out += float(np.dot(np.cross(b - a, c - a), sum(hit_n[used[i]] for i in f)))
    if out < 0:
        faces = [f[::-1] for f in faces]
    uv = lambda p, wrap: (((p[1] if not wrap else cols) / (cols if ring else cols - 1)),  # noqa: E731
                          1.0 - p[0] / (rows - 1))
    face_uv = []
    for (r, c), f in zip(cells, faces):
        cs = corners(r, c) if out >= 0 else corners(r, c)[::-1]
        face_uv += [uv(p, ring and p[1] == 0 and c == cols - 1) for p in cs]
    # the skin: the mesh's weights where each particle's nearest point on the faces lies
    weight = np.zeros((len(pos), len(names)))
    for i, p in enumerate(pos):
        loc, _, t, _ = bvh.find_nearest(Vector(p))
        a, b, c = (co[v] for v in tris[t])
        bary = _barycentric(np.array(loc), a, b, c)
        weight[i] = bary @ w[tris[t]]
    top = np.argsort(-weight, axis=1)[:, SLOTS:]
    np.put_along_axis(weight, top, 0.0, axis=1)
    weight /= np.maximum(weight.sum(1, keepdims=True), 1e-12)
    weight[weight < LEAST] = 0.0
    return {"co": pos, "faces": faces, "face_uv": np.array(face_uv, np.float32), "names": names,
            "weight": weight, "cylinder": round_, "ring": ring, "rows": rows, "cols": cols}


def _barycentric(p, a, b, c) -> np.ndarray:
    v0, v1, v2 = b - a, c - a, p - a
    d00, d01, d11, d20, d21 = v0 @ v0, v0 @ v1, v1 @ v1, v2 @ v0, v2 @ v1
    den = d00 * d11 - d01 * d01
    if abs(den) < 1e-18:
        return np.array([1.0, 0.0, 0.0])
    v = (d11 * d20 - d01 * d21) / den
    w = (d00 * d21 - d01 * d20) / den
    out = np.clip(np.array([1 - v - w, v, w]), 0.0, None)
    return out / max(out.sum(), 1e-12)


def part_from_render_mesh(src, coll, config=None, edge=EDGE, kind="AUTO", surface="MIDDLE", *,
                          others=(), use_selection=True, separate=False, axis="AUTO") -> tuple:
    """A new Part of the cloth over the selected faces of ``src`` (see the module). Returns (Part, notice); raises
    ``ValueError``."""
    import bpy
    from . import generate, structure
    arm = generate._armature(coll)
    if arm is None or arm.type != "ARMATURE":
        raise ValueError("the cloth has no armature")
    g = lay(src, arm, edge, kind, surface, others=others, use_selection=use_selection, separate=separate,
            axis=axis)
    me = bpy.data.meshes.new("gpuc_proxy")
    me.from_pydata(g["co"].tolist(), [], [list(f) for f in g["faces"]])
    layer = me.uv_layers.new(name="UVMap")
    layer.data.foreach_set("uv", g["face_uv"].ravel())
    tmp = bpy.data.objects.new("gpuc_proxy", me)
    tmp.matrix_world = arm.matrix_world
    coll.objects.link(tmp)
    try:
        for k, name in enumerate(g["names"]):
            idx = np.where(g["weight"][:, k] > 0)[0]
            if len(idx):
                vg = tmp.vertex_groups.new(name=name)
                for i in idx:
                    vg.add([int(i)], float(g["weight"][i, k]), "REPLACE")
        obj, text = structure.from_mesh(tmp, coll, config, label=g["label"])
        if g.get("pieces", 1) > 1:
            text += f". Fitted {g['pieces']} separate grids"
    finally:
        bpy.data.objects.remove(tmp)
        bpy.data.meshes.remove(me)
    return obj, text
