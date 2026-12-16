"""Take an editable imported Part's mesh, after its faces, rest positions or skin groups changed, as its new
structure: particles, faces, links and their tails, skin, normals and particle values.

Maintenance constraints:
- ``canon.PARTICLE_ID`` names the particle each vertex was; a vertex whose ID is out of range, or repeated and
  not the copy nearest the particle's last position, is a new particle. Kept particles keep their file index
  (``src``, which the export's driven joints follow), exact values, skin and link tails; welds follow them too.
- Links come from the faces (``topology.links_of``, the diagonals' bend links as Diagonal Bend gives them); the
  links the faces did not give before stay while both their particles do, and the ones they gave that the Part
  did not hold stay away, a diagonal's bend link too. Diagonal Bend set again gives every diagonal's bend link or
  none (``set_diagonal_bend``), Long Diagonal Bend every two diagonals' in line or none. An edge may have more than two
  faces. A new link takes the commonest tail of its shape on the Part,
  a new triangle the export's tangent flags for its UVs (``gpuc_build.tangent_flags``).
- Every change ends in ``canon.build_mesh``, which numbers the particles again."""
import collections

import numpy as np

from . import canon, reference, weld
from .modules import gpuc_build, gpuc_params as gp, grid, topology


def _read(obj) -> tuple:
    """(rest positions, faces, face corner UVs, particle IDs) of the mesh; raises ``ValueError`` when the faces are
    no cloth."""
    me = obj.data
    n = len(me.vertices)
    co = np.empty(3 * n, np.float32)
    me.vertices.foreach_get("co", co)
    sizes = np.empty(len(me.polygons), np.int32)
    starts = np.empty(len(me.polygons), np.int32)
    me.polygons.foreach_get("loop_total", sizes)
    me.polygons.foreach_get("loop_start", starts)
    loops = np.empty(len(me.loops), np.int32)
    me.loops.foreach_get("vertex_index", loops)
    if not len(sizes):
        raise ValueError("the Part has no faces")
    if (sizes > 4).any():
        k = int((sizes > 4).sum())
        raise ValueError(f"{k} face{'s have' if k > 1 else ' has'} more than 4 corners: split them into quads or "
                         f"triangles")
    uv_layer = me.uv_layers.get(canon.UV_LAYER) or (me.uv_layers[0] if me.uv_layers else None)
    uv = np.zeros(2 * len(me.loops), np.float32)
    if uv_layer is not None:
        uv_layer.data.foreach_get("uv", uv)
    uv = uv.reshape(-1, 2)
    faces = [tuple(int(v) for v in loops[s:s + k]) for s, k in zip(starts, sizes)]
    face_uv = np.concatenate([uv[s:s + k] for s, k in zip(starts, sizes)])
    attr = me.attributes.get(canon.PARTICLE_ID)
    ids = np.full(n, -1, np.int64)
    if attr is not None and attr.domain == "POINT" and attr.data_type == "INT":
        got = np.empty(n, np.int32)
        attr.data.foreach_get("value", got)
        ids = got.astype(np.int64)
    return co.reshape(-1, 3), faces, face_uv, ids


def _n(k: int, word: str) -> str:
    return f"{k} {word}{'' if k == 1 else 's'}"


def _tidy(obj) -> list:
    """Make an edited mesh a cloth where that is plain: faces of more than 4 corners split into triangles, a face on
    another's corners and particles on no face removed, and a particle without skin weights given its neighbours'
    (repeated outwards). Returns what was done, for the notice; object mode."""
    import bmesh
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    done = []
    big = [f for f in bm.faces if len(f.verts) > 4]
    if big:
        bmesh.ops.triangulate(bm, faces=big)
        done.append(f"{_n(len(big), 'face')} of more than 4 corners split into triangles")
    bm.verts.index_update()
    seen, twins = set(), []
    for f in bm.faces:
        key = frozenset(v.index for v in f.verts)
        if key in seen:
            twins.append(f)
        seen.add(key)
    if twins:
        bmesh.ops.delete(bm, geom=twins, context="FACES_ONLY")
        done.append(f"{_n(len(twins), 'face')} on another's corners removed")
    loose = [v for v in bm.verts if not v.link_faces]
    if loose:
        bmesh.ops.delete(bm, geom=loose, context="VERTS")
        done.append(f"{_n(len(loose), 'particle')} on no face removed")
    bones = {obj.vertex_groups[n].index for n in canon.skin_group_names(obj) if n in obj.vertex_groups}
    layer = bm.verts.layers.deform.active
    filled = 0
    if bones and layer is not None:
        def skin(v):
            return {k: w for k, w in v[layer].items() if k in bones and w > 0}
        bare = [v for v in bm.verts if not skin(v)]
        while bare:
            got = {}
            for v in bare:
                near = [s for s in (skin(e.other_vert(v)) for e in v.link_edges) if s]
                if near:
                    total = collections.Counter()
                    for s in near:
                        total.update({k: w / len(near) for k, w in s.items()})
                    got[v] = total
            if not got:
                break
            for v, total in got.items():
                for k, w in total.items():
                    v[layer][k] = w
            filled += len(got)
            bare = [v for v in bare if v not in got]
    if filled:
        done.append(f"{_n(filled, 'particle')} without skin weights took the neighbours' weights")
    if done:
        bm.to_mesh(obj.data)
        obj.data.update()
    bm.free()
    return done


def _check(n, faces, co) -> None:
    used = {v for f in faces for v in f}
    if len(used) != n:
        raise ValueError(f"{n - len(used)} particles are on no face: delete them or give them faces")
    if len({frozenset(f) for f in faces}) != len(faces):
        raise ValueError("two faces share all their corners")
    try:
        gpuc_build.validate_geometry(co, topology.triangles(faces, np.zeros((sum(map(len, faces)), 2)))[0])
    except ValueError as e:
        raise ValueError(f"{e} (merge or move those particles)") from e


def _kept(ids, co, old_co) -> np.ndarray:
    """The particle each vertex keeps, -1 for a new one."""
    keep = np.full(len(ids), -1, np.int64)
    by_id = collections.defaultdict(list)
    for v, i in enumerate(ids):
        if 0 <= i < len(old_co):
            by_id[int(i)].append(v)
    for i, vs in by_id.items():
        keep[min(vs, key=lambda v: float(np.linalg.norm(co[v] - old_co[i])))] = i
    return keep


def _u8(w, total: int) -> np.ndarray:
    """Weights in 255ths summing to ``total``, the rounding left to the heaviest."""
    u8 = np.floor(np.asarray(w, float) / w.sum() * total + 0.5).astype(int)
    u8[int(np.argmax(u8))] += total - int(u8.sum())
    return u8


def normalize_skin(obj, only=None) -> tuple:
    """Normalize the bone groups of an editable Part as the export takes them: each vertex keeps its heaviest
    weights up to the Part's skin slots, summing to 1 in 255ths; locked groups keep theirs and the others share
    what is left. ``only``: the vertex indices to change, else all. Returns (vertices changed, weights removed,
    vertices with no skin weight)."""
    d = canon.load(obj)
    slots = d["skin"].shape[1]
    names, w = canon.skin_groups(obj)
    groups = [obj.vertex_groups[n] for n in names]
    locked = np.array([g.lock_weight for g in groups], bool)
    changed = removed = empty = 0
    for v in (range(len(w)) if only is None else only):
        row = w[v]
        fixed = [k for k in np.flatnonzero(row > 0) if locked[k]]
        free = [k for k in np.argsort(-row, kind="stable") if row[k] > 0 and not locked[k]]
        keep = free[:max(slots - len(fixed), 0)]
        total = 255 - int(round(row[fixed].sum() * 255))
        if not keep or total <= 0:
            empty += not fixed and not free
            drop = free
            new = {}
        else:
            drop = free[len(keep):]
            new = dict(zip(keep, _u8(row[keep], total) / 255.0))
        hit = bool(drop)
        for k in drop:
            groups[k].remove([v])
        for k, x in new.items():
            if x <= 0:
                groups[k].remove([v])
                removed += 1
                hit = True
            elif abs(x - row[k]) > 1e-6:
                groups[k].add([v], float(x), "REPLACE")
                hit = True
        removed += len(drop)
        changed += hit
    return changed, removed, empty


def _skin(obj, keep, old, slots, skip=()) -> tuple:
    """(bone names, skin as indices into them, weights in 255ths): kept particles whose groups still hold their
    weights keep them exactly, and those left with none keep their last. ``skip``: groups left out."""
    names, w = canon.skin_groups(obj)
    if skip:
        cols = [k for k, n in enumerate(names) if n not in skip]
        names, w = [names[k] for k in cols], w[:, cols]
    have = canon.skin_dense(old)
    rows = []
    for v in range(len(w)):
        i = keep[v]
        if i >= 0:
            mine = {name: have[i, k] for k, name in enumerate(old["nodes"]) if have[i, k] > 0}
            now = {names[k]: w[v, k] for k in np.flatnonzero(w[v] > 0)}
            if mine.keys() == now.keys() and all(abs(mine[b] - now[b]) <= 0.5 / 255 for b in mine):
                rows.append([(old["nodes"][old["skin"][i, k]], int(round(old["skin_w"][i, k] * 255)))
                             for k in range(old["skin"].shape[1]) if old["skin_w"][i, k] > 0])
                continue
        order = [k for k in np.argsort(-w[v], kind="stable") if w[v, k] > 0][:slots]
        if not order and i >= 0:                       # its weights all wiped: it keeps its last skin
            rows.append([(old["nodes"][old["skin"][i, k]], int(round(old["skin_w"][i, k] * 255)))
                         for k in range(old["skin"].shape[1]) if old["skin_w"][i, k] > 0])
            continue
        if not order:
            raise ValueError(f"particle {v} has no skin weights: paint it in a bone's group")
        rows.append([(names[k], int(u)) for k, u in zip(order, _u8(w[v, order], 255)) if u > 0])
    used = sorted({b for row in rows for b, _ in row})
    at = {b: k for k, b in enumerate(used)}
    skin = np.zeros((len(rows), slots), np.int64)
    skin_w = np.zeros((len(rows), slots), np.float32)
    for v, row in enumerate(rows):
        for k, (b, u) in enumerate(row):
            skin[v, k], skin_w[v, k] = at[b], u / 255.0
    return used, skin, skin_w


def _game_space(co, arm) -> np.ndarray:
    """The points ``co``, in the armature's space, turned into game space (y up), where ``gpuc_build.direction``
    tells vertical links from ring links. Without an armature (a file imported without a mesh) they are in game
    space already."""
    if arm is None:
        return np.asarray(co, float)
    from . import fileio
    return np.asarray(co, float) @ (fileio.ROTATE_BACK @ np.array(arm.matrix_world, float))[:3, :3].T


def _links(obj, faces, co, keep, old) -> tuple:
    """(links (a, b, type, shape), their tails, whether each tail is its own) of the faces; a link both of whose
    particles are kept, between them before too, keeps its tail and whether it is its own; a new one takes its
    shape's tail on the Part. A link the old faces did not give (one its file adds) stays while both its
    particles do, and one they gave that the Part did not hold stays away between the same two."""
    bend, long = obj.ree_gpuc_part.diagonal_bend, obj.ree_gpuc_part.long_bend
    ln = topology.links_of(faces, bend, long)
    before = {(min(int(a), int(b)), max(int(a), int(b)), int(t)): (int(s), tuple(map(float, tail)), bool(own))
              for (a, b, t, s), tail, own in zip(old["links"], old["tails"], old["own"])}
    shape_tail = [getattr(obj.ree_gpuc_part, n).tail() for n in gp.SHAPES]
    game = _game_space(co, canon.skin_armature(obj))
    out, tails, owns = [], [], []
    for a, b, t in ln.tolist():
        ka, kb = keep[a], keep[b]
        was = before.get((min(ka, kb), max(ka, kb), t)) if ka >= 0 and kb >= 0 else None
        if was is not None:
            shape, tail, own = was
        else:
            shape = 2 if t == 1 else 3 if t != 0 else (0 if gpuc_build.direction(game[a], game[b]) == "vert" else 1)
            tail, own = shape_tail[shape], False
        out.append((a, b, t, shape))
        tails.append(tail)
        owns.append(own)
    if old.get("faces") is not None:
        now = {k: v for v, k in enumerate(keep) if k >= 0}
        gone = set()
        for a, b, t in topology.missing_links(old["faces"], old["links"], bend, long):
            if a in now and b in now:
                gone.add((min(now[a], now[b]), max(now[a], now[b]), t))
        if gone:
            kept = [k for k, (a, b, t, _) in enumerate(out) if (min(a, b), max(a, b), t) not in gone]
            out, tails, owns = [out[k] for k in kept], [tails[k] for k in kept], [owns[k] for k in kept]
        made = {(int(a), int(b), int(t)) for a, b, t, _ in out}
        for a, b, t in sorted(topology.extra_links(old["faces"], old["links"], bend, long)):
            if a in now and b in now:
                na, nb = sorted((now[a], now[b]))
                if (na, nb, t) not in made:
                    shape, tail, own = before[(a, b, t)]
                    out.append((na, nb, t, shape))
                    tails.append(tail)
                    owns.append(own)
    return (np.asarray(out, np.int64).reshape(-1, 4), np.asarray(tails, np.float32).reshape(-1, 4),
            np.asarray(owns, bool))


def set_diagonal_bend(obj, long: bool = False) -> None:
    """A Part with faces that does not follow its bones, after Diagonal Bend (``long``: Long Diagonal Bend) is set:
    every quad diagonal (two in line) gets its bend link, at the Bend shape's tail, or loses it; its other links
    stay. The export then writes its file again."""
    if not canon.locked(obj):
        return
    d = canon.load(obj)
    if d.get("faces") is None:
        return
    bends = topology.long_bends(d["faces"]) if long else topology.diagonal_bends(d["faces"])
    held = [(min(int(a), int(b)), max(int(a), int(b)), int(t)) for a, b, t, _ in d["links"]]
    if obj.ree_gpuc_part.long_bend if long else obj.ree_gpuc_part.diagonal_bend:
        add = sorted(bends - set(held))
        keep = np.arange(len(held))
    else:
        add = []
        keep = np.flatnonzero([k not in bends for k in held])
    if not add and len(keep) == len(held):
        return
    tail = getattr(obj.ree_gpuc_part, gp.SHAPES[3]).tail()
    canon.store(obj, {**d, "links": np.vstack([d["links"][keep], np.asarray([(a, b, t, 3) for a, b, t in add],
                                                                            np.int64).reshape(-1, 4)]),
                      "tails": np.vstack([d["tails"][keep], np.tile(np.float32(tail), (len(add), 1))]),
                      "own": np.concatenate([d["own"][keep], np.zeros(len(add), bool)]), "edited": True})
    from . import sim
    sim.invalidate(obj)


def _values(obj, keep, old) -> dict:
    """Each particle value from its group; a kept particle whose weight is unchanged keeps its exact value."""
    weights = canon.group_weights(obj, len(keep))
    out = {}
    for f in canon.FIELD_NAMES:
        w = weights[f]
        was = canon.mapping_weights(obj, f, old)
        v = np.full(len(keep), canon.DEFAULTS[f], np.float32)
        for i in range(len(keep)):
            k = keep[i]
            if w is not None and not np.isnan(w[i]) and not (k >= 0 and np.float32(w[i]) == was[k]):
                v[i] = canon.to_value(obj, f, [w[i]])[0]
            elif k >= 0:
                v[i] = old[f][k]
        out[f] = v
    return out


def _tri_flags(faces, face_uv, tris, keep, old) -> list:
    """Each triangle's tangent flags: a triangle of kept particles that was one keeps its flags; any other takes
    the export's flags for a new triangle."""
    corners, at = [], 0
    for f in faces:
        corners.append([tuple(map(float, p)) for p in np.clip(face_uv[at:at + len(f)], 0.0, 1.0)])
        at += len(f)
    fresh = gpuc_build.tangent_flags(faces, corners)
    was = topology.carry_flags(topology.triangles(old["faces"], old["face_uv"])[0].tolist(), old["tri_flags"],
                               keep[tris].tolist())
    return [f if f is not None else x for f, x in zip(was, fresh)]


def _welds(obj, keep) -> int:
    """Move the welds of the Part onto its kept particles; return how many pairs were dropped."""
    coll = reference.cloth_of(obj)
    new = {int(k): v for v, k in enumerate(keep) if k >= 0}
    dropped = 0
    for w in weld.objects(coll):
        a, b = w.ree_gpuc_weld.part_a, w.ree_gpuc_weld.part_b
        if obj not in (a, b) or weld.PAIRS_KEY not in w.keys():
            continue
        flat = list(w[weld.PAIRS_KEY])
        names = list(w.get(weld.BONES_KEY, ()))
        out, kept = [], []
        for k, (ia, ib) in enumerate(zip(flat[0::2], flat[1::2])):
            ia = new.get(int(ia), -1) if a == obj else int(ia)
            ib = new.get(int(ib), -1) if b == obj else int(ib)
            if ia < 0 or ib < 0:
                dropped += 1
                continue
            out += [ia, ib]
            kept += names[k:k + 1]
        w[weld.PAIRS_KEY] = out
        if names:
            w[weld.BONES_KEY] = kept
    return dropped


def _game_slots(obj, coll=None) -> int:
    from . import props
    from .modules import gpuc
    head = props.header(coll if coll is not None else reference.cloth_of(obj))
    layout = gpuc.LAYOUTS.get(int(head.ree_gpuc_header.game[1:])) if head is not None else None
    return gpuc.skin_slots(layout) if layout is not None else 8


def edit_as_mesh(obj) -> None:
    """Stop a Part following its bone grid, so that it takes topology and skin edits: its mesh as it is, its skin
    widened to the game's slots in 255ths, in one group per bone. The grid stays, with the values of now, for
    ``back_to_bones``; its welds keep their pairs."""
    from . import fileio
    canon.restore(obj)
    if not canon.attached(obj):
        raise ValueError(f"{obj.name} does not follow its bones")
    d = canon.load(obj)                               # the skin it has: its grid's, or the file's (FILE_SKIN_KEY)
    idx, u8 = fileio.grid_skin(d, max(_game_slots(obj), d["skin"].shape[1]))
    pairs = []                         # (weld, its pairs, their bones when both Parts follow their bones)
    for w in weld.objects(reference.cloth_of(obj)):
        a, b = w.ree_gpuc_weld.part_a, w.ree_gpuc_weld.part_b
        if obj in (a, b) and not weld.problems(w):
            names = None
            if canon.attached(a) and canon.attached(b) and not (canon.file_part(a) or canon.file_part(b)):
                # the order weld.shared_pairs gives
                names = sorted(set(weld.node_particles(weld._layout(a))) & set(weld.node_particles(weld._layout(b))))
            pairs.append((w, weld.pairs(w), names))
    c, r = obj[canon.KEY], obj[canon.RECIPE_KEY]
    for f in canon.FIELD_NAMES:                       # the grid's values to go back to
        r[f] = list(c[f])
    c["skin"] = [int(x) for x in idx.ravel()]
    c["skin_w"] = [float(x) for x in (u8 / 255.0).ravel()]
    del obj[canon.ATTACHED_KEY]
    for w, p, names in pairs:
        w[weld.PAIRS_KEY] = [int(i) for pair in p for i in pair]
        if names is not None:
            w[weld.BONES_KEY] = names
    canon.build_mesh(obj)
    from . import follow, sim
    follow.record(obj)                               # its particles are placed for the bones as they are now
    sim.invalidate(obj)


def back_to_bones(obj) -> None:
    """Make a Part edited as a mesh follow its bone grid again, its edits dropped: the grid's values and settings
    from when it was edited as a mesh are back."""
    if not canon.from_bones(obj):
        raise ValueError(f"{obj.name} was not made from bones")
    g = canon.recipe(obj)
    if canon.MAPPING_KEY in obj.keys():
        del obj[canon.MAPPING_KEY]
    canon.store(obj, g)
    canon.fit_ranges(obj, canon.load(obj))
    canon.build_mesh(obj)
    for w in weld.objects(reference.cloth_of(obj)):
        a, b = w.ree_gpuc_weld.part_a, w.ree_gpuc_weld.part_b
        if obj in (a, b) and canon.attached(a) and canon.attached(b):
            for key in (weld.PAIRS_KEY, weld.BONES_KEY):
                if key in w.keys():
                    del w[key]
    from . import sim
    sim.invalidate(obj)


CHANGED = "Differs from the file ("        # starts the notice of a Part attached though its grid changes it


def attach_to_bones(obj, force: bool = False) -> str:
    """Make a Part imported from its file follow a bone grid found for it (``fileio._recognise``): its particles
    keep their places as offsets from the bones, its values, skin and link tails stay. Returns the notice; raises
    ``ValueError`` (the Part left as it was) when no grid of the armature's bones makes the same mesh. ``force``
    keeps a grid that changes the Part, the notice then starting with ``CHANGED``."""
    from . import fileio, generate, props
    coll = reference.cloth_of(obj)
    if not canon.file_part(obj) or canon.attached(obj) or not fileio.keeps_structure(coll):
        raise ValueError("only a Part imported from its file is attached to bones")
    if canon.edited(obj):
        raise ValueError("its particles or faces were edited: import the file again to attach it")
    arm = canon.skin_armature(obj)
    if arm is None:
        raise ValueError("it has no armature")
    old = canon.load(obj)
    if any(n.startswith("#") or n not in arm.data.bones for n in old["nodes"]):
        raise ValueError("its skin names bones the armature lacks: import it with the mesh collection")
    f = fileio.file_parts(fileio.stored_file(coll))
    if props.is_re4(coll):                               # its skin by place in the mesh's remap: as armature bones
        names = [b.name for b in arm.data.bones]
        remap = list(props.header(coll).get(fileio.RE4_REMAP_KEY, ()))
        if not remap or any(n not in names for n in remap):
            raise ValueError("its skin names bones the armature lacks: import it with the mesh collection")
        lut = np.array([names.index(n) for n in remap], np.int64)
        f = {**f, "skin": np.where(f["skin"] >= 0, lut[np.clip(f["skin"], 0, len(lut) - 1)], -1)}
    i = int(obj[canon.FILE_KEY])
    piece = np.asarray(old["src"], np.int64) if canon.FILE_PIECE_KEY in obj.keys() else None
    if piece is not None:                                # a piece of the part: its particles alone
        f, i = fileio.piece_file(f, i, piece), 0
    sel = np.where(f["part_of"] == i)[0]
    lay, links, gl = fileio._recognise(f, i, [b.name for b in arm.data.bones], fileio.ancestors(arm),
                                       fileio.bone_heads(arm))
    if lay is None:
        raise ValueError(links)
    order = np.asarray(lay.pop("order"), np.int64)       # the file part's particle for each of the grid's
    to = np.empty(len(order), np.int64)
    to[order] = np.arange(len(order))
    old_file = old
    old = _reordered(old, order, to)
    p = obj.ree_gpuc_part
    keys = (canon.KEY, canon.EDITED_KEY, canon.OVERRIDES_KEY, canon.MAPPING_KEY, canon.LINK_EDITS_KEY)
    saved = {k: obj[k].to_dict() if hasattr(obj[k], "to_dict") else list(obj[k]) for k in keys if k in obj.keys()}
    if canon.LINK_EDITS_KEY in obj.keys():               # the grid takes the file's links
        del obj[canon.LINK_EDITS_KEY]
    grid_props = ("rows", "cols", "closed", "sub_rows", "sub_cols")
    settings = {"other_diagonal": p.other_diagonal, "diagonal_bend": p.diagonal_bend, "long_bend": p.long_bend,
                "link_preset": p.link_preset,
                "root_joint": p.root_joint, **{k: getattr(p, k) for k in grid_props}}
    tails = {s: tuple(getattr(getattr(p, s), n) for n in ("k", "k2", "lo", "hi", "conditional")) for s in gp.SHAPES}
    own = {(int(min(to[a], to[b])), int(max(to[a], to[b])), int(t)): gp.tail_bytes(*map(float, tail))
           for (a, b, t, _), tail in zip(canon.links(old_file), canon.link_tails(obj, old_file))}

    def undo():
        for k in (canon.RECIPE_KEY, canon.ATTACHED_KEY, canon.FILE_GRID_KEY, canon.FILE_ORDER_KEY,
                  canon.FILE_SKIN_KEY, canon.FILE_SPLIT_KEY) + keys:
            if k in obj.keys():
                del obj[k]
        for k, v in saved.items():
            obj[k] = v
        p.other_diagonal, p.diagonal_bend = settings["other_diagonal"], settings["diagonal_bend"]
        p.long_bend = settings["long_bend"]
        p.link_preset = settings["link_preset"]
        for k in grid_props:
            setattr(p, k, settings[k])
        p.root_joint = settings["root_joint"]
        for s, (k, k2, lo, hi, cond) in tails.items():
            t = getattr(p, s)
            t.k, t.k2, t.lo, t.hi, t.conditional = k, k2, lo, hi, cond
        for k in keys:                       # the tail callbacks above marked shapes again
            if k in obj.keys():
                del obj[k]
        for k, v in saved.items():
            obj[k] = v
        canon.build_mesh(obj)

    try:
        node_co = generate.heads(arm, lay["nodes"])
        lay["centre"] = grid.order_columns(generate.tops(node_co, lay["node_cols"]),
                                         "CLOSED" if lay["closed"] else "OPEN")[2]
        lay["skin_style"] = min(("HEADS", "SEGMENTS"), key=lambda style: _skin_gap(
            generate._particles({**lay, "skin_style": style}, node_co), lay["nodes"], old))
        lay.update(generate._particles(lay, node_co))
        p.other_diagonal = fileio._other_diagonal(f, sel, {**lay, "order": order})
        for k in grid_props:
            setattr(p, k, lay[k])
        obj[canon.FILE_GRID_KEY] = canon.file_grid_key(lay)
        if piece is not None:                           # each particle's index in the file part
            obj[canon.FILE_ORDER_KEY] = piece[order].tolist()
        elif (order != np.arange(len(order))).any():
            obj[canon.FILE_ORDER_KEY] = order.tolist()
        if not p.root_joint:                 # the bone a Part made from these chains takes, unused till ticked
            first = next(n for n in lay["nodes"] if n)
            parent = arm.data.bones[first].parent
            p.root_joint = parent.name if parent is not None else first
        p.diagonal_bend, p.long_bend = lay["diagonal_bend"], lay.get("long_bend", False)
        count = collections.defaultdict(collections.Counter)
        for a, b, t, s in gl:
            count[gp.SHAPES[s]][own[(int(a), int(b), int(t))]] += 1
        common = {s: gp.tail_values(c.most_common(1)[0][0]) for s, c in count.items()}
        for s, (k, k2, lo, hi) in common.items():
            t = getattr(p, s)
            t.k, t.k2, t.lo, t.hi = k, k2, lo, min(hi, props.HI_MAX)
            t.conditional = gp.tail_bytes(k, k2, lo, hi) != gp.tail_bytes(k, 1.0, 1.0, 1.0)
        p.link_preset = fileio._preset_of(p)
        values = {k: v[order] for k, v in canon.values(obj, old_file).items()}
        d = {**lay, "tile": old["tile"], **values}
        d["base_co"] = canon.f32(lay["co"])
        d["rest_offset"] = old["co"] - d["base_co"]
        canon.store(obj, d)
        default = [common.get(s, (0.0, 1.0, 1.0, 1.0)) for s in gp.SHAPES]
        canon.set_overrides(obj, canon.recipe(obj), [gp.tail_values(own[(int(a), int(b), int(t))])
                                                     for a, b, t, _ in gl], default)
        canon.rebake(obj)
        canon.build_mesh(obj)
        new = canon.load(obj)
        why = _attach_differences(obj, old, new, own)
        if why == "triangles":               # the file's quad splits are kept while the Part keeps its file's grid
            split = _file_splits(obj, old)
            if split:
                obj[canon.FILE_SPLIT_KEY] = split
                canon.rebake(obj)
                canon.build_mesh(obj)
                new = canon.load(obj)
                why = _attach_differences(obj, old, new, own)
        if why == "skin":                    # the file's skin is kept while the Part keeps its file's grid
            obj[canon.FILE_SKIN_KEY] = {"style": lay["skin_style"], "nodes": list(old["nodes"]),
                                        "skin": [int(x) for x in old["skin"].ravel()],
                                        "skin_w": [float(x) for x in canon.f32(old["skin_w"]).ravel()]}
            canon.rebake(obj)
            canon.build_mesh(obj)
            new = canon.load(obj)
            why = _attach_differences(obj, old, new, own)
    except Exception:
        undo()
        raise
    if why and not force:
        undo()
        raise ValueError(f"its bone grid would change it ({why})")
    _renumber_welds(obj, coll, to)
    loose = _name_weld_bones(obj, coll)
    from . import sim
    sim.invalidate(obj)
    text = "Follows its bones: Regenerate rebuilds it from them, Edit as Mesh stops it following them"
    if why:
        text = f"{CHANGED}{why}). " + text
    if loose:
        text += f"; {loose} welds hold particles between its bones and stop at a change of density"
    return text


def _skin_gap(grid_data, nodes, old) -> float:
    """How far a bone grid's skin (``generate._particles``) is from a Part's: the weight moved, summed over its
    particles."""
    total = 0.0
    for i in range(len(old["skin"])):
        mine = collections.Counter()
        for j, w in zip(grid_data["skin"][i], grid_data["skin_w"][i]):
            if w > 0 and nodes[int(j)]:
                mine[nodes[int(j)]] += float(w)
        theirs = collections.Counter()
        for j, w in zip(old["skin"][i], old["skin_w"][i]):
            if w > 0:
                theirs[old["nodes"][int(j)]] += float(w)
        total += sum(abs(mine[b] - theirs[b]) for b in set(mine) | set(theirs))
    return total


def _file_splits(obj, old) -> list:
    """The quads of a Part just attached to bones that its file splits at the other diagonal (``canon._bake``);
    [] when its file's triangles are not its quads split one way or the other."""
    from . import fileio
    quads, _ = fileio.grid_faces(obj, canon.recipe(obj), obj.ree_gpuc_part.armature)
    have = {tuple(sorted(t)) for t in np.asarray(old["tris"]).tolist()}
    out = []
    for k, (a, b, c, d) in enumerate(quads):
        if tuple(sorted((a, b, c))) in have and tuple(sorted((a, c, d))) in have:
            continue
        if tuple(sorted((a, b, d))) in have and tuple(sorted((b, c, d))) in have:
            out.append(k)
            continue
        return []
    return out


def _reordered(d: dict, order, to) -> dict:
    """A locked Part's data with its particles in another order (``order``: the old index of each, ``to`` its
    inverse)."""
    out = dict(d)
    for k in ("co", "skin", "skin_w", "normal", "src", *canon.FIELD_NAMES):
        if d.get(k) is not None:
            out[k] = np.asarray(d[k])[order]
    out["tris"] = to[np.asarray(d["tris"], np.int64)]
    if d.get("faces") is not None:
        out["faces"] = [tuple(int(to[v]) for v in fc) for fc in d["faces"]]
    ln = np.asarray(d["links"], np.int64).copy()
    a, b = to[ln[:, 0]], to[ln[:, 1]]
    ln[:, 0], ln[:, 1] = np.minimum(a, b), np.maximum(a, b)
    out["links"] = ln
    return out


def _renumber_welds(obj, coll, to) -> None:
    """Give the welds holding a Part's particles their new indices (``to``: the new index of each old one)."""
    if (to == np.arange(len(to))).all():
        return
    for w in weld.objects(coll):
        a, b = w.ree_gpuc_weld.part_a, w.ree_gpuc_weld.part_b
        if obj not in (a, b) or weld.PAIRS_KEY not in w.keys():
            continue
        flat = [int(x) for x in w[weld.PAIRS_KEY]]
        for k in range(0 if a == obj else 1, len(flat), 2):
            flat[k] = int(to[flat[k]])
        if a == obj and b == obj:
            flat = [int(to[x]) for x in w[weld.PAIRS_KEY]]
        w[weld.PAIRS_KEY] = flat


def _name_weld_bones(obj, coll) -> int:
    """Give each welded pair of a Part just attached to bones the bone of its particle there (``weld.BONES_KEY``),
    so the pair follows the Part regenerated; return how many welds hold a particle that is no bone's."""
    node = {v: k for k, v in weld.node_particles(weld._layout(obj)).items()}
    loose = 0
    for w in weld.objects(coll):
        a, b = w.ree_gpuc_weld.part_a, w.ree_gpuc_weld.part_b
        if obj not in (a, b) or weld.PAIRS_KEY not in w.keys():
            continue
        flat = list(w[weld.PAIRS_KEY])
        mine = [int(x) for x in (flat[0::2] if a == obj else flat[1::2])]
        names = [node.get(i) for i in mine]
        have = list(w.get(weld.BONES_KEY, ()))
        if None in names or (have and have != names):
            loose += 1
            continue
        w[weld.BONES_KEY] = names
    return loose


def _attach_differences(obj, old, new, own) -> str:
    """How a Part attached to bones differs from what it was: triangles, links and their tails, rest positions,
    skin as exported; "" when it does not."""
    from . import fileio
    tri = lambda d: {tuple(sorted(t)) for t in d["tris"].tolist()}  # noqa: E731
    if tri(old) != tri(new):
        return "triangles"
    now = {(int(a), int(b), int(t)): gp.tail_bytes(*map(float, tail))
           for (a, b, t, _), tail in zip(canon.links(new), canon.link_tails(obj, new))}
    if set(now) != set(own):
        return "links"
    if now != own:
        return "link tails"
    far = float(np.linalg.norm(new["co"] - old["co"], axis=1).max())
    if far > 1e-5:
        return f"rest positions by {far * 1000:.2f} mm"
    geo = fileio._part_geometry(obj, new, None)
    skin = lambda d, idx, u8: [{d["nodes"][j]: int(u) for j, u in zip(r, w) if u} for r, w in zip(idx, u8)]  # noqa: E731
    old_u8 = np.round(old["skin_w"] * 255).astype(int)
    if skin(old, old["skin"], old_u8) != skin(new, geo["idx"], geo["u8"]):
        return "skin"
    return ""


def _read_source(src, arm) -> tuple:
    """(rest positions in the armature's space, faces, face corner UVs, bone names, weights: vertices x bones) of
    the mesh ``src`` with its modifiers but not its Armature modifiers; raises ``ValueError``."""
    import bpy
    posed = [m for m in src.modifiers if m.type == "ARMATURE" and m.show_viewport]
    for m in posed:
        m.show_viewport = False
    try:
        ev = src.evaluated_get(bpy.context.evaluated_depsgraph_get())
        me = ev.to_mesh()
        try:
            n = len(me.vertices)
            co = np.empty(3 * n, np.float32)
            me.vertices.foreach_get("co", co)
            sizes = [p.loop_total for p in me.polygons]
            if any(k > 4 for k in sizes):
                k = sum(1 for s in sizes if s > 4)
                raise ValueError(f"{k} face{'s have' if k > 1 else ' has'} more than 4 corners: split them into "
                                 f"quads or triangles")
            faces = [tuple(p.vertices) for p in me.polygons]
            layer = me.uv_layers.active or (me.uv_layers[0] if me.uv_layers else None)
            if layer is None:
                raise ValueError("it has no UV map: unwrap it (the UVs give the particles' tangents)")
            uv = np.empty(2 * len(me.loops), np.float32)
            layer.data.foreach_get("uv", uv)
            uv = uv.reshape(-1, 2)
            face_uv = np.concatenate([uv[p.loop_start:p.loop_start + p.loop_total] for p in me.polygons]) \
                if len(me.polygons) else np.zeros((0, 2), np.float32)
            groups = {g.index: g.name for g in src.vertex_groups if g.name in arm.data.bones}
            names = sorted(set(groups.values()))
            col = {i: names.index(name) for i, name in groups.items()}
            w = np.zeros((n, len(names)), np.float32)
            for v in me.vertices:
                for ge in v.groups:
                    k = col.get(ge.group)
                    if k is not None:
                        w[v.index, k] = ge.weight
        finally:
            ev.to_mesh_clear()
    finally:
        for m in posed:
            m.show_viewport = True
    m = np.linalg.inv(np.array(arm.matrix_world, float)) @ np.array(src.matrix_world, float)
    co = (co.reshape(-1, 3).astype(float) @ m[:3, :3].T + m[:3, 3]).astype(np.float32)
    return co, faces, face_uv, names, w


def from_mesh(src, coll, config=None, label=None) -> tuple:
    """A new editable Part of the cloth made of the mesh ``src`` (its modifiers applied, its Armature modifiers
    not): its vertices the particles at rest, its faces, its UV map, its weights to the cloth's armature's bones
    as the skin (the heaviest up to the game's bones, in 255ths), links from the faces with the Part's link
    settings, default values but Simulation weight, from each particle's share of skin off the body's bones
    (``canon.body_bones``): driving mesh vertices, that share, which no mesh weight blends again; driving joints,
    0 where it is none, else 1, as the mesh's weights already blend the joints' move. ``label`` names the Part in
    place of the mesh's name. Returns (Part, notice);
    raises ``ValueError`` when the mesh is no cloth."""
    from . import generate, props
    arm = generate._armature(coll)
    if arm is None or arm.type != "ARMATURE":
        raise ValueError("the cloth has no armature")
    co, faces, face_uv, names, w = _read_source(src, arm)
    n = len(co)
    if not faces:
        raise ValueError("it has no faces")
    _check(n, faces, co)
    slots = _game_slots(None, coll)
    rows, empty = [], 0
    for v in range(n):
        order = [k for k in np.argsort(-w[v], kind="stable") if w[v, k] > 0][:slots]
        if not order:
            empty += 1
            continue
        rows.append([(k, int(u)) for k, u in zip(order, _u8(w[v, order], 255)) if u > 0])
    if empty:
        raise ValueError(f"{empty} vert{'ices have' if empty > 1 else 'ex has'} no weight to a bone of {arm.name}: "
                         f"transfer or paint skin weights first")
    used = sorted({k for row in rows for k, _ in row})
    at = {k: i for i, k in enumerate(used)}
    skin = np.zeros((n, slots), np.int64)
    skin_w = np.zeros((n, slots), np.float32)
    for v, row in enumerate(rows):
        for s, (k, u) in enumerate(row):
            skin[v, s], skin_w[v, s] = at[k], u / 255.0
    outside = int(((face_uv < 0) | (face_uv > 1)).any(axis=1).sum())
    face_uv = (np.round(np.clip(face_uv, 0.0, 1.0).astype(float) * 65535) / 65535).astype(np.float32)
    corners, k = [], 0
    for f in faces:
        corners.append([tuple(map(float, p)) for p in face_uv[k:k + len(f)]])
        k += len(f)
    tris, tri_uv = topology.triangles(faces, face_uv)

    existing = props.parts(coll)
    tile = max((p.ree_gpuc_part.uv_tile for p in existing), default=-1) + 1
    label = label or src.name
    name = generate.unique_name("GPUC_PART_", "_" + label)
    obj = bpy_new_part(coll, arm, name, config)
    p = obj.ree_gpuc_part
    p.uv_tile = tile
    p.part_name = f"_p{len(existing):03d}"
    heaviest = names[used[int(np.argmax([sum(u for row in rows for kk, u in row if kk == k) for k in used]))]]
    parent = arm.data.bones[heaviest].parent
    p.root_joint = parent.name if parent is not None else heaviest
    p.link_preset = generate.LINK_PRESET
    shape_tail = [getattr(p, s).tail() for s in gp.SHAPES]
    game = _game_space(co, arm)
    links = []
    for a, b, t in topology.links_of(faces, p.diagonal_bend, p.long_bend).tolist():
        links.append((a, b, t, 2 if t == 1 else 3 if t != 0 else
                      (0 if gpuc_build.direction(game[a], game[b]) == "vert" else 1)))
    links = np.asarray(links, np.int64).reshape(-1, 4)
    values = {f: np.full(n, canon.DEFAULTS[f], np.float32) for f in canon.FIELD_NAMES}
    body = canon.body_bones()
    on_body = np.array([names[k] in body for k in used] + [False], bool)[np.where(skin_w > 0, skin, len(used))]
    share = (skin_w * ~on_body).sum(1) / np.maximum(skin_w.sum(1), 1e-9)     # of the skin on the cloth's bones
    head = props.header(coll)
    vertices = head is not None and head.ree_gpuc_header.drive_mode == "VERTICES"
    held = bool((share > 0).any() and (share < 1 if vertices else share <= 0).any())   # held somewhere, free elsewhere
    if held:
        values["sim_weight"] = (np.clip(share, 0.0, 1.0) if vertices else (share > 0)).astype(np.float32)
    data = {"locked": True, "count": n, "tile": tile, "co": co, "tris": tris, "tri_uv": tri_uv, "links": links,
            "tails": np.asarray([shape_tail[s] for s in links[:, 3]], np.float32).reshape(-1, 4),
            "nodes": [names[k] for k in used], "skin": skin, "skin_w": skin_w, "normal": topology.normals(co, tris),
            "faces": faces, "face_uv": face_uv, "src": np.arange(n), "tri_flags": gpuc_build.tangent_flags(faces, corners),
            "editable": True, **values}
    obj[canon.MESH_KEY] = 1
    data["own"] = np.zeros(len(links), bool)                # every link takes its shape's tail on the Part
    canon.fit_ranges(obj, values)
    canon.store(obj, data)
    canon.build_mesh(obj)
    import bpy
    from . import anchors, follow
    follow.record(obj)
    bpy.context.view_layer.update()
    anchors.record(obj)
    text = (f"Made from {label}: {n} particles, {len(links)} links. "
            + ("Simulation weight follows how much of each particle's skin is on the cloth's bones"
               if held and vertices else "Particles skinned to the body's bones alone are held (Simulation weight 0)"
               if held else "Paint Simulation weight 0 where it is held"))
    if outside:
        text += f"; {outside} UV corners outside 0-1 were clamped"
    return obj, text


def bpy_new_part(coll, arm, name, config=None):
    """An empty Part object of the cloth under a Config (the one given if it is the cloth's, else the cloth's first,
    else a new one)."""
    import bpy
    from . import generate, props
    obj = bpy.data.objects.new(name, bpy.data.meshes.new(name))
    obj["TYPE"] = props.PART_TYPE
    coll.objects.link(obj)
    obj.hide_render = True
    obj.show_wire = True
    obj.show_in_front = bpy.context.scene.ree_gpuc.in_front != "BEHIND"
    if props.header(coll) is None:
        generate.new_header(coll, arm)
    mine = props.configs(coll)
    config = config if config in mine else (mine or [None])[0]
    if config is None:
        config = generate.new_config(coll, arm)
    if config.parent is None:
        props.place_under(config, props.header(coll) or arm)
    obj.ree_gpuc_part.armature = arm
    obj.ree_gpuc_part.config = config
    return obj


def adopt_skin(obj) -> str:
    """Take the Part's bone groups as its skin, its particles and faces unchanged (a Part whose structure stays its
    file's), and rebuild the mesh; return the notice. Raises ``ValueError`` (the caller restores the last skin)."""
    old = canon.load(obj)
    arm = canon.skin_armature(obj)
    skip = {n for n in canon.skin_groups(obj)[0] if arm is not None and n not in arm.data.bones}  # no bone: ignored
    names, skin, skin_w = _skin(obj, np.arange(canon.count(old)), old, old["skin"].shape[1], skip)
    canon.store(obj, {**old, "nodes": names, "skin": skin, "skin_w": skin_w, "skin_edited": True})
    canon.build_mesh(obj)
    from . import sim
    sim.invalidate(obj)
    return "Skin weights saved; the export writes them into the file, its particles and faces as they are"


def adopt(obj) -> str:
    """Take the Part's mesh as its new structure and rebuild the mesh; return the notice. Raises ``ValueError``
    (the caller restores the last structure) when the mesh is no cloth."""
    old = canon.load(obj)
    tidied = _tidy(obj)
    co, faces, face_uv, ids = _read(obj)
    n = len(co)
    _check(n, faces, co)
    keep = _kept(ids, co, old["co"])
    names, skin, skin_w = _skin(obj, keep, old, old["skin"].shape[1])
    links, tails, own = _links(obj, faces, co, keep, old)
    values = _values(obj, keep, old)
    tris, tri_uv = topology.triangles(faces, face_uv)
    face_uv = face_uv - (old["tile"], 0.0)
    normal = topology.normals(co, tris)
    sign = float(np.einsum("ij,ij->", topology.normals(old["co"], old["tris"]), old["normal"]))
    if sign < 0:
        normal = -normal
    src = np.where(keep >= 0, old["src"][np.clip(keep, 0, None)], -1)
    tri_flags = _tri_flags(faces, face_uv, tris, keep, old)
    data = {**old, "count": n, "co": co, "tris": tris, "tri_uv": tri_uv - (old["tile"], 0.0), "faces": faces,
            "face_uv": face_uv, "links": links, "tails": tails, "own": own, "nodes": names, "skin": skin,
            "skin_w": skin_w,
            "normal": normal, "src": src, "tri_flags": tri_flags, "editable": True, "edited": True, **values}
    dropped = _welds(obj, keep)
    if canon.MAPPING_KEY in obj.keys():
        del obj[canon.MAPPING_KEY]
    canon.fit_ranges(obj, values)
    canon.store(obj, data)
    canon.build_mesh(obj)
    from . import anchors, sim
    anchors.remap(obj, keep)                         # the kept particles keep their places on the mesh
    sim.invalidate(obj)
    added = int((keep < 0).sum())
    gone = len(old["co"]) - int((keep >= 0).sum())
    text = f"Structure changed: {n} particles ({added} new, {gone} removed), {len(links)} links"
    if dropped:
        text += f"; {dropped} welded pairs lost a particle and were dropped"
    if tidied:
        text += "; " + "; ".join(tidied)
    return text if canon.made_here(obj) else text + "; the export writes the file again from the Parts"
