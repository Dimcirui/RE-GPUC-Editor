"""Import .gpuc files as cloths (a new cloth, its Parts attached to bones or not; Update Existing) and export cloths
as .gpuc.

Wilds, RE9, Onimusha and DD2 files share blocks and records; their headers (``gp.header_fields``), RE9's and DD2's
skin indices (``gpuc.read_skin``) and Onimusha's section table differ. A DD2 file is RE9's layout: its game is known
from its extension (``read_file``) or, stored on an imported cloth, from ``RAW_GAME_KEY``. RE4 Parts are not
attached to bones; a cloth made from bones exports for RE4 through ``re4_build``. The header's ``game`` decides
which layout an export writes.

Maintenance constraints:
- Game model space = ``ROTATE_BACK`` (-90 deg about X) x the armature's ``matrix_world`` x armature space, as the
  RE Mesh Editor exports the mesh.
- Skinning holds full mesh bone indices (armature order); an output joint's index is its bone's place among the
  mesh's weighted bones: the exported .mesh's own remap when one matching the armature is found, else the scene's
  (``weighted_bones``), as the RE Mesh Editor builds its remap (``export_weighted``).
- Generated exports wind faces so particle normals point out; space limits and backstops are measured along them.
- Exports keep Kernel Flags bit 2 (MeshMultiJointDeform): ``gpuc_build`` lays out sections 23 to 26 for it. A cloth
  that drives mesh vertices (header Drive) clears it and ``vertex_drive`` lays out sections 23, 24 and 27 instead,
  from the exported .mesh's vertices (``mesh_file_vertices``)."""
import base64
import collections
import re
import importlib
import json
import math
import os
import struct

import bpy
import numpy as np
from mathutils import Matrix

from . import canon, collision, generate, props, reference, weld
from .modules import gpuc, gpuc_build, gpuc_params as gp, grid, re4, re4_build, topology, vertex_drive

ROTATE_BACK = np.array(Matrix.Rotation(math.radians(-90.0), 4, "X"), float)
GAMES = props.GAMES
SOURCE_KEY = "ree_gpuc_source"           # on the header: the file last imported
ASSET_KEY = "~ASSETPATH"                 # on the collection: its game path, read by Wilds-Dynamics


def asset_path(path: str) -> str:
    """Return the path below ``natives/<platform>/`` without the version suffix (``Art/.../ch03_100_1005.gpuc``),
    else ""."""
    parts = path.replace("\\", "/").split("/")
    low = [p.lower() for p in parts]
    if "natives" not in low or low.index("natives") + 2 >= len(parts):
        return ""
    rest = parts[low.index("natives") + 2:]
    name = rest[-1]
    k = name.lower().find(".gpuc")
    rest[-1] = name[:k + len(".gpuc")] if k >= 0 else name
    return "/".join(rest)


def set_asset_path(coll, path: str, exported: bool = False) -> None:
    """Set ``~ASSETPATH`` from an imported or exported file under natives; an export elsewhere removes it, as the
    chain editor does. An unchanged value is not rewritten."""
    found = asset_path(path)
    if found:
        if coll.get(ASSET_KEY) != found:
            coll[ASSET_KEY] = found
    elif exported and ASSET_KEY in coll.keys():
        del coll[ASSET_KEY]


class ExportError(Exception):
    pass


class Info(str):
    """A note that only says what an import or export did (reported as info; other notes as warnings)."""


def file_stem(path: str) -> str:
    name = os.path.basename(path)
    return name.split(".gpuc")[0] if ".gpuc" in name else os.path.splitext(name)[0]


def by_name(objs) -> list:
    return sorted(objs, key=lambda o: o.name)


def _enum(prop_owner, prop: str, number: int):
    """Return the identifier of the enum item whose value is ``number``, else None."""
    for item in prop_owner.bl_rna.properties[prop].enum_items:
        if item.value == number:
            return item.identifier
    return None


# --- import -------------------------------------------------------------------------------------------------

def import_params(path: str, merge=None, arm=None, configs=True, parts=True, values=False) -> list[str]:
    """Import the file's parameters into a new <file>.gpuc collection or into ``merge``; return notes on blocks
    with no target. Part blocks go to the Parts by name order; particles stay the editor's own."""
    if path.endswith(re4.EXT):
        raise ImportProblem("RE4 imports as a new cloth only")
    r = gp.read(read_file(path))
    notes = []
    coll = merge or generate.new_collection(file_stem(path), arm)
    head = props.header(coll) or generate.new_header(coll, arm)
    arm = arm or generate._armature(coll)
    head[SOURCE_KEY] = path
    set_asset_path(coll, path)
    head.ree_gpuc_header.game = r["ext"]
    _set_header(head.ree_gpuc_header, r["header"], notes)
    cfg_objs = _set_configs(coll, arm, r["configs"], notes) if configs else by_name(props.configs(coll))
    if parts:
        part_blocks = props.blocks(by_name(props.parts(coll)))
        for i, p in enumerate(r["parts"]):
            if i >= len(part_blocks):
                notes.append(f"{len(r['parts']) - i} part blocks have no Part to go to (make the Parts first)")
                break
            for obj in part_blocks[i]:                 # a Part Group's Parts: the values when it holds one
                _set_part(obj, p, r["tails"][i], r["values"][i] if values and len(part_blocks[i]) == 1 else None,
                          cfg_objs, notes)
    return notes


def _set_header(h, values, notes) -> None:
    for name, value in values.items():
        if name == "calculate_mode":
            item = _enum(h, name, value)
            if item is None:
                notes.append(f"Calculate Mode {value} is not one this editor knows; kept {h.calculate_mode}")
                continue
            value = item
        setattr(h, name, value)


def _set_configs(coll, arm, configs, notes) -> list:
    """Write config blocks onto the Configs by place, creating more as needed; return the Configs in order."""
    cfg_objs = by_name(props.configs(coll))
    for i, c in enumerate(configs):
        if i >= len(cfg_objs):
            cfg_objs.append(generate.new_config(coll, arm))
        _set_config(cfg_objs[i].ree_gpuc_config, c, notes)
    return cfg_objs


def _set_config(cfg, c, notes) -> None:
    if any(name in c for name in re4.CONFIG):
        for name in re4.CONFIG:
            setattr(cfg, name, c[name])
        return
    for name in gp.CONFIG:
        setattr(cfg, name, c[name])
    for name in gp.CURVES:
        curve = getattr(cfg, name)
        for field in gp.CURVE:
            setattr(curve, field, c[name][field])
        keys = []
        for t, v, typ, it, iw, ot, ow in c[name]["keys"]:
            kind = _enum(props.REE_GPUC_Key, "type", typ)
            if kind is None:
                notes.append(f"key type {typ} read as Hermite")
                kind = "HERMITE"
            keys.append((t, v, kind, it, iw, ot, ow))
        curve.set_keys(keys)


def _set_part(obj, p, tails, values, cfg_objs, notes) -> None:
    part = obj.ree_gpuc_part
    for name in gp.PART:
        if name in p:
            setattr(part, name, p[name])
    if "re4_value_30" in p:
        part.re4_value_30 = p["re4_value_30"]
    part.part_name = p["part_name"]
    if p["config"] < len(cfg_objs):
        part.config = cfg_objs[p["config"]]
    part.use_root_joint = p["use_root_joint"]
    if "root_name" in p:
        part.root_joint = p["root_name"]
    if p["use_root_joint"]:
        arm = part.armature
        names = {gpuc_build.name_hash(b.name): b.name for b in arm.data.bones} if arm is not None else {}
        if reference.armature(reference.cloth_of(obj)) is not None:
            names = {**reference.by_hash(), **names}
        if p["root_hash"] in names:
            part.root_joint = names[p["root_hash"]]
        else:
            notes.append(f"{obj.name}: the root joint (hash {p['root_hash']}) is not on the armature; kept "
                         f"{part.root_joint or 'none'}")
    for shape, (k, k2, lo, hi) in tails.items():
        t = getattr(part, shape)
        t.k, t.k2, t.lo, t.hi = k, k2, lo, min(hi, props.HI_MAX)
        t.conditional = gp.tail_bytes(k, k2, lo, hi) != gp.tail_bytes(k, 1.0, 1.0, 1.0)   # off exports (k, 1, 1, 1)
    if values and canon.has(obj):
        d = canon.load(obj)
        everyone = np.arange(canon.count(d))
        for field in canon.FIELD_NAMES:
            v = values.get(field)
            if v is None or field == "sim_weight":          # pinning stays the Part's own
                continue
            canon.fit_ranges(obj, {field: [v]})
            canon.set_values(obj, field, everyone, v)
        canon.write_groups(obj)


# --- export -------------------------------------------------------------------------------------------------

def mesh_collection(arm):
    """The RE Mesh Editor collection the armature is in, else None."""
    for coll in arm.users_collection:
        if coll.get("~TYPE") == "RE_MESH_COLLECTION" or any("Main Mesh LOD" in c.name for c in coll.children):
            return coll
    return None


def weighted_bones(arm, mesh_coll) -> list[str]:
    """Return the bones weighted in the first "Main Mesh LOD" (else the mesh collection), excluded meshes skipped,
    in armature order, as the RE Mesh Editor exports them; raises ``ExportError`` when none are. It cannot know
    which meshes an export left out (Selected Only): ``export_weighted`` prefers the exported .mesh's own table."""
    lods = sorted((c for c in mesh_coll.children if "Main Mesh LOD" in c.name), key=lambda c: c.name)
    lod = lods[0] if lods else mesh_coll
    used = set()
    for obj in lod.objects:
        if obj.type != "MESH" or obj.get("MeshExportExclude"):
            continue
        groups = {g.index: g.name.removeprefix("SHAPEKEY_") for g in obj.vertex_groups}
        for v in obj.data.vertices:
            for ge in v.groups:
                used.add(groups.get(ge.group))
    if not used:
        raise ExportError(f"{mesh_coll.name} has no weighted mesh")
    return [b.name for b in arm.data.bones if b.name in used]


def _outward(co, rows, cols, closed, centre, inside, first=0) -> bool:
    """Whether ``grid.faces``' winding gives outward normals for this Part (``co`` on its lattice points; ``first``:
    a quad of ``grid.faces`` its shape keeps)."""
    tri = np.asarray(grid.faces(rows, cols, closed)[first][:3])
    n = np.cross(co[tri[1]] - co[tri[0]], co[tri[2]] - co[tri[0]])
    out = grid.normals(co, rows, cols, closed)[tri[0]] * grid.normal_sign(co, grid.normals(co, rows, cols, closed),
                                                                           centre, inside)
    return float(n @ out) > 0


def grid_faces(obj, d, arm, flip=()) -> tuple:
    """(faces, each face's corner UVs in [0, 1]) of a Part made from bones as the export writes them: wound so that
    the normals point outward, split at the diagonal Other Diagonal names (``gpuc_build`` splits at a-c), the
    quads ``flip`` lists at the other one."""
    rows, cols, closed = d["rows"], d["cols"], d["closed"]
    sh = canon.shape(d)
    co = canon.lattice_co(d)
    root = arm.data.bones.get(obj.ree_gpuc_part.root_joint) if arm is not None else None
    inside = np.array(root.head_local, float) if root is not None else np.zeros(3)
    quads = list(sh.faces)
    quad_uv = [[(min(max(u, 0.0), 1.0), min(max(v, 0.0), 1.0)) for u, v in f]
               for f in grid.face_uv(rows, cols, closed, 0, sh)]
    if not _outward(co, rows, cols, closed, d["centre"], inside, sh.cells[0]):
        quads = [(a, dd, c, b) for a, b, c, dd in quads]
        quad_uv = [[f[0], f[3], f[2], f[1]] for f in quad_uv]
    turn = set(flip) ^ (set(range(len(quads))) if obj.ree_gpuc_part.other_diagonal else set())
    quads = [q[1:] + q[:1] if k in turn else q for k, q in enumerate(quads)]
    quad_uv = [f[1:] + f[:1] if k in turn else f for k, f in enumerate(quad_uv)]
    return [tuple(q) for q in quads], quad_uv


def grid_skin(d, slots: int) -> tuple:
    """(node indices, weights in 255ths) of each particle of a Part made from bones, ``slots`` wide, as the export
    writes them."""
    n = canon.count(d)
    idx = np.zeros((n, slots), np.int64)
    u8 = np.zeros((n, slots), np.int64)
    for i in range(n):
        w = np.asarray(d["skin_w"][i], float)
        q = np.floor(w / max(w.sum(), 1e-9) * 255 + 0.5).astype(int)
        q[int(np.argmax(q))] += 255 - int(q.sum())
        k = len(q)
        idx[i, :k], u8[i, :k] = d["skin"][i], q
        idx[i, k:] = d["skin"][i][0]
    return idx, u8


def posed_armature(arm) -> bool:
    """Whether an armature shows a pose that moves a bone off its rest place (RE Mesh Editor exports the mesh in
    it, the bones at rest)."""
    if arm is None or arm.type != "ARMATURE" or arm.data.pose_position == "REST":
        return False
    ev = arm.evaluated_get(bpy.context.evaluated_depsgraph_get())
    return any(not np.allclose(np.array(pb.matrix, float), np.array(pb.bone.matrix_local, float), atol=1e-6)
               for pb in ev.pose.bones)


def _posed_co(d, arm) -> np.ndarray:
    """A Part's particles in the armature's space as the export writes them: carried by the current pose when the
    armature shows one (``posed_armature``), else at rest."""
    if not posed_armature(arm):
        return d["co"].astype(float)
    from . import draw
    return draw.posed(d, arm.evaluated_get(bpy.context.evaluated_depsgraph_get()))


def _skin_row(full, geo, i, merge=False) -> tuple:
    """Particle ``i``'s 8 skin slots (bone indices ``full[node]``, 255ths) as the builder takes them. ``merge``:
    nodes on one bone share its slot (a bone handed its skin to another); else every node keeps its slot."""
    row = [(full[j], int(u)) for j, u in zip(geo["idx"][i], geo["u8"][i]) if u > 0 or not geo["compact"]]
    if merge:
        one = {}
        for b, u in row:
            one[b] = one.get(b, 0) + u
        row = list(one.items())
    return [b for b, _ in row] + [row[0][0]] * (8 - len(row)), [u for _, u in row] + [0] * (8 - len(row))


def _part_geometry(obj, d, arm) -> dict:
    """What the exports write of a Part, in its own particle indices: faces, each face's corner UVs in [0, 1], the
    triangles' tangent flags, the skin (node indices, 255ths, the shares the driven joints take; ``compact``: drop
    the empty slots) and the diagonal bends. A Part from a file must have faces (``canon.editable``)."""
    faces, corner, at, uv = list(d["faces"]), np.clip(d["face_uv"], 0.0, 1.0), 0, []
    for f in faces:
        uv.append([tuple(map(float, p)) for p in corner[at:at + len(f)]])
        at += len(f)
    w = np.asarray(d["skin_w"], float)
    u8 = np.zeros(w.shape, np.int64)
    for i, row in enumerate(w):
        q = np.floor(row / max(row.sum(), 1e-9) * 255 + 0.5).astype(int)
        q[int(np.argmax(q))] += 255 - int(q.sum())
        u8[i] = q
    # a Part that follows its bones keeps its grid's empty skin slots and gives its joints the unrounded shares
    return {"faces": faces, "uv": uv, "flags": [int(x) for x in d["tri_flags"]], "idx": d["skin"], "u8": u8,
            "share": w / np.maximum(w.sum(1, keepdims=True), 1e-9), "compact": not d.get("attached"),
            "bend": obj.ree_gpuc_part.diagonal_bend, "long": obj.ree_gpuc_part.long_bend}


JOINT_INDICES = [("FILE", "As Imported", "Keep the driven joints' indices from the imported file. Use when the "
                                         "game keeps the mesh the file came with"),
                 ("MESH", "From Mesh", "Index each driven joint by its bone among the exported .mesh's weighted "
                                       "bones (else the mesh collection's). Use after exporting the mesh again")]

MESH_FILE_KEY = "ree_gpuc_mesh_file"     # on the header: the .mesh the last export took its joint indices from
MISMATCH = "if the mesh and the .gpuc do not match, the cloth may behave wrongly in game"


def companion_mesh(gpuc_path: str) -> tuple:
    """Return (the one ``<stem>.mesh.<number>`` beside a .gpuc, else "", why none)."""
    folder, name = os.path.split(bpy.path.abspath(gpuc_path))
    stem = name.split(".gpuc")[0]
    prefix = stem + ".mesh."
    try:
        found = sorted(n for n in os.listdir(folder or ".") if n.startswith(prefix) and n[len(prefix):].isdigit()
                       and os.path.isfile(os.path.join(folder, n)))
    except OSError:
        found = []
    if len(found) > 1:                                 # the one of the .gpuc's game, when its name says
        ext = "." + name.rsplit(".", 1)[-1]
        own = [n for n in found if MESH_GAMES.get(n.rsplit(".", 1)[-1]) == ext]
        if len(own) != 1:
            return "", f"{len(found)} {stem}.mesh files lie beside the .gpuc (paste the exported one into Mesh File)"
        found = own
    return (os.path.join(folder, found[0]), "") if found else ("", f"no {stem}.mesh found beside the .gpuc")


def find_mesh(coll, mesh_file: str = "", gpuc_path: str = "", last: bool = True) -> tuple:
    """Return (the .mesh to take joint indices from, else "", why none): ``mesh_file``, else the reference mesh's
    (``reference_mesh_file``), else the one beside ``gpuc_path`` (blank: the cloth's last export or import), else
    (``last``) the one the last export used."""
    mesh_file = mesh_file or reference_mesh_file(coll)
    if mesh_file:
        path = bpy.path.abspath(mesh_file)
        return (path, "") if os.path.isfile(path) else ("", f"Mesh File {path} does not exist")
    head = props.header(coll)
    gpuc_path = gpuc_path or (str(head.get(EXPORTED_KEY, "") or head.get(SOURCE_KEY, "")) if head else "")
    path, why = companion_mesh(gpuc_path) if gpuc_path else ("", "no .mesh found (the cloth has no file yet)")
    used = bpy.path.abspath(str(head.get(MESH_FILE_KEY, ""))) if last and head and head.get(MESH_FILE_KEY) else ""
    if not path and used and os.path.isfile(used):
        return used, ""
    return path, why


def reference_mesh_file(coll) -> str:
    """The .mesh a cloth's reference mesh was imported from when it drives vertices picked on it, else ""."""
    head = props.header(coll) if coll is not None else None
    h = head.ree_gpuc_header if head is not None else None
    if h is None or h.drive_mode != "VERTICES" or h.drive_selection != "REFERENCE":
        return ""
    return str(h.drive_reference[REFERENCE_KEY]) if is_reference(h.drive_reference) else ""


def same_name_meshes(folder: str, stem: str) -> list:
    """``<stem>.mesh.<number>`` files below ``folder``, then elsewhere in the ``natives`` tree it lies in (RE4 keeps
    a cloth's .mesh in a folder of its own), nearest first."""
    prefix = stem.lower() + ".mesh."
    roots = [folder]
    parts = os.path.normpath(folder).split(os.sep)
    low = [p.lower() for p in parts]
    if "natives" in low:
        roots.append(os.sep.join(parts[:len(low) - low[::-1].index("natives")]))
    out = []
    for root in roots:
        for here, _, names in os.walk(root):
            for n in sorted(names):
                if n.lower().startswith(prefix) and n[len(prefix):].isdigit():
                    p = os.path.join(here, n)
                    if p not in out:
                        out.append(p)
    return out


def matching_meshes(folder: str, arm) -> list:
    """The ``*.mesh.<number>`` files in ``folder`` whose skeleton is ``arm``'s, by name."""
    bones = [b.name for b in arm.data.bones]
    out = []
    try:
        names = sorted(os.listdir(folder or "."))
    except OSError:
        return out
    for n in names:
        stem, _, number = n.rpartition(".")
        if not stem.endswith(".mesh") or not number.isdigit() or not os.path.isfile(os.path.join(folder, n)):
            continue
        try:
            if mesh_file_bones(os.path.join(folder, n))[0] == bones:
                out.append(os.path.join(folder, n))
        except ExportError:
            continue
    return out


FORCE_HINT = "or turn on Force Export to export without one"
MESH_GAMES = {"241111606": gp.EXT, "250925211": gp.RE9_EXT, "260209350": gp.ONI_EXT,   # a .mesh version's .gpuc
              "260421070": gp.DD2_EXT, "221108797": re4.EXT}


def mesh_game_problem(found: str, game: str) -> str:
    """The note when a .mesh is another game's than ``game`` ("" when not, or its game is not known)."""
    want = MESH_GAMES.get(found.rsplit(".", 1)[-1]) if found else None
    if want is None or not game or want == game:
        return ""
    return (f"{os.path.basename(found)} is a {game_name(want)} mesh, and the export is for {game_name(game)}: set Game "
            f"to {game_name(want)}")


def export_mesh(coll, path: str, mesh_file: str = "", mesh_coll=None) -> tuple:
    """Return (the .mesh an export calibrates against, the path to export to, notes); raises ``ExportError``.
    ``mesh_file``, else beside ``path`` the .mesh named as the .gpuc, then as ``mesh_coll`` (an RE Mesh Editor
    collection is named after its file), then the one other .mesh there; each must have the cloth armature's
    skeleton. One named otherwise than the .gpuc gives the .gpuc its name."""
    arm = _cloth_armature(coll)
    bones = [b.name for b in arm.data.bones]
    other = next((o for o in mesh_coll.all_objects if o.type == "ARMATURE"), None) if mesh_coll is not None else None
    if other is not None and other != arm and [b.name for b in other.data.bones] != bones:
        raise ExportError(f"the cloth is on {arm.name}, not on {other.name} of {mesh_coll.name}: move it there with "
                          f"Fit to Mesh, or pick the cloth's mesh collection")

    def fits(found):
        try:
            return mesh_file_bones(found)[0] == bones, ""
        except ExportError as e:
            return False, str(e)

    if mesh_file or reference_mesh_file(coll):
        found, why = find_mesh(coll, mesh_file, path, last=False)
        if not found:
            raise ExportError(f"{why}: export the mesh and put its path in Mesh File, {FORCE_HINT}")
        ok, err = fits(found)
        if not ok:
            err = err or f"its skeleton is not {arm.name}'s"
            raise ExportError(f"{os.path.basename(found)} does not match this cloth: {err}. Export the mesh this cloth "
                              f"belongs to, {FORCE_HINT}")
        return found, path, []
    folder = os.path.dirname(bpy.path.abspath(path))
    name = os.path.basename(path)
    stems = [name.split(".gpuc")[0]]
    if mesh_coll is not None:
        stem = mesh_coll.name.split(".mesh")[0]
        if stem and stem not in stems:
            stems.append(stem)
    tried, wrong = [], []
    for stem in stems:
        found, why = companion_mesh(os.path.join(folder, stem + ".gpuc"))
        if not found:
            if why.startswith(f"no {stem}.mesh"):
                tried.append(stem)
                continue
            raise ExportError(f"{why}, {FORCE_HINT}")
        ok, err = fits(found)
        if not ok:
            wrong.append(f"{os.path.basename(found)} " + (f"cannot be read: {err}" if err else "has another skeleton"))
            continue
        if stem == stems[0]:
            return found, path, []
        renamed = os.path.join(folder, stem + (name[name.find(".gpuc"):] if ".gpuc" in name else os.path.splitext(name)[1]))
        return found, renamed, [f"Found {os.path.basename(found)} beside it: exported as {os.path.basename(renamed)}"]
    for stem in stems[:1]:                         # the same name further away: below, or in its natives tree
        near = [p for p in same_name_meshes(folder, stem) if os.path.dirname(p) != folder]
        fit = [p for p in near if fits(p)[0]]
        if len(fit) == 1 or fit and os.path.dirname(fit[0]).startswith(folder + os.sep):
            return fit[0], path, [Info(f"Took {os.path.relpath(fit[0], folder)}, the same-name .mesh")]
        if len(fit) > 1:
            raise ExportError(f"{len(fit)} {stem}.mesh files have the cloth's skeleton "
                              f"({', '.join(os.path.relpath(p, folder) for p in fit[:3])}): paste the one into Mesh "
                              f"File, {FORCE_HINT}")
    others = [o for o in matching_meshes(folder, arm) if os.path.basename(o).split(".mesh.")[0] not in stems]
    looked = " or ".join(f"{s}.mesh" for s in tried)
    where = f"in {folder}" if folder else "beside the .gpuc"
    said = (f"no {looked} {where}" if looked else f"no .mesh of {arm.name}'s skeleton {where}") +         (f" ({'; '.join(wrong)})" if wrong else "")
    if len(others) > 1:
        raise ExportError(f"{said}, and {len(others)} other meshes there have the cloth's skeleton "
                          f"({', '.join(os.path.basename(o) for o in others[:3])}): paste the one into Mesh File, "
                          f"{FORCE_HINT}")
    if not others:
        raise ExportError(f"{said}, and no other .mesh there has the cloth's skeleton ({arm.name}). Export the mesh "
                          f"there, paste its path into Mesh File, {FORCE_HINT}")
    stem = os.path.basename(others[0]).split(".mesh.")[0]
    renamed = os.path.join(folder, stem + (name[name.find(".gpuc"):] if ".gpuc" in name else os.path.splitext(name)[1]))
    return others[0], renamed, [f"Found {os.path.basename(others[0])} beside it (no same-name .mesh): exported as "
                                f"{os.path.basename(renamed)}"]


def _cloth_armature(coll):
    arm = generate._armature(coll)
    return arm if arm is not None and arm.type == "ARMATURE" else None


def _mesh_reader():
    """The enabled RE Mesh Editor's .mesh reader module, else None."""
    for name in bpy.context.preferences.addons.keys():
        try:
            mod = importlib.import_module(f"{name}.modules.mesh.file_re_mesh")
        except Exception:
            continue
        if callable(getattr(mod, "readREMesh", None)):
            return mod
    return None


NO_READER = "RE Mesh Editor is not enabled to read the .mesh"
NEEDS_MESH = ("Drive Mesh Vertices needs the exported .mesh: export the mesh, then put its path in Mesh File or the "
              ".gpuc beside it")


def mesh_file_bones(path: str) -> tuple:
    """Return (the .mesh's full skeleton, its weighted bones in remap order); raises ``ExportError``. Only the
    header, skeleton and names are read, so a mesh whose streaming half is elsewhere still reads."""
    m = _mesh_reader()
    if m is None:
        raise ExportError(NO_READER)
    try:
        number = int(path.rsplit(".", 1)[1])
        version = m.meshFileVersionToNewVersionDict.get(number) or m.getNearestRemapVersion(number)
        with open(path, "rb") as file:
            head = m.FileHeader()
            head.read(file, version)
            if not head.skeletonOffset:
                raise ExportError("it has no skeleton")
            file.seek(head.skeletonOffset)
            skel = m.Skeleton()
            skel.read(file)
            file.seek(head.nameOffsetsOffset)
            offsets = [m.read_uint64(file) for _ in range(head.nameCount)]
            raw = []
            for offset in offsets:
                file.seek(offset)
                raw.append(m.read_string(file))
            file.seek(head.boneNameRemapOffset)
            names = [raw[m.read_ushort(file)] for _ in range(skel.boneCount)]
        remap = list(skel.boneRemapList)
    except ExportError:
        raise
    except Exception as e:
        raise ExportError(f"it cannot be read ({e})") from e
    if not remap or len(set(remap)) != len(remap) or not all(0 <= i < len(names) for i in remap):
        raise ExportError("its weighted-bone table is invalid")
    return names, [names[i] for i in remap]


_parsed = {}       # the last .mesh parsed: (path, its size and time) -> RE Mesh Editor's ParsedREMesh


def _parse_mesh(path: str):
    """The whole .mesh read by RE Mesh Editor (every LOD, its streaming half too), the last one kept so that one
    export reads it once; raises ``ExportError``."""
    try:
        st = os.stat(path)
    except OSError as e:
        raise ExportError(f"{os.path.basename(path)} cannot be read ({e})") from e
    key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    if key in _parsed:
        return _parsed[key]
    m = _mesh_reader()
    if m is None:
        raise ExportError(NO_READER)
    try:
        parse = importlib.import_module(m.__name__.rsplit(".", 1)[0] + ".re_mesh_parse")
        mesh = m.readREMesh(path)
        parsed = parse.ParsedREMesh()
        parsed.ParseREMesh(mesh, {"importAllLOD": True, "importShadowMesh": False, "importOcclusionMesh": False,
                                  "importBlendShapes": False})
    except Exception as e:
        raise ExportError(f"{os.path.basename(path)} cannot be read ({e})") from e
    _parsed.clear()
    _parsed[key] = parsed
    return parsed


def _submeshes(parsed):
    """Each submesh of every LOD once (a reused one left out): (LOD, its group, the submesh)."""
    seen = set()
    for li, lod in enumerate(parsed.mainMeshLODList):
        for group in lod.visconGroupList:
            for sub in group.subMeshList:
                if sub.isReusedMesh or int(sub.meshVertexOffset) in seen:
                    continue
                seen.add(int(sub.meshVertexOffset))
                yield li, group, sub


def mesh_file_submeshes(path: str) -> list:
    """Return the .mesh's submeshes as (LOD, group, submesh number, first vertex in its vertex buffer, vertices (n, 3)
    in game space), every LOD, a reused submesh once; raises ``ExportError``."""
    return [(li, int(group.visconGroupNum), int(sub.subMeshIndex), int(sub.meshVertexOffset),
             np.asarray(sub.vertexPosList, float).reshape(-1, 3)) for li, group, sub in _submeshes(_parse_mesh(path))]


def mesh_file_weighted_to(path: str, names) -> np.ndarray:
    """For each vertex of the .mesh, in its vertex-buffer order, whether it has a weight on one of the bones
    ``names``; raises ``ExportError``."""
    parsed = _parse_mesh(path)
    weighted = list(getattr(parsed.skeleton, "weightedBones", None) or [])
    wanted = np.array([n in set(names) for n in weighted] + [False], bool)        # the last: an index out of range
    subs = [(int(sub.meshVertexOffset), np.asarray(sub.vertexPosList, float).reshape(-1, 3).shape[0], sub)
            for *_, sub in _submeshes(parsed)]
    out = np.zeros(max((off + n for off, n, _ in subs), default=0), bool)
    for off, _, sub in subs:
        for idx, w in ((sub.weightIndicesList, sub.weightList), (sub.extraWeightIndicesList, sub.extraWeightList)):
            if idx is None or not len(idx):
                continue
            idx = np.asarray(idx, np.int64).reshape(len(idx), -1)
            w = np.asarray(w, float).reshape(len(w), -1)
            idx = np.where((idx >= 0) & (idx < len(weighted)), idx, len(weighted))
            out[off:off + len(idx)] |= (wanted[idx] & (w > 0)).any(axis=1)
    return out


def mesh_file_vertices(path: str) -> tuple:
    """Return (every LOD's vertices in the .mesh's vertex-buffer order (V, 3) in game space, each vertex's LOD, the
    LOD count); raises ``ExportError``."""
    runs = mesh_file_submeshes(path)
    count = max((off + len(v) for *_, off, v in runs), default=0)
    if not count:
        raise ExportError(f"{os.path.basename(path)} has no vertices")
    pos, lod_of, seen = np.zeros((count, 3)), np.zeros(count, np.int64), np.zeros(count, bool)
    for li, _, _, off, v in runs:
        pos[off:off + len(v)], lod_of[off:off + len(v)], seen[off:off + len(v)] = v, li, True
    if not seen.all():
        raise ExportError(f"{os.path.basename(path)}: {int((~seen).sum())} vertices belong to no submesh")
    return pos, lod_of, max(li for li, *_ in runs) + 1


# --- reference mesh: the exported .mesh imported as it is, its driven vertices picked on it ------------------
# A cloth that drives mesh vertices by Reference Mesh has one (the header's drive_reference); its mesh objects keep
# their submesh's place in the .mesh, so a vertex's index there is that place plus its own index.

REFERENCE_KEY = "ree_gpuc_reference"     # on a reference mesh collection: the .mesh it was imported from
SUBMESH_KEY = "ree_gpuc_submesh"         # on its mesh objects: (LOD, first vertex in the .mesh, vertex count)
DRIVE_GROUP = "GPUC_Drive"               # the reference mesh's vertex group of driven vertices
MATCH = 1e-4                             # how near (m) a reference vertex sits to its .mesh vertex


def is_reference(coll) -> bool:
    return coll is not None and REFERENCE_KEY in coll.keys()


def reference_objects(coll) -> list:
    return by_name(o for o in coll.all_objects if o.type == "MESH" and SUBMESH_KEY in o.keys())


def reference_of(obj):
    """The reference mesh collection a mesh object belongs to, else None."""
    if obj is None or SUBMESH_KEY not in obj.keys():
        return None
    return next((c for c in bpy.data.collections if is_reference(c) and obj.name in c.all_objects), None)


def game_vertices(obj) -> np.ndarray:
    """A mesh object's vertices in game space (as the RE Mesh Editor exports them)."""
    co = np.empty(len(obj.data.vertices) * 3)
    obj.data.vertices.foreach_get("co", co)
    mat = ROTATE_BACK @ np.array(obj.matrix_world, float)
    return co.reshape(-1, 3) @ mat[:3, :3].T + mat[:3, 3]


def _remove_collection(coll, made=()) -> None:
    for o in list(coll.all_objects):
        bpy.data.objects.remove(o)
    for c in [coll, *made]:
        if c.name in bpy.data.collections:
            bpy.data.collections.remove(c)


def import_reference(path: str) -> tuple:
    """Import ``path`` with RE Mesh Editor as a reference mesh (every LOD, groups not merged) and tie each mesh
    object to its submesh, checking every vertex is the file's, in its order; return (collection, notes). Raises
    ``ExportError`` (the import removed) when an object differs from its submesh."""
    import re
    path = bpy.path.abspath(path)
    if not os.path.isfile(path):
        raise ExportError(f"{path} does not exist")
    runs = {(li, g, k): (off, v) for li, g, k, off, v in mesh_file_submeshes(path)}
    before = set(bpy.data.collections)
    try:
        bpy.ops.re_mesh.importfile(filepath=path, files=[{"name": os.path.basename(path)}],
                                   directory=os.path.dirname(path) + os.sep, importAllLODs=True, mergeGroups=False,
                                   rotate90=True)
    except Exception as e:
        raise ExportError(f"RE Mesh Editor could not import {os.path.basename(path)} ({e})") from e
    made = [c for c in bpy.data.collections if c not in before]
    coll = next((c for c in made if c.get("~TYPE") == "RE_MESH_COLLECTION"), None)
    if coll is None:
        raise ExportError(f"RE Mesh Editor made no mesh collection for {os.path.basename(path)}")
    tied, why = set(), ""
    for obj in coll.all_objects:
        m = re.match(r"(?:LOD_(\d+)_)?Group_(\d+)_Sub_(\d+)__", obj.name) if obj.type == "MESH" else None
        key = (int(m.group(1) or 0), int(m.group(2)), int(m.group(3))) if m else None
        if key not in runs:
            continue
        off, v = runs[key]
        co = game_vertices(obj)
        if len(co) != len(v) or np.abs(co - v).max(initial=0.0) > MATCH:
            why = f"{obj.name} has {len(co)} vertices, the file's submesh {len(v)}, or not in its order"
            break
        obj[SUBMESH_KEY] = [key[0], off, len(v)]
        tied.add(key)
    if not why and tied != set(runs):
        why = f"{len(set(runs) - tied)} of its submeshes have no object"
    if why:
        _remove_collection(coll, made)
        raise ExportError(f"{os.path.basename(path)} did not import vertex for vertex: {why}")
    coll[REFERENCE_KEY] = path
    coll.name = f"{os.path.basename(path).split('.mesh')[0]} (GPUC reference)"
    return coll, []


def check_reference(coll, path: str) -> list:
    """Return [(LOD, first vertex, object)] of each of the .mesh's submeshes when the reference mesh ``coll`` is
    still that file vertex for vertex; raises ``ExportError`` otherwise."""
    name = os.path.basename(path)
    if os.path.normcase(bpy.path.abspath(coll[REFERENCE_KEY])) != os.path.normcase(bpy.path.abspath(path)):
        raise ExportError(f"the reference mesh {coll.name} is of {os.path.basename(coll[REFERENCE_KEY])}, not {name}: "
                          f"import the reference again from {name}")
    objs = {int(o[SUBMESH_KEY][1]): o for o in reference_objects(coll)}
    out = []
    for li, g, k, off, v in mesh_file_submeshes(path):
        obj = objs.get(off)
        if obj is None:
            raise ExportError(f"the reference mesh {coll.name} lacks LOD{li} group {g} submesh {k} of {name}: "
                              f"import the reference again")
        co = game_vertices(obj)
        if len(co) != len(v) or np.abs(co - v).max(initial=0.0) > MATCH:
            raise ExportError(f"{obj.name} no longer matches {name} (its vertices were edited, or the .mesh was "
                              f"exported again): import the reference again, which carries the selection over")
        out.append((li, off, obj))
    return out


def group_members(obj, group: str = DRIVE_GROUP) -> np.ndarray:
    """The indices of ``obj``'s vertices in vertex group ``group`` (weight over 0)."""
    vg = obj.vertex_groups.get(group)
    if vg is None:
        return np.zeros(0, np.int64)
    k = vg.index
    return np.array([v.index for v in obj.data.vertices if any(ge.group == k and ge.weight > 0 for ge in v.groups)],
                    np.int64)


def carry_selection(old, new) -> int:
    """Give reference mesh ``new`` the DRIVE_GROUP of ``old``: a submesh with the same vertices takes it vertex for
    vertex; any other vertex is driven when an old driven vertex of its LOD sits at its place (within MATCH, so a
    seam's copies go together). Return how many old driven vertices found no new one."""
    from mathutils import kdtree
    same, olds = {}, collections.defaultdict(list)
    for o in reference_objects(old):
        same[tuple(o[SUBMESH_KEY])] = o
        olds[int(o[SUBMESH_KEY][0])].append(o)
    lost, rest = 0, collections.defaultdict(list)
    for o in reference_objects(new):
        twin = same.get(tuple(o[SUBMESH_KEY]))
        if twin is not None and np.abs(game_vertices(twin) - game_vertices(o)).max(initial=0.0) <= MATCH:
            idx = group_members(twin).tolist()
            if idx:
                (o.vertex_groups.get(DRIVE_GROUP) or o.vertex_groups.new(name=DRIVE_GROUP)).add(idx, 1.0, "REPLACE")
            same.pop(tuple(o[SUBMESH_KEY]))
        else:
            rest[int(o[SUBMESH_KEY][0])].append(o)
    for li, objs in rest.items():
        pts = [game_vertices(o)[group_members(o)] for o in olds.get(li, []) if tuple(o[SUBMESH_KEY]) in same]
        pts = np.concatenate(pts) if pts else np.zeros((0, 3))
        entries = [(o, i, co) for o in objs for i, co in enumerate(game_vertices(o))]
        if not len(pts) or not entries:
            lost += len(pts)
            continue
        tree = kdtree.KDTree(len(entries))
        for k, (_, _, co) in enumerate(entries):
            tree.insert(co, k)
        tree.balance()
        picks = collections.defaultdict(list)
        for p in pts:
            found = tree.find_range(p, MATCH)
            lost += not found
            for _, k, _ in found:
                picks[entries[k][0]].append(entries[k][1])
        for o, idx in picks.items():
            (o.vertex_groups.get(DRIVE_GROUP) or o.vertex_groups.new(name=DRIVE_GROUP)).add(idx, 1.0, "REPLACE")
    return lost


def cloth_surface(coll) -> tuple:
    """The cloth's Parts as world-space (vertices (n, 3), triangles (m, 3))."""
    pts, tris, base = [], [], 0
    for obj in props.parts(coll):
        me = obj.data
        me.calc_loop_triangles()
        mat = np.array(obj.matrix_world, float)
        co = np.array([v.co for v in me.vertices], float).reshape(-1, 3)
        pts.append(co @ mat[:3, :3].T + mat[:3, 3])
        tris += [[base + i for i in t.vertices] for t in me.loop_triangles]
        base += len(co)
    if not tris:
        raise ExportError("the cloth has no Part to measure from")
    return np.concatenate(pts), np.array(tris, np.int64)


def spread_lods(coll) -> dict:
    """Give every later LOD of reference mesh ``coll`` the DRIVE_GROUP of LOD0: a vertex is driven when the LOD0
    vertex nearest it is; return {LOD: driven vertices}."""
    from mathutils import kdtree
    lod0 = [o for o in reference_objects(coll) if int(o[SUBMESH_KEY][0]) == 0]
    entries = [(co, i in members) for o in lod0 for members in [set(group_members(o).tolist())]
               for i, co in enumerate(game_vertices(o))]
    if not any(on for _, on in entries):
        raise ExportError(f"LOD0 of {coll.name} has no vertex in {DRIVE_GROUP}")
    tree = kdtree.KDTree(len(entries))
    for k, (co, _) in enumerate(entries):
        tree.insert(co, k)
    tree.balance()
    out = collections.Counter()
    for o in reference_objects(coll):
        li = int(o[SUBMESH_KEY][0])
        if li == 0:
            continue
        vg = o.vertex_groups.get(DRIVE_GROUP) or o.vertex_groups.new(name=DRIVE_GROUP)
        vg.remove(list(range(len(o.data.vertices))))
        on = [i for i, co in enumerate(game_vertices(o)) if entries[tree.find(co)[1]][1]]
        if on:
            vg.add(on, 1.0, "REPLACE")
        out[li] += len(on)
    return dict(out)


def reference_driven(head, path: str) -> np.ndarray:
    """The driven vertices' indices in the .mesh, from the cloth's reference mesh."""
    ref = head.ree_gpuc_header.drive_reference
    if not is_reference(ref):
        raise ExportError("Vertex Selection is Reference Mesh, but the cloth has no reference mesh: import one")
    driven = [off + group_members(obj) for _, off, obj in check_reference(ref, path)]
    return np.unique(np.concatenate(driven)) if driven else np.zeros(0, np.int64)


def driven_vertices(head, mesh_path, pos, ppos, tris, notes=None) -> np.ndarray:
    """The .mesh's vertices a cloth drives, by its Vertex Selection: its reference mesh's DRIVE_GROUP, or Drive
    Distance from the cloth's rest triangles (``ppos``, ``tris``), also when As Imported has no file's to keep;
    raises ``ExportError`` when there are none."""
    h = head.ree_gpuc_header
    if h.drive_selection == "FILE" and DRIVEN_KEY not in head.keys():
        if notes is not None:
            notes.append(Info(f"No imported file drives vertices: the vertices within Drive Distance "
                              f"({h.drive_distance * 100:.1f} cm) are driven"))
    elif h.drive_selection == "FILE":
        driven = np.asarray(head[DRIVEN_KEY], np.int64)
        if len(driven) and driven.max() >= len(pos):
            raise ExportError(f"the imported file drives vertex {int(driven.max())}, and "
                              f"{os.path.basename(mesh_path)} has {len(pos)}: export with its own .mesh, or choose "
                              f"another Vertex Selection")
        return driven
    if h.drive_selection == "REFERENCE":
        driven = reference_driven(head, mesh_path)
        if not len(driven):
            raise ExportError(f"{DRIVE_GROUP} on {h.drive_reference.name} holds no vertex: pick the driven vertices "
                              f"in Edit Mode")
        return driven
    if h.drive_selection == "BONES":
        return _driven_by_bones(head, mesh_path, pos, ppos, tris, notes)
    near = vertex_drive.distances(pos, vertex_drive.tri_frames(ppos, tris)).min(1)
    driven = np.flatnonzero(near < h.drive_distance)
    if not len(driven):
        raise ExportError(f"no vertex of {os.path.basename(mesh_path)} lies within {h.drive_distance * 100:.1f} cm "
                          f"of the cloth: raise Drive Distance, or pick the vertices on a reference mesh")
    return driven


def _driven_by_bones(head, mesh_path, pos, ppos, tris, notes) -> np.ndarray:
    """Vertex Selection By Cloth Bones: the .mesh's vertices weighted to the cloth's bones (``canon.cloth_bones``),
    within Drive Distance when Limit by Distance is on. Driven vertices farther from the cloth than its median edge
    are noted, by submesh: a stray weight on a cloth bone shows so."""
    h = head.ree_gpuc_header
    name = os.path.basename(mesh_path)
    coll = reference.cloth_of(head)
    bones = canon.cloth_bones(props.parts(coll)) if coll is not None else []
    if not bones:
        raise ExportError("the cloth's particles are skinned to the body's bones alone, so no vertex is the cloth's: "
                          "choose By Distance or Reference Mesh for Vertex Selection")
    mine = mesh_file_weighted_to(mesh_path, bones)
    if len(mine) != len(pos):
        raise ExportError(f"{name}'s weights cover {len(mine)} vertices, its submeshes {len(pos)}")
    driven = np.flatnonzero(mine)
    if not len(driven):
        raise ExportError(f"no vertex of {name} is weighted to the cloth's bones ({', '.join(bones[:3])}"
                          f"{', ...' if len(bones) > 3 else ''}): choose By Distance or Reference Mesh")
    near = vertex_drive.distances(pos[driven], vertex_drive.tri_frames(ppos, tris)).min(1)
    if h.drive_limit:
        driven, near = driven[near < h.drive_distance], near[near < h.drive_distance]
        if not len(driven):
            raise ExportError(f"no vertex of {name} weighted to the cloth's bones lies within "
                              f"{h.drive_distance * 100:.1f} cm of the cloth: raise Drive Distance, or turn off "
                              f"Limit by Distance")
    t = np.asarray(tris, np.int64).reshape(-1, 3)
    edge = float(np.median(np.linalg.norm(ppos[t] - ppos[np.roll(t, 1, axis=1)], axis=2))) if len(t) else 0.0
    far = driven[near > edge] if edge > 0 else driven[:0]
    if len(far) and notes is not None:
        where = collections.Counter()
        for li, group, k, off, v in mesh_file_submeshes(mesh_path):
            n = int(((far >= off) & (far < off + len(v))).sum())
            if n:
                where[f"LOD{li} group {group}"] += n
        notes.append(f"{len(far)} driven vertices lie over {edge * 100:.1f} cm from the cloth "
                     f"({', '.join(f'{w} {n}' for w, n in where.most_common(3))}): if they are not the cloth's, "
                     f"take their weights off its bones or turn on Limit by Distance")
    return driven


def vertex_drive_info(raw: bytes):
    """A vertex-driving .gpuc's (J, S, the mesh's vertex count, its LOD count, each vertex's output), else None."""
    if re4.matches(raw):
        return None
    g = gpuc.Gpuc(raw)
    ext = gp.ext_of(g.layout)
    if struct.unpack_from("<I", raw, gp.header_fields(ext)["kernel_flags"][0])[0] & 4:
        return None
    c = g.counts()
    V, L = (struct.unpack_from("<I", raw, off)[0] for off in (gp.offset_of(ext, "drive_vertices"), gp.drive_lods(ext)))
    if not c["joints"] or not V or 27 not in g.sections:
        return None
    return c["joints"], c["joint_slots"], V, L, vertex_drive.read_map(g.sections[27].data, V)


def _drive_vertices(g, head, coll, arm, mesh_coll, mesh_path, notes) -> None:
    """Make the built file ``g`` drive the mesh's vertices (``vertex_drive.apply``); raises ``ExportError``."""
    h = head.ree_gpuc_header
    if not mesh_path:
        raise ExportError(NEEDS_MESH)
    pos, lod_of, lods = mesh_file_vertices(mesh_path)
    ppos, tris = vertex_drive.particles_and_triangles(g)
    if len(tris) > vertex_drive.MAX_TRIANGLES:
        raise ExportError(f"the cloth has {len(tris)} triangles, and one that drives mesh vertices can have "
                          f"{vertex_drive.MAX_TRIANGLES}: lower its Parts' density")
    driven = driven_vertices(head, mesh_path, pos, ppos, tris, notes)
    name = os.path.basename(mesh_path)
    tri, u, v, hh, w = vertex_drive.bind(pos[driven], ppos, tris, h.drive_slots)
    ext = gp.ext_of(g.layout)
    vertex_drive.apply(g, len(pos), lods, driven, (tri, u, v, hh, w), gp.offset_of(ext, "drive_vertices"),
                       gp.drive_lods(ext))
    q = vertex_drive.decode(g.sections[24].data, len(driven), h.drive_slots)
    err = np.linalg.norm(vertex_drive.evaluate(ppos, tris, *q) - pos[driven], axis=1)
    per_lod = ", ".join(f"LOD{k} {int((lod_of[driven] == k).sum())}/{int((lod_of == k).sum())}" for k in range(lods))
    notes.append(Info(f"Drives {len(driven)} vertices of {name} ({per_lod})"))
    if err.max() > 1e-3:
        notes.append(f"{int((err > 1e-3).sum())} driven vertices sit up to {err.max() * 1000:.1f} mm off after "
                     f"packing (far from the cloth?)")


def _for_mesh(g, h, mesh_path, notes, keep_file=False) -> None:
    """Tie a RE9, Onimusha or DD2 header to its .mesh: the hash of the mesh's path (Unkn Param 0 and 12) from the
    header's Mesh Path, else from where ``mesh_path`` lies under natives/STM (that folder's case); and the size of
    ``mesh_path`` (Unkn Param 16). ``keep_file``: an imported cloth for its own game, whose header keeps its file's
    hash and size unless Mesh Path is set."""
    ext = gp.ext_of(g.layout)
    rp = h.mesh_path.strip().replace("\\", "/")
    if not rp and not keep_file:
        rp = gpuc_build.mesh_resource_path(mesh_path) if mesh_path else ""
        if not rp:
            why = "no .mesh was found" if not mesh_path else f"{os.path.basename(mesh_path)} is not under natives/STM"
            notes.append(f"{why}: set Mesh Path in the Header, or the game may not use the cloth (the header keeps "
                         f"another mesh's hash)")
            return
        notes.append(Info(f"Made for {rp}: the mesh path in the prefab must have the same case, else set Mesh "
                          f"Path in the Header"))
    if rp:
        struct.pack_into("<Q", g.header, gp.header_fields(ext)["unk04"][0], gpuc_build.mesh_path_hash(rp))
    if mesh_path and not keep_file:
        struct.pack_into("<I", g.header, gp.header_fields(ext)["unk4c"][0], os.path.getsize(mesh_path))


def guess_mesh_path(path: str, raw: bytes) -> str:
    """The Mesh Path whose hash a RE9, Onimusha or DD2 file's header holds, found among the .gpuc's own path under
    natives/STM with its folders' first letters capitalized or not ("" when none matches)."""
    stem = re.sub(r"\.gpuc\.\d+$", "", path.replace("\\", "/"))
    rp = gpuc_build.mesh_resource_path(stem + ".mesh.0")
    ext = gp.ext_of_path(path)
    if not rp or ext not in props.MESH_HASH_GAMES:
        return ""
    want = struct.unpack_from("<Q", raw, gp.header_fields(ext)["unk04"][0])[0]
    parts = rp.split("/")
    n = min(len(parts) - 1, 8)                               # the file name's case stays the folder's
    for k in range(1 << n):
        cand = "/".join(x[:1].upper() + x[1:] if i < n and k >> i & 1 else x for i, x in enumerate(parts))
        if gpuc_build.mesh_path_hash(cand) == want:
            return cand
    return ""


def export_weighted(coll, arm, mesh_coll, mesh_file, gpuc_path, notes) -> list[str]:
    """Return the weighted bones that index the driven joints: the .mesh's (``find_mesh``) when its skeleton is the
    armature's; else, with a note, the scene's (``weighted_bones``). Raises ``ExportError`` with neither."""
    path, why = find_mesh(coll, mesh_file, gpuc_path)
    if path:
        try:
            names, weighted = mesh_file_bones(path)
            if names == [b.name for b in arm.data.bones]:
                return weighted
            why = "its skeleton is not the cloth armature's"
        except ExportError as e:
            why = str(e)
        notes.append(f"{os.path.basename(path)} does not match this cloth: {why}. Joint indices come from the "
                     f"scene's weights; {MISMATCH}")
    else:
        notes.append(f"No matching mesh found: {why}. Joint indices come from the scene's weights; {MISMATCH}")
    mesh_coll = mesh_coll or mesh_collection(arm)
    if mesh_coll is None:
        raise ExportError("no mesh collection: the export needs the mesh's weighted bones")
    return weighted_bones(mesh_armature_or(mesh_coll, arm), mesh_coll)


def export(coll, path: str, mesh_coll=None, joints: str = "FILE", game: str = "", mesh_file: str = "",
           force: bool = False) -> list[str]:
    """Write the cloth as a .gpuc of ``game`` (blank: the header's) and return notes; raises ``ExportError``.
    A cloth made from bones, and From Mesh joints, calibrate against the exported .mesh (``export_mesh``), which
    may rename the file (the header's EXPORTED_KEY is the path written); ``force`` exports without one, the joints
    then taken from the scene's weights. An imported cloth As Imported needs none. The .mesh found is
    remembered for later exports and Wilds-Dynamics."""
    notes = []
    ref = reference_mesh_file(coll)
    if ref and mesh_file and os.path.normcase(bpy.path.abspath(mesh_file)) != os.path.normcase(bpy.path.abspath(ref)):
        raise ExportError(f"Mesh File is {os.path.basename(mesh_file)}, but the vertices are picked on the reference "
                          f"mesh of {os.path.basename(ref)}: clear Mesh File, or import that .mesh as the reference")
    if keeps_structure(coll) and props.header(coll).ree_gpuc_header.drive_mode == "VERTICES":
        found = find_mesh(coll, mesh_file, path)[0]            # written again, its vertices bound from it
    elif keeps_structure(coll) and joints != "MESH":
        found = ""
    elif force or _cloth_armature(coll) is None:          # no armature: build_bytes says why it cannot export
        found = find_mesh(coll, mesh_file, path)[0]
    else:
        found, path, notes = export_mesh(coll, path, mesh_file, mesh_coll)
        why = mesh_game_problem(found, game or props.header(coll).ree_gpuc_header.game)
        if why:
            notes = notes + [why]
    data, more = build_bytes(coll, mesh_coll, joints, game, found, path)
    notes = notes + more
    from . import anchors
    for obj in props.parts(coll):                    # the mesh changed under the particles since they sat on it
        notes += [f"{obj.name}: {p}" for p in anchors.problems(obj)]
    with open(path, "wb") as f:
        f.write(data)
    head = props.header(coll)
    set_asset_path(coll, path, exported=True)
    head[EXPORTED_KEY] = path                                  # wd_api: the file it stands for
    if found and (joints == "MESH" or not keeps_structure(coll)):
        head[MESH_FILE_KEY] = found
    return notes


EXPORTED_KEY = "ree_gpuc_exported"      # on the header: the file last exported (wd_api.file_path)


def game_name(ext: str) -> str:
    return next((g[1] for g in GAMES if g[0] == ext), ext)


def build_bytes(coll, mesh_coll=None, joints: str = "FILE", game: str = "", mesh_file: str = "",
                gpuc_path: str = "") -> tuple:
    """Return the cloth's .gpuc bytes and notes; raises ``ExportError`` when it cannot be exported. ``mesh_file``
    and ``gpuc_path`` lead to the .mesh whose weighted bones index the driven joints (``export_weighted``)."""
    head = props.header(coll)
    if head is None:
        raise ExportError("the cloth has no header")
    game = game or head.ree_gpuc_header.game
    cfg_objs = by_name(props.configs(coll))
    part_objs = by_name(props.parts(coll))
    if not part_objs:
        raise ExportError("the cloth has no Parts")
    for obj in part_objs:
        if obj.ree_gpuc_part.config not in cfg_objs:
            raise ExportError(f"{obj.name} has no Config of this cloth")
        if obj.mode != "OBJECT":
            raise ExportError(f"{obj.name} is in {obj.mode.lower().replace('_', ' ')} mode: return to Object Mode first")
    if keeps_structure(coll):
        own = gp.ext_of(gpuc.Gpuc(stored_file(coll)).layout)
        if re4.EXT in (own, game):
            if own != game:
                raise ExportError(f"it keeps a {game_name(own)} file's structure: export it for {game_name(own)}")
            if head.get("ree_gpuc_re4_mapping") != RE4_MAPPING:
                raise ExportError("an older version of the add-on imported this RE4 cloth: import the original file "
                                  "again")
            if _re4_rewritten(coll, head, part_objs):
                cfg_objs = sorted(cfg_objs, key=lambda o: o.get(canon.RE4_INDEX_KEY, 1 << 30))
                f_part = re4.File(stored_file(coll)).geometry()["part_of"]
                return _build_cloth(coll, head, cfg_objs, part_objs, game, mesh_coll, mesh_file, gpuc_path,
                                    RE4_REMAP_KEY in head.keys(), (None, f_part))
            return _build_re4(coll, head, cfg_objs, part_objs)
        return _build_keep(coll, head, cfg_objs, part_objs, joints == "MESH", mesh_coll, mesh_file, gpuc_path, game)
    return _build_cloth(coll, head, cfg_objs, part_objs, game, mesh_coll, mesh_file, gpuc_path)


def _build_cloth(coll, head, cfg_objs, part_objs, ext, mesh_coll=None, mesh_file="", gpuc_path="",
                 from_mesh=True, source=None) -> tuple:
    """Write the cloth as a whole file of the game ``ext`` from its Parts: particles, faces, skin and values from
    their meshes, links from their faces. ``source``: (the stored file's ``Gpuc``, each of its particles' part) of
    an imported cloth, whose Parts come first in the file's order and batches, the new ones after.

    Driven joints: a file's keep its bind (its bone's rest when the bone moved, ``moved_joints``), and its particles and
    weights while they all remain and no new particle is skinned to its bone; otherwise they take the heaviest ``MIN_SLOTS`` particles skinned to that bone, by
    their skin's share. The other Parts' driven bones (``canon.driven_names``) are driven so, bound at their rest
    pose and indexed by the .mesh's weighted bones (a file's cloth: From Mesh only)."""
    notes = []
    is_re4 = ext == re4.EXT
    layout = None if is_re4 else gpuc.LAYOUTS[int(ext[1:])]
    g = f = f_part = None
    if source is not None:
        g, f_part = source
        f = file_parts(stored_file(coll))
        arm = next((o.ree_gpuc_part.armature for o in part_objs if o.ree_gpuc_part.armature), None)
        arm = arm if arm is not None and arm.type == "ARMATURE" else None
    else:
        arm = generate._armature(coll)
        if arm is None or arm.type != "ARMATURE":
            raise ExportError("the cloth has no armature")
    bones = [b.name for b in arm.data.bones] if arm is not None else []
    to_game = ROTATE_BACK @ np.array(arm.matrix_world, float) if arm is not None else np.eye(4)   # as import_keep
    file_objs = file_part_objects(part_objs) if source is not None else []
    new_objs = [o for o in part_objs if o not in file_objs]
    for obj in part_objs:
        if not canon.has(obj):
            raise ExportError(f"{obj.name} has no particles")
        if obj in file_objs:
            if not (canon.editable(canon.load(obj)) or canon.attached(obj)):
                raise ExportError(f"{obj.name} keeps its file's structure as it is (its links are not the ones its "
                                  f"faces give), so the cloth cannot be written again from its Parts")
            continue
        if canon.locked(obj) and not canon.made_here(obj):
            raise ExportError(f"{obj.name} keeps a file's structure in a cloth that does not")
        problems = generate.check(obj) if source is None or canon.attached(obj) else []
        if problems:
            raise ExportError(f"{obj.name}: {problems[0]} (regenerate it)")
    vertices = head.ree_gpuc_header.drive_mode == "VERTICES"       # bound again from the .mesh, a file's too
    weighted = None

    def weighted_bones():                    # the .mesh's weighted bones, read once and only when needed
        nonlocal weighted
        if weighted is None:
            weighted = export_weighted(coll, arm, mesh_coll, mesh_file, gpuc_path, notes)
        return weighted

    if source is None and (is_re4 or not vertices):      # RE4 skins by the mesh's weighted bones either way
        weighted_bones()

    def full(name):                          # "#k": imported without a mesh, skin bone k of the file
        if name.startswith("#"):
            return int(name[1:])
        if name not in bones:
            raise ExportError(f"skin bone {name} is not in the armature")
        return bones.index(name)

    handed = {}                              # RE4: a bone without weights -> the ancestor its skin goes to

    def skin_bone(b, part_bones):
        """RE4 references bones only through the mesh's weighted bones, so a skin bone without weights (a chain's
        end, say) hands its skin to its nearest weighted ancestor and is left undriven: its particles then drive
        that ancestor's joint. Only an ancestor among its Part's ``part_bones`` takes it: one outside the Part (above
        a Part's first bone, a constraint-driven helper say) would anchor the cloth to another bone, so the bone
        stays, for the export to refuse."""
        if not is_re4 or arm is None or not 0 <= b < len(bones):
            return b
        weighted = set(weighted_bones())
        if bones[b] in weighted:
            return b
        bone = arm.data.bones[bones[b]].parent
        while bone is not None and bone.name not in weighted:
            bone = bone.parent
        if bone is None or bone.name not in part_bones:
            return b
        handed[b] = bones.index(bone.name)
        return handed[b]

    slots = 8 if is_re4 else gpuc.skin_slots(layout)
    file_start = {o: int(np.argmax(f_part == int(o[canon.FILE_KEY]))) for o in file_objs}   # its file part's run
    # block by block (``props.blocks``): the blocks holding the file's runs in its order, then the others; in a
    # block the file's runs in its order, then the others
    grouped = [sorted(b, key=lambda o: (0, file_start[o], "") if o in file_start else (1, 0, o.name))
               for b in props.blocks(part_objs)]
    grouped.sort(key=lambda b: (0, min(file_start[o] for o in b if o in file_start))
                 if any(o in file_start for o in b) else (1, 0))
    order = [o for b in grouped for o in b]
    positions, sim_weight, skin_bones, skin_w, faces, uvs, bend, tri_flags = [], [], [], [], [], [], [], []
    long = []                                         # each particle's Part's Long Diagonal Bend
    hints = []                                        # each particle's normal as the Part holds it (``ClothSpec``)
    vals, run = [None] * len(part_objs), [0] * len(part_objs)
    shapes, starts, new_of, fresh, base, cut = {}, {}, {}, set(), 0, 0
    extra, drop = [], set()                           # links the Parts' faces do not give, and give but lack
    skinned = collections.defaultdict(list)            # bone -> (particle, its share of the particle's skin)
    driving = {}                                       # a new Part's driven bone -> the Parts that drive it
    for obj, why in weld.skipped(coll):
        notes.append(f"{obj.name} left out: {why}")
    welded = collections.defaultdict(set)              # the Parts each Part is welded to
    for _, pa, _, pb, _ in weld.welds(coll):
        welded[pa].add(pb)
        welded[pb].add(pa)
    for obj in order:
        k = part_objs.index(obj)
        d = canon.load(obj)
        v = canon.values(obj, d)
        vals[k] = v
        n = canon.count(d)
        starts[obj] = run[k] = base
        positions.append(_posed_co(d, arm) @ to_game[:3, :3].T + to_game[:3, 3])
        hints.append(np.asarray(d["normal"], float).reshape(-1, 3) @ to_game[:3, :3].T)
        sim_weight.append(np.clip(v["sim_weight"], 0.0, 1.0))
        geo = _part_geometry(obj, d, arm)
        tri_flags += geo["flags"]
        for face, uv in zip(geo["faces"], geo["uv"]):
            faces.append(tuple(base + i for i in face))
            uvs.append(uv)
        own = [full(b) for b in d["nodes"]]
        idx = [b if name.startswith("#") else skin_bone(b, set(d["nodes"])) for name, b in zip(d["nodes"], own)]
        merge = idx != own                            # a bone handed its skin over: one slot per bone
        for i in range(n):
            row_b, row_w = _skin_row(idx, geo, i, merge)
            if sum(1 for x in row_w if x) > slots:          # a game of fewer skin bones: the heaviest, again to 1
                keep = sorted((x, b) for b, x in zip(row_b, row_w) if x)[::-1][:slots]
                q = np.floor(np.array([x for x, _ in keep]) / sum(x for x, _ in keep) * 255 + 0.5).astype(int)
                q[int(np.argmax(q))] += 255 - int(q.sum())
                row_b = [b for _, b in keep] + [keep[0][1]] * (8 - len(keep))
                row_w = [int(x) for x in q] + [0] * (8 - len(keep))
                cut += 1
            skin_bones.append(row_b)
            skin_w.append(row_w)
            share = collections.Counter() if merge else None
            for j, x in zip(geo["idx"][i], geo["share"][i]):
                if x <= 0:
                    continue
                if merge:
                    share[idx[j]] += float(x)
                else:
                    skinned[idx[j]].append((base + i, float(x)))
            for b, x in (share or {}).items():
                skinned[b].append((base + i, x))
        bend.append(np.full(n, geo["bend"]))
        long.append(np.full(n, geo["long"]))
        for (a, b, t, _), tail in zip(canon.links(d), canon.link_tails(obj, d)):
            shapes[(base + int(a), base + int(b), int(t))] = gp.tail_bytes(*map(float, tail))   # float32 rounds
        if d.get("faces") is not None:                # links its faces do not give, as the Part holds them
            drop.update((base + a, base + b, t)
                        for a, b, t in topology.missing_links(d["faces"], d["links"], geo["bend"], geo["long"]))
            more = topology.extra_links(d["faces"], d["links"], geo["bend"], geo["long"])
            for a, b, t, _ in canon.links(d):
                if (min(int(a), int(b)), max(int(a), int(b)), int(t)) in more:
                    extra.append((base + int(a), base + int(b), int(t), shapes[(base + int(a), base + int(b), int(t))]))
        if obj in file_start:
            for i, s in enumerate(d["src"]):
                if s >= 0:
                    new_of[file_start[obj] + int(s)] = base + i
                else:
                    fresh.add(base + i)
        else:
            fresh.update(range(base, base + n))
            shared = []
            for name in canon.driven_names(obj, d) if not vertices else ():
                if name not in bones and not name.startswith("#"):
                    notes.append(f"{obj.name}: {name} is not a bone of the armature: it is not driven")
                    continue
                b = full(name)
                if b in driving and not welded[obj] & driving[b]:
                    shared.append(name)
                driving.setdefault(b, set()).add(obj)
            if shared:
                notes.append(f"{obj.name}: {len(shared)} of its bones are an earlier Part's too "
                             f"({', '.join(shared[:3])}{', ...' if len(shared) > 3 else ''}) and it is not welded to "
                             f"it: their joints follow both Parts")
        base += n
    mode, listed = canon.cloth_driven(coll)
    if mode == "LISTED" and not vertices:            # a listed bone no Part is skinned to: said below
        for name in listed:
            if name not in bones:
                notes.append(f"{name} is not a bone of the armature: it is not driven")
            elif full(name) not in driving:
                driving[full(name)] = set()
    if handed:
        moved_skin = [f"{bones[b]} → {bones[up]}" for b, up in handed.items()]
        notes.append(Info(f"{len(handed)} skin bones have no weights in the mesh, so their particles skin to the "
                          f"weighted bone above them and they are not driven: {', '.join(moved_skin[:3])}"
                          f"{', ...' if len(moved_skin) > 3 else ''}"))
    if cut:
        notes.append(Info(f"{cut} particles skinned to more bones than {game_name(ext)} takes ({slots}): the "
                          f"lightest left out"))

    # the file's driven joints, at the file's binds
    outputs, moved, dropped, driven, rebound = [], 0, 0, set(), {}
    if source is not None and not vertices and f["vertex"] is None:
        if from_mesh and not _joint_names_known(head, arm, len(f["joints"])):
            notes.append(Info(NAMES_UNKNOWN))
            from_mesh = False
        palette = (_mesh_palette(coll, head, arm, len(f["joints"]), mesh_coll, mesh_file, gpuc_path, notes)
                   if from_mesh else [j["palette"] for j in f["joints"]])
        rebound = moved_joints(coll, arm)
        for k, (j, x) in enumerate(zip(f["joints"], palette)):
            if not j["drivers"]:
                dropped += 1
                continue
            cp = j["drivers"][0][0]
            world = None                                         # RE4 stores no bind: the game takes the mesh's
            if not is_re4:
                frame = f["frames"][cp][:, :3].astype(float)      # world -> the particle's local axes
                world = np.eye(4)
                world[:3, :3] = j["rotations"][0] @ frame
                world[3, :3] = f["pos"][cp] + frame.T @ j["offsets"][0]
            if k in rebound:                                     # its bone moved: bound at its rest, as new Parts
                world = (to_game @ np.array(arm.data.bones[rebound[k][0]].matrix_local, float)).T
            score = collections.Counter()
            for p, w in j["drivers"]:
                for b, s in zip(f["skin"][p], f["skin_w"][p]):
                    if s > 0 and b >= 0:
                        score[int(b)] += w * s
            bone = score.most_common(1)[0][0] if score else -1
            driven.add(bone)
            kept = [new_of.get(p) for p, _ in j["drivers"]]
            if None not in kept and not any(p in fresh for p, _ in skinned[bone]):
                binds = [] if k in rebound or is_re4 else [
                    (j["rotations"][s], j["offsets"][s], f["frames"][p][:, :3], f["pos"][p])
                    for s, (p, _) in enumerate(j["drivers"])]
                outputs.append(dict(palette=x, world=world, particles=kept, weights=[w for _, w in j["drivers"]],
                                    binds=binds))
                continue
            keep = sorted(skinned[bone], key=lambda p: (-p[1], p[0]))[:gpuc_build.MIN_SLOTS]
            if not keep:
                dropped += 1
                continue
            keep.sort(key=lambda p: -p[0])
            total = sum(s for _, s in keep)
            outputs.append(dict(palette=x, world=world, particles=[p for p, _ in keep],
                                weights=[s / total for _, s in keep]))
            moved += 1
    # the other Parts' driven bones, at their rest pose
    added = sorted(b for b in driving if b not in driven)
    unskinned = [b for b in added if not skinned[b] and b not in handed]   # a handed bone has its own note
    if unskinned:
        notes.append(f"{len(unskinned)} listed bones skin no particle and are not driven: "
                     f"{', '.join(bones[b] if 0 <= b < len(bones) else f'#{b}' for b in unskinned[:3])}"
                     f"{', ...' if len(unskinned) > 3 else ''}")
    added = [b for b in added if skinned[b]]
    if added and source is not None and not from_mesh:    # the file's joints indexed by the .mesh too
        new = f"its new Parts drive bones its file does not ({', '.join(bones[b] for b in added[:3])}" \
              f"{', ...' if len(added) > 3 else ''})"
        if not _joint_names_known(head, arm, len(f["joints"])):
            raise ExportError(f"{new}, and its driven joints' bones were not recorded at import: import it again "
                              f"with the mesh collection")
        try:
            mesh_of = dict(zip([j["palette"] for j in f["joints"]],
                               _mesh_palette(coll, head, arm, len(f["joints"]), mesh_coll, mesh_file, gpuc_path, notes)))
        except ExportError as e:
            raise ExportError(f"{new}, and {e}") from e
        for o in outputs:
            o["palette"] = mesh_of[o["palette"]]
        notes.append(Info("Joint Indices From Mesh: the new Parts drive bones the file does not"))
        from_mesh = True
    news = 0
    for b in added:
        if bones[b] not in weighted_bones():
            if b not in handed:                  # a handed bone's note says it is not driven
                notes.append(f"{bones[b]} has no weights in the mesh: it is not driven")
            continue
        # As in game files: each joint is driven by every particle skinned to its bone (any Part), by that skin
        # share; the heaviest MIN_SLOTS are kept (ties: lower particles), in descending particle order.
        keep = sorted(skinned[b], key=lambda p: (-p[1], p[0]))[:gpuc_build.MIN_SLOTS]
        keep.sort(key=lambda p: -p[0])
        total = sum(s for _, s in keep)
        world = (to_game @ np.array(arm.data.bones[bones[b]].matrix_local, float)).T
        outputs.append(dict(palette=weighted_bones().index(bones[b]), world=world, particles=[p for p, _ in keep],
                            weights=[s / total for _, s in keep]))
        news += 1
    if source is not None and news:
        notes.append(Info(f"{news} bones of the new Parts are driven as in a cloth made from bones"))
    if not outputs and not vertices:
        raise ExportError("no bone is driven, so nothing would move: list the bones a Part drives (Driven Bones), "
                          "or give its bones weights in the mesh")

    batch_of = None
    if not vertices and not is_re4:                # RE4 splits its own; a cloth driving vertices stays one batch
        place = {obj: i for i, obj in enumerate(order)}
        pairs = {(place[pa], place[pb]) for _, pa, _, pb, _ in weld.welds(coll) if pa in place and pb in place}
        sizes = [canon.count(canon.load(o)) for o in order]
        keep_batch = None
        if source is not None:
            file_batch = np.zeros(len(f_part), np.int64)          # each file particle's batch
            s7 = bytes(g.sections[7].data)
            for b in range(len(s7) // 0x50):
                count, start = struct.unpack_from("<I", s7, b * 0x50)[0], struct.unpack_from("<I", s7, b * 0x50 + 0x24)[0]
                file_batch[start:start + count] = b
            keep_batch = [int(file_batch[file_start[o]]) for o in order if o in file_start]
            b = max(keep_batch, default=0)
            filled = sum(n for o, n in zip(order, sizes) if o in file_start and file_batch[file_start[o]] == b)
            for o, size in zip(order, sizes):                      # the others go on filling the file's last batch
                if o in file_start:
                    continue
                if filled and filled + size > gpuc_build.BATCH_LIMIT:
                    b, filled = b + 1, 0
                keep_batch.append(b)
                filled += size
        batch_of = _batch_of(sizes, pairs, notes, keep_batch)
        _one_batch(outputs, batch_of)
    # a block of one file part's pieces, each as imported: its particles back in the file's order
    perm = np.arange(base)                            # each particle's place in the file written
    for b in grouped:
        if len(b) < 2 or not all(o in file_start and canon.FILE_PIECE_KEY in o.keys() for o in b) \
                or len({int(o[canon.FILE_KEY]) for o in b}) != 1:
            continue
        srcs = [np.asarray(canon.load(o)["src"], np.int64) for o in b]
        if sorted(np.concatenate(srcs).tolist()) != list(range(sum(len(x) for x in srcs))):
            continue
        first = min(starts[o] for o in b)
        for o, src in zip(b, srcs):
            perm[starts[o]:starts[o] + len(src)] = first + src
    welds = _weld_links(coll, starts)
    rows = [np.arange(run[k], run[k] + len(vals[k]["sim_weight"])) for k in range(len(part_objs))]
    positions, hints = np.vstack(positions), np.vstack(hints)
    sim_weight, bend, long = np.concatenate(sim_weight), np.concatenate(bend), np.concatenate(long)
    if (perm != np.arange(base)).any():
        inv = np.argsort(perm)
        pair = lambda a, b: (int(min(perm[a], perm[b])), int(max(perm[a], perm[b])))  # noqa: E731
        positions, hints, sim_weight, bend, long = positions[inv], hints[inv], sim_weight[inv], bend[inv], long[inv]
        skin_bones, skin_w = [skin_bones[i] for i in inv], [skin_w[i] for i in inv]
        batch_of = batch_of[inv] if batch_of is not None else None
        faces = [tuple(int(perm[v]) for v in face) for face in faces]
        for o in outputs:
            o["particles"] = [int(perm[p]) for p in o["particles"]]
        shapes = {(*pair(a, b), t): tail for (a, b, t), tail in shapes.items()}
        extra = [(*pair(a, b), t, tail) for a, b, t, tail in extra]
        drop = {(*pair(a, b), t) for a, b, t in drop}
        welds = [(int(perm[a]), int(perm[b]), t, tail) for a, b, t, tail in welds]
        rows = [perm[r] for r in rows]
    spec = gpuc_build.ClothSpec(positions, sim_weight, skin_bones, skin_w, faces, uvs,
                                outputs, bend, batch_of, tri_flags, hints)
    spec.long_bend = long
    skin_table = sorted({b for row, w in zip(skin_bones, skin_w) for b, x in zip(row, w) if x})
    if not is_re4 and len(skin_table) > gpuc.skin_limit(layout):
        raise ExportError(f"{len(skin_table)} bones skin the cloth's particles, and {game_name(ext)} files take "
                          f"{gpuc.skin_limit(layout)} at most: skin the Parts to fewer bones")
    link_tail = lambda typ, a, b: shapes.get((min(a, b), max(a, b), typ))  # noqa: E731
    if is_re4:
        part_vals = [vals[part_objs.index(o)] for o in order]
        kept = None
        if source is not None:                        # the file's records, and where each particle was in it
            file_of = np.full(base, -1, np.int64)
            for p_file, p_new in new_of.items():
                file_of[perm[p_new]] = p_file
            kept = (re4.File(stored_file(coll)).records(), file_of, [int(o[canon.FILE_KEY]) if o in file_start
                                                                     else None for o in order])
        data = _build_generated_re4(coll, head, arm, cfg_objs, order, part_vals, spec,
                                    weighted_bones() if source is None or arm is not None else None, bones,
                                    link_tail, starts, vertices, mesh_coll, find_mesh(coll, mesh_file, gpuc_path)[0],
                                    notes, kept, extra, drop)
        return data, list(dict.fromkeys(notes))
    try:
        out = gpuc_build.build(spec, layout, skin_table, link_tail=link_tail, welds=welds, extra=extra, drop=drop)
    except ValueError as e:
        raise ExportError(str(e)) from e
    built = gpuc.Gpuc(out, layout)
    _write_blocks(built, head.ree_gpuc_header, cfg_objs, part_objs, vals, notes, arm, run, vertices=vertices,
                  part_blocks=[[part_objs.index(o) for o in b] for b in sorted(grouped, key=lambda b: (
                      0, min(int(o[canon.FILE_KEY]) for o in b if o in file_start)) if any(o in file_start for o in b)
                      else (1, grouped.index(b)))], rows=rows)       # numbered as the file's parts, its runs placed as
                                                                     # the file places them (``order``)
    _write_capsules(built, coll, arm, notes)
    left = []
    if source is not None:
        if not own_shapes(coll):               # the file's planes and spheres, not imported: kept as they are
            built.set_planes_spheres(*(bytes(g.sections[k].data) if k in g.sections else b"" for k in (14, 15)))
        own = gp.ext_of(g.layout)
        left = [name for name in ("interpolations", "restrictions", "point_triangle_contacts", "edge_edge_contacts")
                if struct.unpack_from("<I", g.header, gp.offset_of(own, name))[0]]
    # one sim LOD holding every batch; no interpolation, restriction or self-collision contact;
    # simulation deform weights 1, as in game files
    B = int(batch_of.max()) + 1 if batch_of is not None else 1
    for name, v in (("batch_infos", B), ("sim_lods", B), ("sim_lod_one", 1), ("interpolations", 0),
                    ("restrictions", 0), ("sim_deform_weights", 1), ("point_triangle_contacts", 0),
                    ("edge_edge_contacts", 0)):
        struct.pack_into("<I", built.header, gp.offset_of(ext, name), v)
    if vertices:
        _drive_vertices(built, head, coll, arm, mesh_coll, find_mesh(coll, mesh_file, gpuc_path)[0], notes)
    if ext in props.MESH_HASH_GAMES:
        _for_mesh(built, head.ree_gpuc_header, find_mesh(coll, mesh_file, gpuc_path)[0], notes,
                  keep_file=source is not None and gp.ext_of(g.layout) == ext)
    data = built.build()
    gpuc.Gpuc(data, layout)                                   # raises if the output does not parse back
    if source is not None:
        if moved:
            notes.append(Info(f"{moved} driven joints follow new particles (the heaviest skinned to their bones)"))
        if rebound:
            far = max(x for _, x in rebound.values())
            notes.append(Info(f"{len(rebound)} driven joints bound again at their bones' rest: the bones moved off "
                              f"where the file binds them (up to {far * 100:.2f} cm)"))
        if dropped:
            notes.append(f"{dropped} driven joints have no particle left and are left out")
        if left:
            notes.append(f"The file's {', '.join(n.replace('_', ' ') for n in left)} are left out: they name its old "
                         f"particles")
    return data, list(dict.fromkeys(notes))


def _build_generated_re4(coll, head, arm, cfg_objs, part_objs, part_vals, spec, weighted, bones, link_tail, starts,
                         vertices, mesh_coll, mesh_path, notes, kept=None, extra=None, drop=()) -> bytes:
    """RE4 bytes for a cloth made from bones (``re4_build``): skin by the mesh's weighted bones, joints (452 layout)
    or, with Drive Mesh Vertices, LOD0's vertices (328 layout); the header's RE4 values, the Parts' and Configs'.
    ``kept``: (``re4.File.records``, each particle's index in that file or -1, each Part's file part or None) of
    an imported RE4 file written again, whose names, roots, record bytes, colliders and header values it keeps;
    ``weighted`` None: the skin bones are "#k", place k of the mesh's remap."""
    h = head.ree_gpuc_header
    rec, file_of, file_part = kept if kept is not None else (None, None, [None] * len(part_objs))
    remap_len = rec["header"]["remap_len"] if rec is not None and weighted is None else len(weighted)
    place = {name: k for k, name in enumerate(weighted or ())}
    skin_remap = np.zeros((len(spec.positions), 8), np.int64)
    for i, (row, w) in enumerate(zip(spec.skin_bones, spec.skin_w)):
        for k, (b, x) in enumerate(zip(row, w)):
            if not x:
                continue
            if weighted is None:
                if not 0 <= b < 256:
                    raise ExportError(f"skin bone #{b} is outside the mesh's bone list")
                skin_remap[i, k] = b
                continue
            if bones[b] not in place:
                raise ExportError(f"{bones[b]} skins particles but has no weights in the mesh, and RE4 follows only "
                                  f"the mesh's weighted bones: give it weights, or add a vertex to its vertex group "
                                  f"at weight 0, and export the mesh again")
            skin_remap[i, k] = place[bones[b]]
    pvalues = np.column_stack([np.concatenate([np.clip(v["sim_weight"], 0.0, 1.0) if f == "sim_weight" else v[f]
                                               for v in part_vals]) for f in re4.PARTICLE_VALUES])
    part_of = np.concatenate([np.full(len(v["sim_weight"]), k) for k, v in enumerate(part_vals)])
    parts = []
    for obj, fp in zip(part_objs, file_part):
        p = obj.ree_gpuc_part
        if fp is not None:                            # the file's Part: its name and root as the file has them,
            root, body10 = rec["parts"][fp]["root"], rec["parts"][fp]["record"][0x10:0x18]    # unless set
            was = json.loads(obj.get("ree_gpuc_re4_baseline", "{}"))
            if (p.use_root_joint, p.root_joint) != (was.get("use_root_joint"), was.get("root_joint")):
                root = p.root_joint if p.use_root_joint and p.root_joint else None
        else:
            known = reference.bone_owner(reference.cloth_of(obj), arm, p.root_joint) is not None
            root = p.root_joint if p.use_root_joint and known else None
            if p.use_root_joint and root is None:
                notes.append(f"{obj.name}: its root joint {p.root_joint or '(none)'} is not a bone: written without "
                             f"one")
            body10 = struct.pack("<ii", -1, -1)               # RE4 has no CLSP flags: written -1
        name = p.part_name
        if fp is not None and name == json.loads(obj.get("ree_gpuc_re4_baseline", "{}")).get("part_name"):
            name = rec["parts"][fp]["name"]
        parts.append({"name": name, "config": cfg_objs.index(p.config), "root": root,
                      "body10": body10,
                      "body24": struct.pack("<4f3i", p.friction, p.bounce, p.stickiness, p.re4_value_30,
                                            p.plane_bits, p.sphere_bits, p.capsule_bits)})
    configs = []
    for obj in cfg_objs:
        c = obj.ree_gpuc_config
        guid = struct.pack("<I4i", 0, c.unk10, c.unk14, c.unk18, c.unk1c)
        name = obj.name
        fc = obj.get(canon.RE4_INDEX_KEY) if rec is not None else None
        if fc is not None and 0 <= fc < len(rec["configs"]):           # the file's Config: its GUID, and its
            guid = rec["configs"][fc]["record"][0x0C:0x20]                  # name unless renamed
            if obj.name == obj.get(RE4_NAME_KEY):
                name = rec["configs"][fc]["name"]
        values = struct.pack("<6f", *(getattr(c, f"re4_value_{o:02x}") for o in range(0x24, 0x3C, 4)))
        configs.append({"name": name, "body0c": guid + struct.pack("<i", c.re4_flags_20)
                        + values + struct.pack("<i", c.re4_flags_3c)})
    own = rec is None or RE4_COLLIDERS_KEY in head.keys()
    colliders = _re4_colliders(coll, arm, notes, rec is not None) if own else rec["colliders"]
    drive = None
    if vertices:
        if not mesh_path:
            raise ExportError(NEEDS_MESH)
        pos, lod_of, _ = mesh_file_vertices(mesh_path)
        tris = [t[:3] for t in gpuc_build._triangles(spec)]
        driven = driven_vertices(head, mesh_path, pos, spec.positions, tris, notes)
        later = int((lod_of[driven] > 0).sum())
        driven = driven[lod_of[driven] == 0]
        if not len(driven):
            raise ExportError("no LOD0 vertex is driven: RE4 drives LOD0 alone")
        drive = (pos[driven], driven, h.drive_slots)
        notes.append(Info(f"Drives {len(driven)} of {int((lod_of == 0).sum())} LOD0 vertices of "
                          f"{os.path.basename(mesh_path)}"))
        if later:
            notes.append(f"{later} vertices picked in later LODs left out: RE4 drives LOD0 alone")
    header = {"max_velocity": h.max_velocity, "h44": h.re4_unk44, "h60": h.re4_unk60}
    s14 = None
    if rec is not None:
        header = {**rec["header"], "max_velocity": h.max_velocity}
        if rec["s14"] is not None:
            s14 = [rec["s14"][i] if i >= 0 else re4_build.S14 for i in file_of]
    try:
        return re4_build.build(spec, pvalues, part_of, parts, configs, header, skin_remap, remap_len, link_tail,
                               _weld_links(coll, starts), colliders, drive, notes, extra, drop, s14)
    except ValueError as e:
        raise ExportError(str(e)) from e


PLANE_LEFT_OUT = "left out (a plane's joint must be a bone, its normal not zero)"
COLLIDER_LEFT_OUT = "left out (a joint on no bone, or a radius not over 0)"


def _re4_colliders(coll, arm, notes, kept: bool = False) -> dict:
    """The cloth's colliders as RE4 sections 11 (planes), 12 (spheres) and 13 (capsules) take them: (joint, second
    joint, payload). A new cloth's joints must be bones; an imported file's (``kept``) are written by name (a
    ground plane names none, ""), a unit normal as it is. A sphere or plane names "" second, or the name its file
    gave it (``RE4_SECOND_KEY``)."""
    capsules, spheres, planes = [], [], []
    for root in by_name(r for r in collision.roots(bpy.context.scene) if r.name in coll.all_objects):
        c = root.ree_gpuc_capsule
        joints = (c.joint_a, c.joint_b)
        if (not kept and any(reference.bone_owner(coll, arm, j) is None for j in joints)) \
                or c.radius_a <= 0 or c.radius_b <= 0:
            notes.append(f"{root.name}: left out (both its joints must be bones, its radii over 0)")
            continue
        if collision.is_sphere(c):
            spheres.append((c.joint_a, root.get(RE4_SECOND_KEY, ""), struct.pack("<3ff", *c.offset_a, c.radius_a)))
            continue
        capsules.append((c.joint_a, c.joint_b, struct.pack("<3ff3ff", *c.offset_a, c.radius_a, *c.offset_b,
                                                             c.radius_b)))
    for obj in by_name(o for o in collision.planes(bpy.context.scene) if o.name in coll.all_objects):
        pl = obj.ree_gpuc_plane
        n = np.asarray(pl.normal, float)
        if (not kept and reference.bone_owner(coll, arm, pl.joint) is None) or np.linalg.norm(n) < 1e-9:
            notes.append(f"{obj.name}: {PLANE_LEFT_OUT}")
            continue
        if not kept or abs(np.linalg.norm(n) - 1.0) > 1e-6:
            n = n / np.linalg.norm(n)
        planes.append((pl.joint, obj.get(RE4_SECOND_KEY, ""), struct.pack("<3ff", *n, pl.distance)))
    return {11: planes, 12: spheres, 13: capsules}


def _keep_re4_colliders(coll, arm, colliders, notes) -> None:
    """Create an RE4 file's colliders (``re4.File.records``) as objects, each kind in the file's order."""
    for a, b, pay in colliders[13]:
        v = struct.unpack("<8f", pay)
        collision.new_capsule(coll, arm, a or "", v[0:3], v[3], b or "", v[4:7], v[7])
    for a, b, pay in colliders[12]:
        v = struct.unpack("<4f", pay)
        root = collision.new_capsule(coll, arm, a or "", v[0:3], v[3], a or "", v[0:3], v[3], shape="SPHERE")
        _second(root, b)
    for a, b, pay in colliders[11]:
        v = struct.unpack("<4f", pay)
        _second(collision.new_plane(coll, arm, a or "", v[0:3], v[3]), b)
    lost = sorted({n for s in (11, 12, 13) for a, b, _ in colliders[s] for n in (a, b)
                   if n and n not in arm.data.bones})
    if lost:
        notes.append(f"{len(lost)} collider joints are not bones of the armature ({', '.join(lost[:3])}"
                     f"{', ...' if len(lost) > 3 else ''}): held at its origin and written by name")
    props.header(coll)[RE4_COLLIDERS_KEY] = 1


def _second(obj, name) -> None:
    """Keep the second joint name an RE4 file gives a sphere or plane, when it is not ""."""
    if name:
        obj[RE4_SECOND_KEY] = name
        obj.id_properties_ui(RE4_SECOND_KEY).update(description="Effect unknown. A second joint some RE4 spheres name")


def _weld_links(coll, starts) -> list:
    """Return the writable welds as ``gpuc_build`` links (a, b, type, tail) in file particle indices, each weld's
    tail on all its links, pointing from the later Part to the earlier as in game files."""
    out = []
    for obj, pa, ia, pb, ib in weld.welds(coll):
        a, b = starts[pa] + ia, starts[pb] + ib
        w = obj.ree_gpuc_weld
        out.append((max(a, b), min(a, b), w.link_type, gp.tail_bytes(*w.tail())))
    return out


def _build_keep(coll, head, cfg_objs, part_objs, from_mesh=False, mesh_coll=None, mesh_file="",
                gpuc_path="", ext=None) -> tuple:
    """Write an imported cloth's values over its stored file, the structure unchanged; ``from_mesh`` re-indexes
    the driven joints by their bones among the mesh's weighted bones (``export_weighted``). New Parts, an edited
    Part or another game ``ext`` write the whole file again (``_build_cloth``)."""
    notes = []
    g = gpuc.Gpuc(stored_file(coll))
    game = gp.ext_of(g.layout)
    f_part = np.frombuffer(bytes(g.sections[0].data)[:g.counts()["particles"] * gp.PARTICLE], np.uint8) \
        .reshape(-1, gp.PARTICLE)[:, 0x28:0x2C].copy().view("<u4")[:, 0]
    file_objs = file_part_objects(part_objs)
    file_keys = {int(o[canon.FILE_KEY]) for o in file_objs}       # the file parts the Parts hold (pieces share one)
    counts = np.bincount(f_part, minlength=len(file_keys)).tolist()
    mine = [canon.count(canon.load(o)) for o in file_objs]
    ext = ext or game
    arm = next((o.ree_gpuc_part.armature for o in part_objs if o.ree_gpuc_part.armature), None)
    posed = posed_armature(arm)
    if posed and not all(canon.editable(canon.load(o)) for o in file_objs):
        notes.append("The armature is posed, but its Parts cannot be written again: they keep the file's rest "
                     "positions. Put the armature in its rest pose to match a mesh exported now")
        posed = False
    rebind = bool(moved_joints(coll, arm)) and all(canon.editable(canon.load(o)) or canon.attached(o)
                                                    for o in file_objs)
    file_drives_vertices = vertex_drive_info(stored_file(coll)) is not None
    other_drive = (head.ree_gpuc_header.drive_mode == "VERTICES") != file_drives_vertices
    grouped = not _blocks_as_file(part_objs)        # Parts moved into another part block
    if (len(file_objs) < len(part_objs) or any(canon.edited(o) or canon.attached(o) for o in file_objs)
            or ext != game or posed or rebind or other_drive or grouped):
        if len(file_keys) != len(counts):
            raise ExportError(f"it has {len(file_keys)} of its file's {len(counts)} Parts: an imported cloth "
                              f"cannot remove its file's Parts")
        return _build_cloth(coll, head, cfg_objs, part_objs, ext, mesh_coll, mesh_file, gpuc_path, from_mesh,
                            (g, f_part))
    keys = [int(o[canon.FILE_KEY]) for o in part_objs]
    mine = [sum(canon.count(canon.load(o)) for o, key in zip(part_objs, keys) if key == i) for i in range(len(counts))]
    if mine != counts:
        raise ExportError(f"its Parts ({mine} particles) are not its file's ({counts}): import it again")
    vals = [canon.values(o) for o in part_objs]
    starts = [int(np.argmax(f_part == key)) for key in keys]        # each Part's file part's run, where it lies
    rows = [_file_rows(o, canon.load(o), f_part) for o in part_objs]
    vertices = vertex_drive_info(stored_file(coll)) is not None
    _write_blocks(g, head.ree_gpuc_header, cfg_objs, part_objs, vals, notes, arm, starts, vertices,
                  part_blocks=[[k for k, key in enumerate(keys) if key == i] for i in range(len(counts))], rows=rows)
    _write_tangent_flags(g, part_objs, starts)
    _write_skins(g, part_objs, rows, arm, notes)
    # each link's tail, found by its particles and type: a file part's links are its Parts'
    by_link = collections.defaultdict(collections.deque)
    for obj, rw in zip(part_objs, rows):
        d = canon.load(obj)
        for (a, b, t, _), tail in zip(canon.links(d), canon.link_tails(obj, d)):
            by_link[(int(rw[a]), int(rw[b]), int(t))].append(tail)
    s2, s29 = g.sections[2].data, bytes(g.sections[29].data)
    welded = {}
    for obj, pa, ia, pb, ib in weld.welds(coll):
        if pa in part_objs and pb in part_objs:
            welded[(int(rows[part_objs.index(pa)][ia]), int(rows[part_objs.index(pb)][ib]))] = obj
    for k in range(g.counts()["links"]):
        a, b = struct.unpack_from("<HH", s2, k * 16)
        i = int(f_part[a])
        if f_part[b] != i:                            # a link joining two parts: its weld's
            obj = welded.get((a, b))
            if obj is None:
                raise ExportError(f"the file welds particle {a} (part {i}) to {b} (part {int(f_part[b])}) and no "
                                  f"weld of the cloth does: an imported cloth cannot take a weld out")
            if obj.get(weld.EDITED_KEY):
                s2[k * 16 + 8:k * 16 + 16] = gp.tail_bytes(*obj.ree_gpuc_weld.tail())
            continue
        mine_ = by_link.get((a, b, struct.unpack_from("<I", s29, k * 4)[0]))
        if not mine_:
            raise ExportError(f"the file's link {a}-{b} (part {i}) is on none of its Parts: import it again")
        s2[k * 16 + 8:k * 16 + 16] = gp.tail_bytes(*mine_.popleft())
    _write_capsules(g, coll, arm, notes)
    if game in props.MESH_HASH_GAMES:
        _for_mesh(g, head.ree_gpuc_header, "", notes, keep_file=True)
    n_joints = struct.unpack_from("<I", g.header, gp.offset_of(game, "joints"))[0]
    if from_mesh and not _joint_names_known(head, arm, n_joints):
        notes.append(Info(NAMES_UNKNOWN))
        from_mesh = False
    if from_mesh:
        palette = _mesh_palette(coll, head, arm, n_joints, mesh_coll, mesh_file, gpuc_path, notes)
        s23 = g.sections[23].data
        for k, x in enumerate(palette):
            struct.pack_into("<I", s23, 4 * k, x)
    data = g.build()
    gpuc.Gpuc(data, g.layout)
    return data, list(dict.fromkeys(notes))


def _write_tangent_flags(g, part_objs, starts) -> None:
    """Write the editable Parts' tangent flags onto the file's triangles on the same particles."""
    s1 = g.sections[1].data
    tris = [struct.unpack_from("<3H", s1, i * 20) for i in range(g.counts()["triangles"])]
    for obj, start in zip(part_objs, starts):
        d = canon.load(obj)
        if not canon.editable(d):
            continue
        mine = start + d["src"][topology.triangles(d["faces"], d["face_uv"])[0]]
        for i, x in enumerate(topology.carry_flags(mine.tolist(), d["tri_flags"], tris)):
            if x is not None:
                struct.pack_into("<H", s1, i * 20 + 6, x)


def piece_file(f: dict, i: int, src) -> dict:
    """``file_parts`` of one piece of file part ``i`` alone (its particles ``src``, indices in the part), as a file
    of that one part, numbered as the piece's Part is (``_recognise``)."""
    sel = np.flatnonzero(f["part_of"] == i)[np.asarray(src, np.int64)]
    to = np.full(len(f["part_of"]), -1, np.int64)
    to[sel] = np.arange(len(sel))
    tk = [k for k, t in enumerate(f["tris"]) if (to[t] >= 0).all()]
    return {**f, "count": len(sel), "part_of": np.zeros(len(sel), np.int64), "pos": f["pos"][sel],
            "normal": f["normal"][sel], "skin": f["skin"][sel], "skin_w": f["skin_w"][sel],
            "tris": to[f["tris"][tk]], "tri_uv": f["tri_uv"][tk], "tri_flags": f["tri_flags"][tk],
            "links": [(int(to[a]), int(to[b]), t, tail) for a, b, t, tail in f["links"] if to[a] >= 0 and to[b] >= 0],
            "values": {k: v[sel] for k, v in f["values"].items()}}


def _blocks_as_file(part_objs) -> bool:
    """Whether each part block the Parts make (``props.blocks``) is one file part's Parts, all of them."""
    seen = set()
    for b in props.blocks(part_objs):
        keys = {int(o[canon.FILE_KEY]) if canon.file_part(o) else None for o in b}
        if len(keys) != 1 or None in keys or keys & seen:
            return False
        seen |= keys
    return True


def _file_rows(obj, d, f_part) -> np.ndarray:
    """Each particle's index in the stored file: its file part's run, then its place in the part (``src``)."""
    start = int(np.argmax(f_part == int(obj[canon.FILE_KEY])))
    return start + np.asarray(d["src"], np.int64)


def _write_skins(g, part_objs, rows, arm, notes) -> None:
    """Write the skin of the Parts whose painted weights were taken alone (``structure.adopt_skin``) into their
    particles' records; a bone not yet among the file's skin bones (section 11) is added to them."""
    edited = [(obj, rw) for obj, rw in zip(part_objs, rows) if canon.load(obj).get("skin_edited")]
    if not edited:
        return
    at = next(off for off, name in g.layout.counts.items() if name == "joint_table")
    n11 = g.counts()["joint_table"]
    s11 = g.sections[11].data
    table = _u32s(g, 11, n11).tolist()
    bones = [b.name for b in arm.data.bones] if arm is not None else []
    added = []
    s0 = g.sections[0].data
    for obj, rw in edited:
        d = canon.load(obj)
        slot = {}
        for k, name in enumerate(d["nodes"]):
            if name.startswith("#"):
                bone = int(name[1:])
            elif name in bones:
                bone = bones.index(name)
            else:
                raise ExportError(f"{obj.name}: its skin bone {name} is no bone of the armature")
            if bone not in table:
                if len(table) >= gpuc.skin_limit(g.layout):
                    raise ExportError(f"{obj.name}: the file holds {len(table)} skin bones, no room for {name}")
                table.append(bone)
                added.append(name)
            slot[k] = table.index(bone)
        for i in range(canon.count(d)):
            u8 = np.round(d["skin_w"][i] * 255).astype(int)
            gpuc.write_skin(s0, int(rw[i]) * gp.PARTICLE, [slot[int(b)] for b in d["skin"][i]], u8.tolist(),
                            g.layout)
    if added:
        g.sections[11].data = bytearray(np.asarray(table, "<u4").tobytes()) + s11[4 * n11:]
        struct.pack_into("<I", g.header, at, len(table))
        notes.append(Info(f"Skin bones added to the file: {', '.join(added[:5])}"
                          + (f" and {len(added) - 5} more" if len(added) > 5 else "")))


def file_part_objects(part_objs) -> list:
    """The Parts of an imported cloth that are its file's, in the file's part order; the others were made in
    the editor."""
    return sorted((o for o in part_objs if canon.file_part(o)), key=lambda o: int(o[canon.FILE_KEY]))


def _batch_of(sizes, welded, notes, keep=None) -> np.ndarray:
    """Each particle's batch, the Parts in their stored order: ``keep`` (a batch per Part) while it still holds no
    more than ``BATCH_LIMIT`` particles a batch and no weld spans two, else ``gpuc_build.batches``."""
    limit = gpuc_build.BATCH_LIMIT
    if keep is not None:
        keep = list(np.unique(keep, return_inverse=True)[1])            # numbered from 0 in order
        ok = (all(a <= b for a, b in zip(keep, keep[1:]))
              and np.bincount(keep, weights=sizes).max(initial=0) <= limit
              and all(keep[a] == keep[b] for a, b in welded))
        keep = keep if ok else None
    of_part = keep if keep is not None else gpuc_build.batches(sizes, welded)
    out = np.repeat(np.asarray(of_part, np.int64), sizes)
    big = int(np.bincount(out).max(initial=0))
    if big > limit:
        notes.append(f"A batch holds {big} particles; batches usually hold up to {limit}, a single large Part "
                     f"sometimes more. If the cloth does not simulate in game, split the Part")
    return out


def _one_batch(outputs, batch_of) -> None:
    """Keep each driven joint's particles in the batch of its heaviest; a joint that loses some sums to 1 again."""
    for o in outputs:
        if not o["particles"]:
            continue
        b = batch_of[o["particles"][int(np.argmax(o["weights"]))]]
        keep = [(p, w) for p, w in zip(o["particles"], o["weights"]) if batch_of[p] == b]
        if len(keep) == len(o["particles"]):
            continue
        total = sum(w for _, w in keep)
        o["particles"], o["weights"] = [p for p, _ in keep], [w / total for _, w in keep]


NAMES_UNKNOWN = "Joint Indices As Imported: the driven joints' bones were not recorded at import (no mesh collection)"


def _joint_names_known(head, arm, joints: int) -> bool:
    """Whether the import recorded the bones of the file's ``joints`` driven joints (``_mesh_palette`` needs them)."""
    return arm is not None and len(head.get(JOINTS_KEY, ())) == joints


def _mesh_palette(coll, head, arm, joints, mesh_coll, mesh_file, gpuc_path, notes) -> list[int]:
    """Each driven joint's index among the mesh's weighted bones (From Mesh); raises ``ExportError`` when a joint's
    bone is unknown or has no weights."""
    names = list(head.get(JOINTS_KEY, ()))
    if arm is None or len(names) != joints:
        raise ExportError("its driven joints were not found at import (no mesh collection): export As Imported")
    weighted = export_weighted(coll, arm, mesh_coll, mesh_file, gpuc_path, notes)
    lost = [k for k, n in enumerate(names) if n not in weighted]
    if lost:
        raise ExportError(f"{len(lost)} driven joints have no weighted bone in the mesh "
                          f"({', '.join(names[k] or '(none)' for k in lost[:3])}): export As Imported")
    return [weighted.index(n) for n in names]


def _re4_properties(pg):
    """Return a JSON-ready snapshot of a property group, hidden fields included, so clipboard or API edits count."""
    out = {}
    for prop in pg.bl_rna.properties:
        name = prop.identifier
        if name == "rna_type" or prop.is_readonly and prop.type not in {"POINTER", "COLLECTION"}:
            continue
        value = getattr(pg, name)
        if prop.type == "POINTER":
            out[name] = _re4_properties(value) if isinstance(value, bpy.types.PropertyGroup) else (value.name if value else None)
        elif prop.type == "COLLECTION":
            out[name] = [_re4_properties(v) for v in value]
        else:
            out[name] = list(value) if getattr(prop, "array_length", 0) else value
    return out


RE4_MAPPING = 3          # an RE4 import older than this keeps no skin or driven joints: imported again


def _snapshot_re4(coll, cfg_objs):
    head = props.header(coll)
    head["ree_gpuc_re4_mapping"] = RE4_MAPPING
    for i, obj in enumerate(cfg_objs):
        obj["ree_gpuc_re4_index"] = i
    for obj, pg in [(head, head.ree_gpuc_header)] + [(o, o.ree_gpuc_config) for o in props.configs(coll)] + [
            (o, o.ree_gpuc_part) for o in props.parts(coll)]:
        obj["ree_gpuc_re4_baseline"] = json.dumps(_re4_properties(pg))
        obj["ree_gpuc_re4_transform"] = [float(v) for row in obj.matrix_basis for v in row]


def _re4_changes(obj, pg, allowed, ignored=()):
    if "ree_gpuc_re4_baseline" not in obj:
        raise ExportError(f"{obj.name}: not an original RE4 object")
    before = json.loads(obj["ree_gpuc_re4_baseline"])
    now = _re4_properties(pg)
    changed = {k: v for k, v in now.items() if before.get(k) != v}
    unsupported = set(changed) - set(allowed) - set(ignored)
    if unsupported:
        raise ExportError(f"{obj.name}: RE4 cannot edit {', '.join(sorted(unsupported))}")
    transform = [float(v) for row in obj.matrix_basis for v in row]
    if not np.allclose(transform, list(obj["ree_gpuc_re4_transform"]), rtol=1e-6, atol=1e-6):
        raise ExportError(f"{obj.name}: RE4 cannot change object transforms")
    return {k: v for k, v in changed.items() if k in allowed}


def _re4_rewritten(coll, head, part_objs) -> bool:
    """Whether an imported RE4 cloth is written again from its Parts (``_build_cloth``): a Part added, or one whose
    particles or faces changed, or another Drive than its file's; else its values are patched into the file."""
    file_objs = file_part_objects(part_objs)
    source = re4.File(stored_file(coll))
    drives = not source.flags & 4
    return (len(file_objs) < len(part_objs) or any(canon.edited(o) or canon.attached(o) for o in file_objs)
            or (head.ree_gpuc_header.drive_mode == "VERTICES") != drives or _re4_renamed(coll, part_objs, source))


def _re4_renamed(coll, part_objs, source) -> bool:
    """Whether an imported RE4 cloth's names, roots, Configs or colliders changed (``_re4_rewritten``)."""
    cfgs = props.configs(coll)
    if sorted(o.get(canon.RE4_INDEX_KEY, -1) for o in cfgs) != list(range(source.c["configs"])):
        return True                                   # a Config added or removed
    if any(o.name != o.get(RE4_NAME_KEY, o.name) for o in cfgs):
        return True
    for obj in part_objs:
        was = json.loads(obj.get("ree_gpuc_re4_baseline", "{}"))
        if any(getattr(obj.ree_gpuc_part, k) != was.get(k) for k in ("part_name", "use_root_joint", "root_joint")) \
                or (obj.ree_gpuc_part.config.name if obj.ree_gpuc_part.config else None) != was.get("config"):
            return True
    head = props.header(coll)
    if RE4_COLLIDERS_KEY in head.keys():
        arm = _cloth_armature(coll)
        return _re4_colliders(coll, arm, [], True) != source.records()["colliders"]
    return False


def _re4_skin_rows(obj, d, remap) -> dict:
    """Each particle's (8 remap places, 8 weights in 255ths, heaviest first) of an RE4 Part whose painted weights
    were taken alone; a skin bone is "#k", place k of the mesh's remap, or a bone of ``remap`` (``RE4_REMAP_KEY``)."""
    places = []
    for name in d["nodes"]:
        if name.startswith("#"):
            places.append(int(name[1:]))
        elif name in remap:
            places.append(remap.index(name))
        else:
            raise ExportError(f"{obj.name}: its skin bone {name} is not one of its file's mesh's weighted bones"
                              if remap else f"{obj.name}: its skin bone {name} is not one of its file's (#0, #1, ...)")
    rows = {}
    for i in range(canon.count(d)):
        w = np.asarray(d["skin_w"][i], float)
        order = [k for k in np.argsort(-w, kind="stable") if w[k] > 0][:8]
        q = np.floor(w[order] / max(w[order].sum(), 1e-9) * 255 + 0.5).astype(int)
        q[0] += 255 - int(q.sum())
        idx = [places[int(d["skin"][i][k])] for k in order]
        rows[i] = (idx + [0] * (8 - len(idx)), q.tolist() + [0] * (8 - len(q)))
    return rows


RE4_CHANGED = "its particles or triangles differ from its RE4 file's: import it again"


def _build_re4(coll, head, cfg_objs, part_objs):
    arm = next((o.ree_gpuc_part.armature for o in part_objs if o.ree_gpuc_part.armature), None)
    notes = (["The armature is posed, but an RE4 file keeps its rest positions. Put the armature in its rest pose "
              "to match a mesh exported now"] if posed_armature(arm) else [])
    raw = stored_file(coll)
    source = re4.File(raw)
    f = source.geometry()
    configs = sorted(cfg_objs, key=lambda o: o.get("ree_gpuc_re4_index", -1))
    parts = sorted(part_objs, key=lambda o: o.get("ree_gpuc_re4_index", -1))
    want = [i for i in range(source.c["parts"]) if (f["part_of"] == i).any()]
    if ([o.get("ree_gpuc_re4_index", -1) for o in configs] != list(range(source.c["configs"]))
            or [o.get("ree_gpuc_re4_index", -1) for o in parts] != want):
        raise ExportError("RE4 cannot add, remove or replace Parts or Configs")
    if RE4_COLLIDERS_KEY not in head.keys() and any(
            r.name in coll.all_objects for r in collision.roots(bpy.context.scene) + collision.planes(bpy.context.scene)):
        raise ExportError("the colliders of an RE4 file imported without its mesh collection stay as its file holds "
                          "them: import it again with the mesh collection to edit them")
    header = _re4_changes(head, head.ree_gpuc_header, {"max_velocity"}, {"reference_clsp"})
    cfg_changes = [_re4_changes(o, o.ree_gpuc_config, re4.CONFIG) for o in configs]
    part_changes = [{} for _ in range(source.c["parts"])]
    particle_changes, tails, skins = {}, {}, {}
    part_by_index = {}
    arm_obj = arm if arm is not None and arm.type == "ARMATURE" and RE4_REMAP_KEY in head.keys() else None
    inv = np.linalg.inv(ROTATE_BACK @ np.array(arm_obj.matrix_world, float)) if arm_obj is not None else np.eye(4)
    at = (f["pos"] @ inv[:3, :3].T + inv[:3, 3]).astype(np.float32)        # as ``import_keep`` placed them
    for obj in parts:
        i = obj["ree_gpuc_re4_index"]
        part_by_index[i] = obj
        ignored = {f + "_range" for f in canon.FIELD_NAMES[1:]} | {"link_preset", "vertical", "ring", "shear", "bend"}
        part_changes[i] = _re4_changes(obj, obj.ree_gpuc_part, re4.PART, ignored)
        if not canon.locked(obj) or canon.mismatch(obj):
            raise ExportError(f"{obj.name}: {RE4_CHANGED}")
        sel = np.where(f["part_of"] == i)[0]
        d = canon.load(obj)
        tris = f["tris"][(f["part_of"][f["tris"]] == i).all(axis=1)] - int(sel[0])
        if (canon.count(d) != len(sel) or not np.array_equal(d["co"], at[sel])
                or not np.array_equal(d["tris"], tris)):
            raise ExportError(f"{obj.name}: {RE4_CHANGED}")
        values = canon.values(obj, d)
        for name, value in values.items():
            original = f["values"][name][sel] if name in f["values"] else np.full(len(sel), canon.DEFAULTS[name],
                                                                                  np.float32)   # no section 28
            changed = np.flatnonzero(value != original)
            if len(changed) and name not in re4.PARTICLE_VALUES:
                raise ExportError(f"RE4 has no particle field {name}")
            for j in changed:
                particle_changes.setdefault(int(sel[j]), {})[name] = float(value[j])
        if d.get("skin_edited"):
            skins.update({int(sel[j]): row for j, row in _re4_skin_rows(obj, d, list(head.get(RE4_REMAP_KEY, ()))).items()})
    # Only links whose tail changed and edited welds are patched; other tails stay byte-exact.
    per_part = {i: canon.link_tails(o, canon.load(o)) for i, o in part_by_index.items()}
    taken = collections.Counter()
    starts = {i: int(np.flatnonzero(f["part_of"] == i)[0]) for i in part_by_index}
    welded = {}
    weld_pairs = []
    for obj, pa, ia, pb, ib in weld.welds(coll):
        if pa in parts and pb in parts:
            pair = (starts[pa["ree_gpuc_re4_index"]] + ia, starts[pb["ree_gpuc_re4_index"]] + ib)
            welded[pair] = obj
            weld_pairs.append(pair)
    expected_pairs = [(a, b) for a, b, _, _ in f["links"] if f["part_of"][a] != f["part_of"][b]]
    if collections.Counter(weld_pairs) != collections.Counter(expected_pairs):
        raise ExportError("RE4 cannot add, remove or change welded particle pairs")
    for k, (a, b, typ, tail) in enumerate(f["links"]):
        i, other = int(f["part_of"][a]), int(f["part_of"][b])
        if i != other:
            obj = welded.get((a, b))
            if obj is None:
                raise ExportError("RE4 cannot remove an imported weld")
            if obj.get(weld.EDITED_KEY):
                if obj.ree_gpuc_weld.link_type != typ:
                    raise ExportError("RE4 cannot change weld link types")
                tails[k] = gp.tail_bytes(*obj.ree_gpuc_weld.tail())
        else:
            now = gp.tail_bytes(*map(float, per_part[i][taken[i]]))
            if now != bytes(tail):
                tails[k] = now
            taken[i] += 1
    try:
        return re4.patch(raw, header, cfg_changes, part_changes, particle_changes, tails, skins), notes
    except ValueError as e:
        raise ExportError(str(e)) from e


def mesh_armature_or(mesh_coll, arm):
    found = next((o for o in mesh_coll.all_objects if o.type == "ARMATURE"), None)
    return found or arm


def _joint_hash(coll, arm, joint, stored):
    """A joint's hash: its name's while it is a bone (mesh or reference skeleton), else the imported one, else None."""
    if reference.bone_owner(coll, arm, joint) is not None:
        return gpuc_build.name_hash(joint)
    if stored:
        return stored & 0xFFFFFFFF
    return None


def shape_records(coll, arm, notes) -> tuple:
    """(section 14, section 15): the cloth's own planes and spheres, each kind by name; one on no joint, a sphere's
    radius <= 0 or a plane's normal 0 is left out with a note."""
    planes, spheres = b"", b""
    for root in by_name(r for r in collision.roots(bpy.context.scene) if r.name in coll.all_objects):
        c = root.ree_gpuc_capsule
        if not collision.is_sphere(c):
            continue
        h = _joint_hash(coll, arm, c.joint_a, c.hash_a)
        if h is None or c.radius_a <= 0:
            notes.append(f"{root.name}: {COLLIDER_LEFT_OUT}")
            continue
        spheres += struct.pack("<II8x3ff", h, root.get(PAIR_KEY, NO_JOINT) & 0xFFFFFFFF, *c.offset_a, c.radius_a)
    for obj in by_name(o for o in collision.planes(bpy.context.scene) if o.name in coll.all_objects):
        pl = obj.ree_gpuc_plane
        n = np.asarray(pl.normal, float)
        h = _joint_hash(coll, arm, pl.joint, pl.joint_hash)
        if h is None or np.linalg.norm(n) < 1e-9:
            notes.append(f"{obj.name}: {PLANE_LEFT_OUT}")
            continue
        if abs(np.linalg.norm(n) - 1.0) > 1e-6:          # a unit normal is written as it is
            n = n / np.linalg.norm(n)
        planes += struct.pack("<II8x3ff", h, NO_JOINT, *n, pl.distance)
    return planes, spheres


def capsule_records(coll, arm, notes) -> list:
    """Return the cloth's capsules as section 16 records (its spheres too while ``own_shapes`` is off); a joint on no
    bone falls back to its imported hash, and a capsule with neither, or a radius <= 0, is left out. Both cases add
    a note."""
    out = []
    native = own_shapes(coll)
    if not native and any(o.name in coll.all_objects for o in collision.planes(bpy.context.scene)):
        notes.append("Collision planes left out: import the file again to write planes")
    for root in by_name(r for r in collision.roots(bpy.context.scene) if r.name in coll.all_objects):
        c = root.ree_gpuc_capsule
        if native and collision.is_sphere(c):
            continue
        hashes = []
        for joint, stored in ((c.joint_a, c.hash_a), (c.joint_b, c.hash_b)):
            if reference.bone_owner(coll, arm, joint) is not None:
                hashes.append(gpuc_build.name_hash(joint))
            elif stored:
                hashes.append(stored & 0xFFFFFFFF)
            else:
                hashes.append(None)
        if None in hashes or c.radius_a <= 0 or c.radius_b <= 0:
            notes.append(f"{root.name}: {COLLIDER_LEFT_OUT}")
            continue
        out.append((*hashes, tuple(c.offset_a), c.radius_a, tuple(c.offset_b), c.radius_b))
    return out


def _write_capsules(g, coll, arm, notes) -> None:
    """Write the cloth's own capsules, and its spheres and planes when ``own_shapes`` (else the file's stay)."""
    caps = capsule_records(coll, arm, notes)
    g.set_capsules(b"".join(struct.pack("<II8x3ff3ff", ha, hb, *oa, ra, *ob, rb) for ha, hb, oa, ra, ob, rb in caps))
    struct.pack_into("<I", g.header, gp.offset_of(gp.ext_of(g.layout), "capsules"), len(caps))
    if own_shapes(coll):
        g.set_planes_spheres(*shape_records(coll, arm, notes))


def _contiguous(part_of) -> bool:
    """Whether each part's particles form one run; the runs may come in any order."""
    return all(np.ptp(idx) + 1 == len(idx) for idx in (np.where(part_of == p)[0] for p in np.unique(part_of)))


def _write_blocks(g, h, cfg_objs, part_objs, part_vals, notes, arm=None, starts=None, vertices=False,
                  part_blocks=None, rows=None) -> None:
    """``vertices``: the file drives mesh vertices, so Kernel Flags bit 2 is cleared instead of set."""
    header = g.header
    game = gp.ext_of(g.layout)
    values = {name: getattr(h, name) for name in gp.header_fields(game)}
    values["calculate_mode"] = h.bl_rna.properties["calculate_mode"].enum_items[h.calculate_mode].value
    if vertices:                                      # the bit follows Drive
        values["kernel_flags"] &= ~4
    else:
        values["kernel_flags"] |= 4
    gp.write_header(header, values, game)
    # configs and their curves' keys
    key_base = g.sections[12].offset
    blocks, keys = bytearray(), bytearray()
    for obj in cfg_objs:
        cfg = obj.ree_gpuc_config
        c = {name: getattr(cfg, name) for name in gp.CONFIG}
        curves = {}
        for name in gp.CURVES:
            curve = getattr(cfg, name)
            ks = sorted(((k.time, k.value, k.bl_rna.properties["type"].enum_items[k.type].value, k.in_tangent,
                          k.in_weight, k.out_tangent, k.out_weight) for k in curve.keys), key=lambda x: x[0])
            curves[name] = {**{f: getattr(curve, f) for f in gp.CURVE}, "keys": ks}
        block, kb = gp.config_block(c, curves, key_base, len(keys))
        blocks += block
        keys += kb
    g.sections[8].data = bytearray(blocks)
    g.sections[12].data = bytearray(keys)
    # part blocks, their names, every particle's values, part and config
    # Keep what precedes the names in section 22: an Onimusha file may hold a second section 21 block there (count at
    # header 0x60), which has no table slot of its own.
    part_blocks = part_blocks or [[k] for k in range(len(part_objs))]   # each a part block: its Parts' indices
    names, at = gp.names_section([part_objs[b[0]].ree_gpuc_part.part_name for b in part_blocks])
    before = min((off for sec, off in g.refs.get("sec6", []) if sec == 22), default=0)
    g.sections[22].data = bytearray(bytes(g.sections[22].data[:before]) + names)
    g.refs["sec6"] = [(22, before + off) for off in at]
    s6, s0 = bytearray(), g.sections[0].data
    s28 = g.sections[28].data if 28 in g.sections else bytearray()
    starts = starts or np.cumsum([0] + [len(v["sim_weight"]) for v in part_vals]).tolist()
    for bk, members in enumerate(part_blocks):
        obj = part_objs[members[0]]                   # a Part Group's Parts share its block settings
        p = obj.ree_gpuc_part
        config = cfg_objs.index(p.config)
        known = reference.bone_owner(reference.cloth_of(obj), arm, p.root_joint) is not None
        root = p.root_joint if p.use_root_joint and known else None
        block = bytearray(gp.part_block({name: getattr(p, name) for name in gp.PART}, config, p.part_name, root))
        if p.use_root_joint and root is None and ROOT_HASH_KEY in obj.keys():      # the file's, kept
            struct.pack_into("<II", block, 0x18, 1, obj[ROOT_HASH_KEY] & 0xFFFFFFFF)
        elif p.use_root_joint and root is None:
            notes.append(f"{obj.name}: its root joint {p.root_joint or '(none)'} is not a bone: written without one")
        s6 += block
        for k in members:
            vals = part_vals[k]
            for i in range(len(vals["sim_weight"])):
                row = int(rows[k][i]) if rows is not None else starts[k] + i     # rows: a piece's, scattered
                at_ = row * gp.PARTICLE
                for field, off in gp.PARTICLE_VALUES.items():
                    v = float(np.clip(vals[field][i], 0.0, 1.0)) if field == "sim_weight" else float(vals[field][i])
                    s0[at_ + off:at_ + off + 4] = np.float32(v).tobytes()
                at28 = row * gp.SEC28
                if at28 + gp.SEC28 <= len(s28):
                    for field, off in gp.SEC28_VALUES.items():
                        s28[at28 + off:at28 + off + 4] = np.float32(vals[field][i]).tobytes()
                s0[at_ + 0x28:at_ + 0x30] = np.array([bk, config], "<u4").tobytes()
    g.sections[6].data = s6
    struct.pack_into("<I", header, gp.offset_of(game, "parts"), len(part_blocks))
    struct.pack_into("<I", header, gp.offset_of(game, "configs"), len(cfg_objs))


# --- imported cloths ------------------------------------------------------------------------------------------

RAW_KEY = "ree_gpuc_raw"                 # on the header of an imported cloth: its file (base64)
RAW_GAME_KEY = "ree_gpuc_raw_game"       # beside it: the file's game (extension), for a DD2 file (``read_file``)
ROOT_HASH_KEY = "ree_gpuc_root_hash"     # on a Part whose root joint the armature lacks: the file's hash


class ImportProblem(Exception):
    pass


def keeps_structure(coll) -> bool:
    head = props.header(coll) if coll is not None else None
    return head is not None and RAW_KEY in head.keys()


def stored_file(coll) -> bytes:
    head = props.header(coll)
    raw = base64.b64decode(head[RAW_KEY])
    if head.get(RAW_GAME_KEY) == gp.DD2_EXT:
        gpuc.tag(raw, gpuc.DD2)
    return raw


def read_file(path: str) -> bytes:
    """A .gpuc file's bytes, a DD2 file's game remembered (``gpuc.tag``): its bytes look like RE9's."""
    raw = open(path, "rb").read()
    if path.endswith(gp.DD2_EXT):
        gpuc.tag(raw, gpuc.DD2)
    return raw


def mesh_armature(mesh_coll):
    arm = next((o for o in mesh_coll.all_objects if o.type == "ARMATURE"), None) if mesh_coll is not None else None
    if arm is None:
        raise ImportProblem("pick the mesh collection (the RE Mesh Editor's, with its armature)")
    return arm


def _u32s(g, section, n) -> np.ndarray:
    return np.frombuffer(bytes(g.sections[section].data)[:4 * n], "<u4").astype(np.int64)


def file_parts(raw: bytes) -> dict:
    """Return a .gpuc's structure in game space: particles (skin as full mesh bone indices, u8 weights), triangles
    and UVs, links (a, b, type, tail), output joints and the file's own capsules."""
    if re4.matches(raw):
        out = re4.File(raw).geometry()
        for field in gp.SEC28_VALUES:                  # RE4 has no section 28
            out["values"][field] = np.full(out["count"], canon.DEFAULTS[field], np.float32)
        out.setdefault("planes", [])                    # RE4 keeps its own in the file
        out.setdefault("spheres", [])
        return out
    g = gpuc.Gpuc(raw)
    game = gp.ext_of(g.layout)
    c = g.counts()
    P, T, L = c["particles"], c["triangles"], c["links"]
    s0 = bytes(g.sections[0].data)
    p0 = np.frombuffer(s0[:P * gp.PARTICLE], np.uint8).reshape(P, gp.PARTICLE)
    q = p0[:, 0x54:0x58].copy().view("<u4")[:, 0]
    normal = np.column_stack([(q >> s & 0x3FF) / 1023 * 2 - 1 for s in (0, 10, 20)])
    t11 = _u32s(g, 11, c["joint_table"])
    skin_idx, skin_w = [], []
    for i in range(P):
        idx, w = gpuc.read_skin(s0, i, g.layout)
        skin_idx.append([int(t11[k]) if wk and k < len(t11) else -1 for k, wk in zip(idx, w)])
        skin_w.append(list(w))
    tb = bytes(g.sections[1].data)
    tris = np.array([struct.unpack_from("<3H", tb, i * 20) for i in range(T)], np.int64).reshape(-1, 3)
    tri_uv = np.array([struct.unpack_from("<6H", tb, i * 20 + 8) for i in range(T)], float).reshape(-1, 3, 2) / 65535
    tri_flags = np.array([struct.unpack_from("<H", tb, i * 20 + 6)[0] for i in range(T)], np.int64)
    lb, ty = bytes(g.sections[2].data), bytes(g.sections[29].data)
    links = [(*struct.unpack_from("<HH", lb, k * 16), struct.unpack_from("<I", ty, k * 4)[0],
              lb[k * 16 + 8:k * 16 + 16]) for k in range(L)]
    J, S = c["joints"], c["joint_slots"]
    flags = struct.unpack_from("<I", raw, gp.header_fields(game)["kernel_flags"][0])[0]
    joints = []
    if flags & 4 and J:
        t23 = _u32s(g, 23, J)
        s24, s25 = bytes(g.sections[24].data), bytes(g.sections[25].data)
        for j in range(J):
            slots = [struct.unpack_from("<if", s24, (j * S + k) * 8) for k in range(S)]
            used = [(k, cp, w) for k, (cp, w) in enumerate(slots) if cp >= 0]
            off = [np.frombuffer(s25[(j * S + k) * 48 + 36:(j * S + k) * 48 + 48], "<f4").astype(float)
                   for k, _, _ in used]
            rot = [np.frombuffer(s25[(j * S + k) * 48:(j * S + k) * 48 + 36], "<f4").astype(float).reshape(3, 3)
                   for k, _, _ in used]
            joints.append({"palette": int(t23[j]), "drivers": [(cp, w) for _, cp, w in used], "offsets": off,
                           "rotations": rot})
    caps = []
    s16 = bytes(g.sections[16].data) if 16 in g.sections else b""
    for k in range(c["capsules"] if s16 else 0):
        ha, hb = struct.unpack_from("<II", s16, k * 48)
        v = struct.unpack_from("<8f", s16, k * 48 + 16)
        caps.append((ha, hb, v[0:3], v[3], v[4:7], v[7]))
    shapes = {}
    for sec, name in ((14, "planes"), (15, "spheres")):     # (joint hash, second joint hash, xyz, w)
        data = bytes(g.sections[sec].data) if sec in g.sections else b""
        shapes[name] = [(*struct.unpack_from("<II", data, k * 32), struct.unpack_from("<3f", data, k * 32 + 16),
                         struct.unpack_from("<f", data, k * 32 + 28)[0]) for k in range(len(data) // 32)]
    frames = np.frombuffer(bytes(g.sections[26].data)[:P * 48], "<f4").reshape(-1, 3, 4) if joints else None
    return {"g": g, "game": game, "count": P, "pos": p0[:, 0x48:0x54].copy().view("<f4").astype(float),
            "part_of": p0[:, 0x28:0x2C].copy().view("<u4")[:, 0].astype(np.int64), "normal": normal,
            "skin": np.array(skin_idx, np.int64), "skin_w": np.array(skin_w, float), "tris": tris,
            "tri_uv": tri_uv, "tri_flags": tri_flags, "links": links, "joints": joints, "caps": caps, **shapes,
            "frames": frames,
            "flags": flags, "vertex": None if flags & 4 else vertex_drive_info(raw),
            "values": {**{field: p0[:, off:off + 4].copy().view("<f4")[:, 0].astype(np.float32)
                          for field, off in gp.PARTICLE_VALUES.items()}, **_sec28_values(g, P)}}


def stored_part_values(obj, fields) -> dict:
    """The particle values ``fields`` of an imported Part as its stored file holds them; {} when the cloth keeps
    no file or the Part's particles are no longer the file's."""
    coll = reference.cloth_of(obj)
    if coll is None or not keeps_structure(coll) or canon.edited(obj):
        return {}
    f = file_parts(stored_file(coll))
    sel = np.flatnonzero(f["part_of"] == int(obj[canon.FILE_KEY])) if canon.file_part(obj) else []
    if len(sel) and canon.FILE_PIECE_KEY in obj.keys():          # a piece of the part
        sel = sel[np.asarray(obj[canon.KEY]["src"], np.int64)]
    if len(sel) != int(obj[canon.KEY]["count"]):
        return {}
    return {field: f["values"][field][sel] for field in fields if field in f["values"]}


def _sec28_values(g, P) -> dict:
    """Section 28's values per particle; the defaults where the file holds no record for every particle."""
    s28 = bytes(g.sections[28].data) if 28 in g.sections else b""
    if len(s28) < P * gp.SEC28:
        return {field: np.full(P, canon.DEFAULTS[field], np.float32) for field in gp.SEC28_VALUES}
    rows = np.frombuffer(s28[:P * gp.SEC28], "<f4").reshape(P, -1)
    return {field: rows[:, off // 4].astype(np.float32) for field, off in gp.SEC28_VALUES.items()}


def _shape(typ, a, b, pos) -> int:
    """Return a link's ``grid.SHAPES`` index from its type and, for type 0, its direction (game space, y up)."""
    if typ == 1:
        return 2
    if typ != 0:
        return 3
    return 0 if gpuc_build.direction(pos[a], pos[b]) == "vert" else 1


JOINTS_KEY = "ree_gpuc_joints"           # on an imported cloth's header: each driven joint's bone ("" none found)
RE4_REMAP_KEY = "ree_gpuc_re4_remap"     # ... of RE4 with a mesh: the bones its skin places and joints index
RE4_COLLIDERS_KEY = "ree_gpuc_re4_colliders"  # ... and its colliders imported as objects, written from them
RE4_SECOND_KEY = "ree_gpuc_re4_second"  # on an RE4 file's sphere or plane: the second joint name its file gives
RE4_NAME_KEY = "ree_gpuc_re4_name"       # on an RE4 file's Config: its object name as imported (its file name)


def _bind(f: dict, j: dict) -> np.ndarray:
    """Return a driven joint's bind position (game space): its first particle plus the bind offset in that frame."""
    cp = j["drivers"][0][0]
    return f["pos"][cp] + f["frames"][cp][:, :3].astype(float).T @ j["offsets"][0]


MOVED = 1e-3      # m: a driven bone this far from where its file binds it has moved (the import's tolerance)


def moved_joints(coll, arm) -> dict:
    """The imported cloth's driven joints whose bones lie over ``MOVED`` from where the file binds them: {joint index:
    (bone name, distance)}. The export binds them again at the armature's rest."""
    if arm is None or arm.type != "ARMATURE" or not keeps_structure(coll):
        return {}
    f = file_parts(stored_file(coll))
    names = list(props.header(coll).get(JOINTS_KEY, ()))
    if not f["joints"] or f["frames"] is None or len(names) != len(f["joints"]):
        return {}
    to_game = ROTATE_BACK @ np.array(arm.matrix_world, float)
    out = {}
    for k, (name, j) in enumerate(zip(names, f["joints"])):
        b = arm.data.bones.get(name) if name else None
        if b is None or not j["drivers"]:
            continue
        far = float(np.linalg.norm((to_game @ np.r_[b.head_local, 1.0])[:3] - _bind(f, j)))
        if far > MOVED:
            out[k] = (name, far)
    return out


def locked_problems(obj) -> list:
    """Return problems of an imported Part against its armature: missing skin or driven bones, or driven
    bones over ``MOVED`` from where the file binds them when the Part cannot be written again (else the export binds
    them again); [] when none or not applicable."""
    coll = reference.cloth_of(obj)
    arm = obj.ree_gpuc_part.armature
    if coll is None or arm is None or arm.type != "ARMATURE":
        return []
    d = canon.load(obj)
    missing = [b for b in d["nodes"] if not b.startswith("#") and b not in arm.data.bones]
    if missing:
        return [f"{len(missing)} skin bones are gone: {', '.join(missing[:4])}"]
    if not keeps_structure(coll):
        return []
    f = file_parts(stored_file(coll))
    if not canon.file_part(obj):
        return []
    k = int(obj[canon.FILE_KEY])
    names = list(props.header(coll).get(JOINTS_KEY, ()))
    if not f["joints"] or f["frames"] is None or len(names) != len(f["joints"]):
        return []
    to_game = ROTATE_BACK @ np.array(arm.matrix_world, float)
    gone, far = [], []
    for name, j in zip(names, f["joints"]):
        if not name or not j["drivers"] or f["part_of"][j["drivers"][0][0]] != k:
            continue
        b = arm.data.bones.get(name)
        if b is None:
            gone.append(name)
            continue
        far.append(float(np.linalg.norm((to_game @ np.r_[b.head_local, 1.0])[:3] - _bind(f, j))))
    if gone:
        return [f"{len(gone)} driven bones are gone: {', '.join(gone[:4])}"]
    moved = [x for x in far if x > MOVED]
    if moved and not (canon.editable(d) or canon.attached(obj)):
        return [f"{len(moved)} driven bones moved off where the file binds them (up to {max(moved) * 100:.2f} cm), "
                f"and its particles keep the file's places, so they cannot be bound again: move the bones back"]
    return []


def joint_bones(f: dict, arm, weighted=None) -> tuple:
    """Match each driven joint's bind position to the nearest bone head; return (names, "" where none is within
    1 mm; distances). Where several heads lie within 1 mm, the bone the joint's index names among ``weighted``
    (the mesh's weighted bones) is taken when it is one of them."""
    if not f["joints"] or f["frames"] is None:
        return [], []
    to_game = ROTATE_BACK @ np.array(arm.matrix_world, float)
    names = [b.name for b in arm.data.bones]
    heads = np.array([(to_game @ np.r_[b.head_local, 1.0])[:3] for b in arm.data.bones])
    out, dist = [], []
    for j in f["joints"]:
        if not j["drivers"]:
            out.append("")
            dist.append(float("inf"))
            continue
        d = np.linalg.norm(heads - _bind(f, j), axis=1)
        k = int(np.argmin(d))
        named = weighted[j["palette"]] if weighted and 0 <= j["palette"] < len(weighted) else None
        if named in names and d[names.index(named)] <= 1e-3:
            k = names.index(named)
        out.append(names[k] if d[k] <= 1e-3 else "")
        dist.append(float(d[k]))
    return out, dist


def mesh_weighted(path: str, arm):
    """The weighted bones of the .mesh beside the .gpuc at ``path`` when its skeleton is ``arm``'s, else None."""
    found = companion_mesh(path)[0] if path else ""
    try:
        names, weighted = mesh_file_bones(found) if found else ([], [])
    except ExportError:
        return None
    return weighted if weighted and names == [b.name for b in arm.data.bones] else None


def check_keep_re4(raw: bytes, f: dict, arm, mesh_coll, path: str = "") -> tuple:
    """(the mesh's weighted bones in its remap order, each driven joint's bone, notes) of an RE4 file imported with
    the mesh collection: RE4 skins and drives by place in the mesh's remap, the .mesh beside the .gpuc's when its
    skeleton is ``arm``'s, else the mesh collection's weighted bones as the RE Mesh Editor exports them. Raises
    ``ImportProblem`` when the file names a place the mesh lacks."""
    notes = []
    weighted = mesh_weighted(path, arm)
    if weighted is None:
        try:
            weighted = weighted_bones(arm, mesh_coll)
        except ExportError as e:
            raise ImportProblem(f"{e}: pick the mesh this .gpuc belongs to") from e
        notes.append("No .mesh with this armature's skeleton beside the .gpuc: its skin and driven joints are named "
                     "by the mesh collection's weighted bones in armature order")
    used = [int(b) for b in f["skin"][f["skin"] >= 0]] + [int(j["palette"]) for j in f["joints"]]
    if used and max(used) >= len(weighted):
        raise ImportProblem(f"its skinning names place {max(used)} of the mesh's weighted bones, the mesh has "
                            f"{len(weighted)}: pick the mesh this .gpuc belongs to")
    count = re4.File(raw).records()["header"]["remap_len"]
    if count != len(weighted):
        notes.append(f"Its file counts {count} weighted bones of the mesh, the mesh has {len(weighted)}: check that "
                     f"it is the mesh this .gpuc belongs to")
    return weighted, [weighted[int(j["palette"])] for j in f["joints"]], notes


def check_keep(f: dict, arm, mesh_coll, path: str = "") -> tuple:
    """Return (each driven joint's bone, notes) for the file on this armature; raises ``ImportProblem`` when it
    does not fit. The .mesh beside ``path`` (``mesh_weighted``) settles joints on bones that share a place."""
    notes = []
    bones = [b.name for b in arm.data.bones]
    if not f["flags"] & 4 and f["vertex"] is None:
        raise ImportProblem("its Kernel Flags lack Mesh Multi Joint Deform and it drives no mesh vertices the "
                            "editor reads")
    used = f["skin"][f["skin"] >= 0]
    if len(used) and used.max() >= len(bones):
        raise ImportProblem(f"its skinning names bone {int(used.max())}, the armature has {len(bones)}: pick the "
                            f"mesh this .gpuc belongs to")
    from_file = mesh_weighted(path, arm)
    joints, dist = joint_bones(f, arm, from_file)
    lost = [x for n, x in zip(joints, dist) if not n]
    if joints and len(lost) == len(joints):
        raise ImportProblem("none of its driven joints sits on a bone of this armature: pick the mesh this .gpuc "
                            "belongs to")
    if lost:
        notes.append(f"{len(lost)} of {len(joints)} driven joints sit on no bone (the nearest "
                     f"{min(lost) * 1000:.1f} mm off): their indices are kept as they are")
    try:
        weighted = from_file or weighted_bones(arm, mesh_coll)
        moved = sum(1 for n, j in zip(joints, f["joints"]) if n and (n not in weighted or weighted.index(n) != j["palette"]))
        if moved:
            notes.append(f"{moved} driven joints' indices differ from the mesh's as the RE Mesh Editor exports it: "
                         f"export with Joint Indices 'From Mesh' once the mesh is exported again")
    except ExportError:
        pass                                          # no mesh to compare the indices with
    return joints, notes


def import_keep(path: str, mesh_coll=None) -> tuple:
    """Import the file as a new cloth (its Parts as in the file, the file stored on the header for export);
    return (collection, notes). Without a mesh collection the header is rotated as the RE Mesh Editor rotates its
    armature, so the shape lands where the mesh import would put it."""
    raw = read_file(path)
    is_re4 = re4.matches(raw)
    arm = mesh_armature(mesh_coll) if mesh_coll is not None else None
    f = file_parts(raw)
    remap = None
    if arm is not None and is_re4:
        remap, joints, notes = check_keep_re4(raw, f, arm, mesh_coll, path)
    elif arm is not None:
        joints, notes = check_keep(f, arm, mesh_coll, path)
    else:
        if not is_re4 and not f["flags"] & 4 and f["vertex"] is None:
            raise ImportProblem("its Kernel Flags lack Mesh Multi Joint Deform and it drives no mesh vertices the "
                                "editor reads")
        joints, notes = [], []
    if not _contiguous(f["part_of"]):
        raise ImportProblem("a part's particles are not all together")
    r = gp.read(raw)
    bones = [b.name for b in arm.data.bones] if arm is not None else []
    by_hash = {gpuc_build.name_hash(b): b for b in bones}
    coll = generate.new_collection(file_stem(path), arm)
    head = props.header(coll)
    if arm is None:
        head.matrix_world = Matrix(np.linalg.inv(ROTATE_BACK).tolist())   # game space under it, as on an armature
    head[RAW_KEY] = base64.b64encode(raw).decode("ascii")
    head[RAW_GAME_KEY] = r["ext"]
    head[SOURCE_KEY] = path
    set_asset_path(coll, path)
    head[JOINTS_KEY] = joints
    if remap is not None:
        head[RE4_REMAP_KEY] = remap
    head.ree_gpuc_header.game = r["ext"]
    _set_header(head.ree_gpuc_header, r["header"], notes)
    head.ree_gpuc_header.mesh_path = guess_mesh_path(path, raw)
    cfg_objs = _set_configs(coll, arm, r["configs"], notes)
    if not is_re4:                                    # joints the armature lacks: named from the reference skeleton
        found, more = reference.resolve(coll, arm, _joint_hashes(f, r))
        by_hash.update(found)
        notes += more
    inv = np.linalg.inv(ROTATE_BACK @ np.array(arm.matrix_world, float)) if arm is not None else np.eye(4)
    # rebuilt by _build_cloth, which writes one simulation LOD
    lods = not is_re4 and any(struct.unpack_from("<I", raw, gp.offset_of(r["ext"], n))[0]
                              for n in ("interpolations", "restrictions"))
    editable = is_re4 or (bool(f["flags"] & 4) or f["vertex"] is not None) and not lods
    fixed = []                                        # parts whose links do not follow from their faces
    for i, block in enumerate(r["parts"]):
        sel = np.where(f["part_of"] == i)[0]
        if not len(sel):
            continue
        first, n = int(sel[0]), len(sel)
        tri_keep = [k for k, t in enumerate(f["tris"]) if first <= t[0] < first + n]
        link_keep = [ln for ln in f["links"] if first <= ln[0] < first + n and first <= ln[1] < first + n]
        bone_name = ((lambda b: remap[b]) if remap is not None else (lambda b: bones[b]) if bones  # noqa: E731
                     else (lambda b: f"#{b}"))
        names = sorted({bone_name(b) for b in f["skin"][sel].ravel() if b >= 0})
        index = {b: k for k, b in enumerate(names)}
        data = {
            "locked": True, "count": n, "tile": len(props.parts(coll)),
            "co": (f["pos"][sel] @ inv[:3, :3].T + inv[:3, 3]).astype(np.float32),
            "normal": f["normal"][sel] @ inv[:3, :3].T,
            "tris": f["tris"][tri_keep] - first, "tri_uv": f["tri_uv"][tri_keep],
            "links": np.array([(a - first, b - first, t, _shape(t, a, b, f["pos"])) for a, b, t, _ in link_keep],
                              np.int64).reshape(-1, 4),
            "tails": np.array([gp.tail_values(tail) for *_, tail in link_keep], np.float32).reshape(-1, 4),
            "nodes": names,
            "skin": np.array([[index[bone_name(b)] if b >= 0 else 0 for b in row] for row in f["skin"][sel]],
                             np.int64),
            "skin_w": (f["skin_w"][sel] / 255.0).astype(np.float32),
            **{field: f["values"][field][sel] for field in canon.FIELD_NAMES}}
        quads = None
        if editable:
            quads = topology.quads(data["tris"], data["tri_uv"], data["links"][:, :3].tolist(), extra=True)
        if quads is not None:
            data["faces"], data["face_uv"], bend, long = quads
            data["editable"] = True
            data["tri_flags"] = [x or 0 for x in topology.carry_flags(
                data["tris"].tolist(), f["tri_flags"][tri_keep],
                topology.triangles(data["faces"], data["face_uv"])[0].tolist())]
        elif editable:
            fixed.append(block["part_name"] or f"part {i}")
        welded = bool(np.any((f["part_of"][[ln[0] for ln in f["links"]]] == i)
                             != (f["part_of"][[ln[1] for ln in f["links"]]] == i))) if f["links"] else False
        one = welded or is_re4                        # RE4 writes one part record per Part
        pieces = _pieces(data, f["tri_flags"][tri_keep]) if quads is not None and not one else None
        group = None
        for k, piece in enumerate(pieces or [data]):
            piece["tile"] = len(props.parts(coll))
            if quads is not None:
                piece["diagonal_bend"], piece["long_bend"] = bend, long
            keys = {canon.FILE_KEY: i, **({canon.RE4_INDEX_KEY: i} if is_re4 else {}),
                    **({canon.FILE_PIECE_KEY: k} if pieces else {})}
            obj = _new_locked_part(coll, arm, cfg_objs[min(block["config"], len(cfg_objs) - 1)], block, piece,
                                   keys)
            _set_part(obj, block, r["tails"][i], None, cfg_objs, notes)
            if block["use_root_joint"] and block["root_hash"] not in by_hash:
                obj[ROOT_HASH_KEY] = gp.signed(block["root_hash"])
            if group is None:
                group = props.group_of(obj)
            else:
                props.put_in_group(obj, group)
    _keep_capsules(coll, arm, f["caps"], by_hash, notes)
    _keep_shapes(coll, arm, f, by_hash, notes)
    _keep_welds(coll, f, notes)                       # after the collisions: the chain editor's order
    if arm is not None:                               # where the file's particles sit on its mesh
        from . import anchors
        bpy.context.view_layer.update()
        for obj in props.parts(coll):
            anchors.record(obj, mesh_coll)
    if is_re4 and f["vertex"] is not None:
        _rebuild_drive_re4(props.header(coll), f, path, notes)
    elif f.get("vertex"):
        _rebuild_drive(props.header(coll).ree_gpuc_header, f, path, notes)
    if is_re4:
        if arm is not None:
            _keep_re4_colliders(coll, arm, re4.File(raw).records()["colliders"], notes)
        for obj, c in zip(cfg_objs, re4.File(raw).records()["configs"]):     # named as the file names them
            obj.name = c["name"]
            obj[RE4_NAME_KEY] = obj.name
        _snapshot_re4(coll, cfg_objs)
    return coll, list(dict.fromkeys(notes))


def _keep_welds(coll, f, notes) -> list:
    """Create one weld per pair of parts the file links, with the commonest tail and type; return the names of
    welds whose links differ. An imported cloth still exports each link's own tail until the weld is edited."""
    objs = {int(o[canon.FILE_KEY]): o for o in reversed(file_part_objects(props.parts(coll)))}   # a welded part is
    start = {int(p): int(np.argmax(f["part_of"] == p)) for p in np.unique(f["part_of"])}          # one Part
    groups = collections.defaultdict(list)
    for a, b, t, tail in f["links"]:
        pa, pb = int(f["part_of"][a]), int(f["part_of"][b])
        if pa != pb:
            groups[(pa, pb)].append((a - start[pa], b - start[pb], t, tail))
    mixed = []
    for (pa, pb), links in sorted(groups.items()):
        tails = collections.Counter(tail for *_, tail in links)
        types = collections.Counter(t for _, _, t, _ in links)
        obj = weld.new(coll, objs[pa], objs[pb], [(ia, ib) for ia, ib, _, _ in links],
                       gp.tail_values(tails.most_common(1)[0][0]), types.most_common(1)[0][0])
        if len(tails) > 1 or len(types) > 1:
            mixed.append(obj.name)
    return mixed


def _pieces(data: dict, file_flags) -> list | None:
    """The pieces of cloth of an imported part (``data``, with faces) as parts of their own: their particles in the
    part's order, ``src`` each one's index in the part; None when its faces are one piece, or a particle or a link
    lies on none or across two. ``file_flags``: the tangent flags of the part's triangles in the file."""
    faces, n = data["faces"], int(data["count"])
    par = list(range(n))

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x
    for fc in faces:
        for v in fc[1:]:
            par[find(v)] = find(fc[0])
    roots = sorted({find(int(v)) for fc in faces for v in fc}, key=lambda r: min(v for v in range(n) if find(v) == r))
    if len(roots) < 2 or len({int(v) for fc in faces for v in fc}) != n:
        return None
    root = np.array([find(v) for v in range(n)])
    links = np.asarray(data["links"], np.int64).reshape(-1, 4)
    if (root[links[:, 0]] != root[links[:, 1]]).any():
        return None
    corner_at = np.concatenate([[0], np.cumsum([len(fc) for fc in faces])])
    out = []
    for r in roots:
        idx = np.flatnonzero(root == r)
        to = np.full(n, -1, np.int64)
        to[idx] = np.arange(len(idx))
        fk = [k for k, fc in enumerate(faces) if root[fc[0]] == r]
        tk = [k for k, t in enumerate(data["tris"]) if root[t[0]] == r]
        lk = np.flatnonzero(root[links[:, 0]] == r)
        used = sorted({int(b) for b, w in zip(data["skin"][idx].ravel(), data["skin_w"][idx].ravel()) if w > 0})
        node_to = {b: k for k, b in enumerate(used)}
        piece = {**data, "count": len(idx), "co": data["co"][idx], "normal": data["normal"][idx],
                 "tris": to[data["tris"][tk]], "tri_uv": data["tri_uv"][tk],
                 "links": np.column_stack([to[links[lk, 0]], to[links[lk, 1]], links[lk, 2:]]).reshape(-1, 4),
                 "tails": data["tails"][lk], "nodes": [data["nodes"][b] for b in used],
                 "skin": np.vectorize(lambda b: node_to.get(int(b), 0))(data["skin"][idx]).reshape(len(idx), -1),
                 "skin_w": data["skin_w"][idx],
                 "faces": [tuple(int(to[v]) for v in faces[k]) for k in fk],
                 "face_uv": np.concatenate([data["face_uv"][corner_at[k]:corner_at[k + 1]] for k in fk]),
                 "src": idx, **{field: data[field][idx] for field in canon.FIELD_NAMES}}
        piece["tri_flags"] = [x or 0 for x in topology.carry_flags(
            piece["tris"].tolist(), [file_flags[k] for k in tk],
            topology.triangles(piece["faces"], piece["face_uv"])[0].tolist())]
        out.append(piece)
    return out


def _new_locked_part(coll, arm, config, block, data, keys=None) -> bpy.types.Object:
    """A new imported Part holding ``data``, with the object keys ``keys`` set before its mesh is built."""
    name = generate.unique_name("GPUC_PART_", "_" + (block["part_name"] or "part"))
    obj = bpy.data.objects.new(name, bpy.data.meshes.new(name))
    obj["TYPE"] = props.PART_TYPE
    coll.objects.link(obj)
    obj.hide_render = True
    obj.show_wire = True
    obj.show_in_front = bpy.context.scene.ree_gpuc.in_front != "BEHIND"
    p = obj.ree_gpuc_part
    p.armature, p.uv_tile = arm, data["tile"]
    p.config = config
    if "diagonal_bend" in data:                  # before its links are stored: they hold the diagonals that differ
        p.diagonal_bend, p.long_bend = data["diagonal_bend"], data["long_bend"]
    for k, v in (keys or {}).items():
        obj[k] = v
    canon.fit_ranges(obj, data)
    canon.store(obj, data)
    canon.build_mesh(obj)
    return obj


def _keep_capsules(coll, arm, caps, by_hash, notes) -> None:
    missing = 0
    for ha, hb, oa, ra, ob, rb in caps:
        a, b = by_hash.get(ha, f"HASH_{ha}"), by_hash.get(hb, f"HASH_{hb}")
        missing += (ha not in by_hash) + (hb not in by_hash)
        collision.new_capsule(coll, arm, a, oa, ra, b, ob, rb, gp.signed(ha), gp.signed(hb))
    if missing:
        notes.append(f"{missing} capsule ends name joints the armature lacks: kept at its origin with their hashes")


SHAPES_KEY = "ree_gpuc_own_shapes"        # on a header: its file's planes and spheres were imported as objects
PAIR_KEY = "ree_gpuc_pair_hash"          # on a sphere: the second joint hash its file holds (effect unknown)
NO_JOINT = gpuc_build.name_hash("")      # a second joint hash naming none


def _keep_shapes(coll, arm, f, by_hash, notes) -> None:
    """Create the file's own spheres and planes (after its capsules, so each kind keeps the file's order)."""
    missing = 0
    for ha, hb, off, r in f["spheres"]:
        a = by_hash.get(ha, f"HASH_{ha}")
        missing += ha not in by_hash
        root = collision.new_capsule(coll, arm, a, off, r, a, off, r, gp.signed(ha), gp.signed(ha), shape="SPHERE")
        if hb != NO_JOINT:
            root[PAIR_KEY] = gp.signed(hb)
            root.id_properties_ui(PAIR_KEY).update(description="Effect unknown. A second joint hash some spheres hold")
    for ha, _, normal, d in f["planes"]:
        a = by_hash.get(ha, f"HASH_{ha}")
        missing += ha not in by_hash
        obj = collision.new_plane(coll, arm, a, normal, d)
        obj.ree_gpuc_plane.joint_hash = gp.signed(ha)
    if missing:
        notes.append(f"{missing} spheres and planes name joints the armature lacks: kept at its origin with their "
                     f"hashes")
    props.header(coll)[SHAPES_KEY] = 1


def own_shapes(coll) -> bool:
    """Whether the cloth writes its spheres and planes to their own sections (else, a cloth imported
    before they were imported, its file's sections stay and its spheres are capsules)."""
    return not keeps_structure(coll) or SHAPES_KEY in props.header(coll).keys()


# --- attaching an imported cloth's Parts to bones -----------------------------------------------------------

NOT_ATTACHED = "Not attached ("           # starts the first note of a file no Part of which attached (``ops``)
NOT_ATTACHED_PART = "Not attached to bones: "   # starts the note of each Part left unattached (``ops``)

def ancestors(arm) -> dict:
    """Each bone's ancestors' names."""
    return {b.name: {p.name for p in b.parent_recursive} for b in arm.data.bones}


def _down_chains(names: list, nc: int, ancestors: dict) -> bool:
    """Whether a lattice of bones (row by row, ``nc`` a row, "" for none) runs down its chains. By the names first:
    neighbours down a column more often differ only in their trailing number (JacketASec_00, JacketASec_01) than
    neighbours along a row (JacketASec_00, JacketBSec_00); with names that do not tell (one bone per particle, all
    named alike), by the hierarchy: neighbours down a column share more ancestors (a chain's bones, or bones hung
    off one chain)."""
    def stem(n):
        return re.sub(r"[\d_.]+$", "", n)

    def shared(a, b):
        return len((ancestors.get(a, set()) | {a}) & (ancestors.get(b, set()) | {b}))
    down = [(names[j], names[j + nc]) for j in range(len(names) - nc) if names[j] and names[j + nc]]
    along = [(names[j], names[j + 1]) for j in range(len(names) - 1)
             if j % nc != nc - 1 and names[j] and names[j + 1]]
    if not down or not along:
        return True
    by_name = [float(np.mean([stem(a) == stem(b) for a, b in pairs])) for pairs in (down, along)]
    if abs(by_name[0] - by_name[1]) > 0.25:
        return by_name[0] > by_name[1]
    return float(np.mean([shared(a, b) for a, b in down])) > float(np.mean([shared(a, b) for a, b in along]))


def _placements(faces, n: int, pos):
    """Each way the part's quads lie on a rows-by-columns lattice (``topology.unfold``, either axis down the
    columns, either way along each, a ring started at each column): (rows, cols, closed, each particle's lattice
    point, its row): the file's own order first, then the top row highest and the columns in ``grid.order_columns``'
    order."""
    coord, seams = topology.unfold(faces)
    if len(coord) != n:
        return
    ring = None
    if seams:
        offsets = {(abs(x), abs(y)) for x, y in seams}
        if len(offsets) != 1 or 0 not in next(iter(offsets)):
            return
        ring = next(iter(offsets))
    xy = np.array([coord[k] for k in range(n)], np.int64)
    found = []
    for ax in (0, 1):
        if ring is not None and ring[ax]:              # the ring goes round the rows, not down the columns
            continue
        for flip_r in (1, -1):
            r = xy[:, ax] * flip_r
            r = r - r.min()
            rows = int(r.max()) + 1
            for flip_c in (1, -1):
                c = xy[:, 1 - ax] * flip_c
                if ring is None:
                    c = c - c.min()
                    found.append((rows, int(c.max()) + 1, False, r * (int(c.max()) + 1) + c, r))
                    continue
                period = ring[1 - ax]
                for s in range(period):
                    cc = (c - s) % period
                    found.append((rows, period, True, r * period + cc, r))

    def lower(cand):                                   # the top row lower than the bottom one
        return float(np.mean(pos[cand[4] == 0, 1])) < float(np.mean(pos[cand[4] == cand[4].max(), 1]))

    def unlike_columns(cand):
        """How far the columns' order is from ``grid.order_columns``' (game space: x across, z to the front)."""
        rows, cols, closed, point, r = cand
        top = [pos[(r == 0) & (point % cols == c)] for c in range(cols)]
        if any(not len(t) for t in top):
            return (1, 0)
        top = np.array([t.mean(axis=0) for t in top])
        if not closed:
            return (int(top[0, 0] > top[-1, 0]), 0)
        angle = np.arctan2(top[:, 0], top[:, 2]) % (2 * np.pi)
        turning = float(np.mean((np.diff(np.append(angle, angle[0])) % (2 * np.pi)) < np.pi))
        return (int(turning < 0.5), int(np.argsort(np.argsort(angle))[0]))
    found.sort(key=lambda cand: (not (cand[3] == np.arange(n)).all(), lower(cand), unlike_columns(cand)))
    yield from found


def _shape_of(faces, n: int, rows: int, cols: int, closed: bool, point) -> tuple:
    """The ``grid.Shape`` a placement of the part's quads makes (cells without a quad left out, two particles on a
    point a slit's copies) and each particle's index in it; (None, None) when the quads are not that shape's."""
    span = cols if closed else cols - 1
    if rows < 2 or cols < 2 or (closed and cols < 3):
        return None, None
    on = collections.defaultdict(list)
    for k in range(n):
        on[int(point[k])].append(k)
    if any(len(v) > 2 for v in on.values()):
        return None, None
    cell_of = []
    for q in faces:
        r = sorted({int(point[v]) // cols for v in q})
        c = sorted({int(point[v]) % cols for v in q})
        if len(r) != 2 or r[1] != r[0] + 1 or len(c) != 2:
            return None, None
        left = c[0] if c[1] == c[0] + 1 else (c[1] if closed and c == [0, cols - 1] else None)
        if left is None:
            return None, None
        cell_of.append(r[0] * span + left)
    if len(set(cell_of)) != len(cell_of):
        return None, None
    mask = sorted(set(range((rows - 1) * span)) - set(cell_of))
    copy = np.zeros(n, np.int64)
    cut = collections.defaultdict(set)
    for p, ks in on.items():
        if len(ks) == 2:
            right = [k for k in ks if any(k in q and cell % span == p % cols for q, cell in zip(faces, cell_of))]
            if len(right) != 1:
                return None, None
            copy[right[0]] = 1
            cut[p % cols].add(p // cols)
    slits = []
    for c, rs in cut.items():
        top = min(rs) - 1
        if rs != set(range(top + 1, rows)):
            return None, None
        slits.append((c, top))
    try:
        sh = grid.shape(rows, cols, closed, mask, slits)
    except grid.GridError:
        return None, None
    index = {(int(p), int(c)): i for i, (p, c) in enumerate(zip(sh.point, sh.copy))}
    to = [index.get((int(point[k]), int(copy[k]))) for k in range(n)]
    if len(sh) != n or None in to or len(set(to)) != n:
        return None, None
    if {frozenset(to[v] for v in q) for q in faces} != {frozenset(q) for q in sh.faces}:
        return None, None
    return sh, np.array(to, np.int64)


def _recognise(f: dict, i: int, bones: list, above=None, heads=None) -> tuple:
    """Return (layout, links {(a, b, type): tail}, ``grid.links``) for a file part the generator could make, else
    (None, reason, None). Its quads are laid out on a lattice by unfolding them, whatever its particles' order: cells
    without a quad are left out of its shape, two particles on a point are a slit's. The layout's ``order`` gives
    the file part's particle for each of the layout's, and the links are in the layout's indices. The bone nodes
    must lie on a sub-lattice, each column's down its chain when ``above`` (each bone's ancestors) is given (a
    placement across the chains taken only when no other fits, as for one bone per particle): the
    particles on their skin bones' heads (``heads``, game space, by bone index), else the particles skinned to a
    single bone, some files skinning each bone's particles halfway down it; up to 3 rows over it and under it are
    anchor and hem rows."""
    sel = np.where(f["part_of"] == i)[0]
    base, n = int(sel[0]), len(sel)
    own = {(min(a, b) - base, max(a, b) - base, t): tail for a, b, t, tail in f["links"]
           if base <= a < base + n and base <= b < base + n}
    keep = [k for k, t in enumerate(f["tris"]) if base <= t[0] < base + n]
    q = topology.quads(f["tris"][keep] - base, f["tri_uv"][keep], [(a, b, t) for a, b, t in own])
    alone = int(((f["skin_w"][sel] > 0).sum(1) == 1).sum())
    free = "" if alone else " (a free-form mesh: no particle follows one bone alone)"
    if q is None or any(len(fc) != 4 for fc in q[0]):
        return None, "its links are not the ones its quads make" + free, None
    faces = [tuple(int(v) for v in fc) for fc in q[0]]
    skin, sw, pos = f["skin"][sel], f["skin_w"][sel], f["pos"][sel]
    why = f"its {n} particles and their quads lie on no rows-by-columns grid" + free
    rank = 0                                           # how far the best placement got: its reason is given
    fallback = None
    for rows, cols, closed, point, _ in _placements(faces, n, pos):
        sh, to = _shape_of(faces, n, rows, cols, closed, point)
        if sh is None:
            continue
        order = np.empty(n, np.int64)
        order[to] = np.arange(n)
        mine = {(int(min(to[a], to[b])), int(max(to[a], to[b])), t): tail for (a, b, t), tail in own.items()}
        gl = None
        for long in (False, True):
            for bend in (True, False):
                cand = grid.links(rows, cols, closed, bend, sh.mask, sh.slits, long)
                if len(cand) == len(mine) and {(int(a), int(b), int(t)) for a, b, t, _ in cand} == set(mine):
                    gl = cand
                    break
            if gl is not None:
                break
        if gl is None:
            if rank < 1:
                rank, why = 1, "its links are not the ones its grid makes"
            continue
        lay, why_not = _lattice(skin[order], sw[order], pos[order], sh, bones, bend, above, heads)
        if lay is None:
            step = 2 + _LATTICE_STEPS.index(why_not)
            if step > rank:
                rank, why = step, why_not
            continue
        lay.update(mask=list(sh.mask), slits=[tuple(x) for x in sh.slits], order=order.tolist(), long_bend=long)
        across = lay.pop("across", False)               # its columns run across the chains: another may not
        own_order = bool((to == np.arange(n)).all())    # the file's particles in the grid's order (one we wrote)
        if own_order and not across:
            return lay, mine, gl
        rank_of = (not own_order) + 2 * across
        if fallback is None or rank_of < fallback[0]:
            fallback = (rank_of, (lay, mine, gl))
    if fallback is not None:
        return fallback[1]
    return None, why, None


def _left_out_bone(p: int, sh, skin, sw, taken: set, sr: int, sc: int):
    """The bone of a lattice node with no particle: the one bone the particles within a bone's step of it are
    skinned to that no node there is, else None."""
    rows, cols = sh.rows, sh.cols
    r0, c0 = divmod(p, cols)
    near = set()
    for r in range(max(r0 - sr - 1, 0), min(r0 + sr + 2, rows)):
        for dc in range(-sc - 1, sc + 2):
            c = (c0 + dc) % cols if sh.closed else c0 + dc
            if 0 <= c < cols and sh.first[r * cols + c] >= 0:
                k = sh.first[r * cols + c]
                near.update(int(b) for b, x in zip(skin[k], sw[k]) if x > 0)
    left = near - taken
    return left.pop() if len(left) == 1 else None


_LATTICE_STEPS = ("its particles skinned to one bone alone lie on no lattice of its grid",
                  "a bone sits on two of its particles", "its bones down a column are not one chain")


def bone_heads(arm) -> np.ndarray:
    """The armature's bone heads in game space, by bone index (``_recognise``)."""
    m = ROTATE_BACK @ np.array(arm.matrix_world, float)
    co = np.array([tuple(b.head_local) for b in arm.data.bones], float).reshape(-1, 3)
    return co @ m[:3, :3].T + m[:3, 3]


def _lattice(skin, sw, pos, sh, bones: list, bend: bool, ancestors=None, heads=None) -> tuple:
    """The bone layout of a part laid out as ``sh``: its anchor and hem rows and its bone nodes' sub-lattice;
    (layout, "") or (None, why not). With ``heads``, nodes by place first (``_recognise``), then by skin."""
    first = sh.first
    why = _LATTICE_STEPS[0]

    def single(p):                                     # the one bone a lattice point's particle follows, else None
        k = first[p]
        return int(skin[k][int(np.argmax(sw[k]))]) if k >= 0 and (sw[k] > 0).sum() == 1 else None

    rules = [(single, True)]
    if heads is not None:
        edges = [np.linalg.norm(pos[q[k]] - pos[q[(k + 1) % 4]]) for q in sh.faces for k in range(4)]
        near = max(0.001, 0.1 * float(np.median(edges)))

        def on_head(p):                                # the skin bone whose head the particle sits on, else None
            k = first[p]
            if k < 0:
                return None
            own = [int(b) for b, x in zip(skin[k], sw[k]) if x > 0 and 0 <= b < len(heads)]
            if not own:
                return None
            d = np.linalg.norm(heads[own] - pos[k], axis=1)
            return own[int(np.argmin(d))] if d.min() < near else None
        rules.insert(0, (on_head, False))
    for node, rows_follow in rules:
        lay, why_not = _lattice_by(node, rows_follow, skin, sw, pos, sh, bones, bend, ancestors)
        if lay is not None:
            return lay, ""
        why = max(why, why_not, key=_LATTICE_STEPS.index)
    return None, why


def _lattice_by(node, rows_follow: bool, skin, sw, pos, sh, bones, bend, ancestors) -> tuple:
    """``_lattice`` with the lattice points' bones from ``node`` (a bone index, None for no node). The bones' rows
    and columns are the ones some node lies on; the rows before and after them are anchor and hem rows, the columns
    beside them (an open grid's) side columns, and with ``rows_follow`` a row or column of nodes on the bones of the
    one next to it is one of those too. A column may lack nodes anywhere (a chain that starts lower, ends early or
    skips a row), as long as it keeps two; a node the shape left out takes the one other bone round it
    (``_left_out_bone``)."""
    rows, cols, closed = sh.rows, sh.cols, sh.closed
    first = sh.first
    bone = [node(p) for p in range(rows * cols)]
    on = {p for p in range(rows * cols) if bone[p] is not None}
    if not on:
        return None, _LATTICE_STEPS[0]
    nrows = sorted({p // cols for p in on})
    ncols = sorted({p % cols for p in on})

    def line(r, along):                                 # the nodes' bones on a row (or a column)
        return [bone[r * cols + c] if along else bone[c * cols + r] for c in (ncols if along else nrows)]

    if rows_follow:                                     # rows and columns that repeat their neighbour's bones
        while len(nrows) > 2 and nrows[1] == nrows[0] + 1 and line(nrows[0], True) == line(nrows[1], True):
            nrows.pop(0)
        while len(nrows) > 2 and nrows[-2] == nrows[-1] - 1 and line(nrows[-1], True) == line(nrows[-2], True):
            nrows.pop()
        if not closed:
            while len(ncols) > 2 and ncols[1] == ncols[0] + 1 and line(ncols[0], False) == line(ncols[1], False):
                ncols.pop(0)
            while len(ncols) > 2 and ncols[-2] == ncols[-1] - 1 and line(ncols[-1], False) == line(ncols[-2], False):
                ncols.pop()
        keep_r, keep_c = set(nrows), set(ncols)
        on = {p for p in on if p // cols in keep_r and p % cols in keep_c}
    above, below = nrows[0], rows - 1 - nrows[-1]
    left, right = (0, 0) if closed else (ncols[0], cols - 1 - ncols[-1])
    if closed and ncols[0] != 0:
        return None, _LATTICE_STEPS[0]                  # another placement starts the ring at a chain
    if len(nrows) < 2 or len(ncols) < 2 or max(above, below) > 3 or 2 * (above + below) >= rows \
            or (not closed and 2 * (left + right) >= cols):
        return None, _LATTICE_STEPS[0]
    at = [r * cols + c for r in nrows for c in ncols]
    if not on <= set(at):
        return None, _LATTICE_STEPS[0]
    found = {p: bone[p] for p in at if bone[p] is not None}
    step_r = max(np.diff(nrows)) - 1
    step_c = max(np.diff(ncols)) - 1
    for p in at:                                        # a node its shape left out: the one other bone round it
        if p not in found and first[p] < 0:
            b = _left_out_bone(p, sh, skin, sw, set(found.values()), step_r, step_c)
            if b is not None:
                found[p] = b
    for c in ncols:                                     # each chain at least two bones, maybe lacking some
        if sum(1 for r in nrows if r * cols + c in found) < 2:
            return None, _LATTICE_STEPS[0]
    names = [bones[found[p]] if p in found else "" for p in at]
    named = [n for n in names if n]
    if len(set(named)) != len(named):
        return None, _LATTICE_STEPS[1]
    across = ancestors is not None and not _down_chains(names, len(ncols), ancestors)
    gap = 0.01
    if above:
        both = [(first[(above - 1) * cols + c], first[above * cols + c]) for c in range(cols)]
        both = [(a, b) for a, b in both if a >= 0 and b >= 0]
        gap = float(np.median([np.linalg.norm(pos[a] - pos[b]) for a, b in both])) if both else 0.01
    row_steps = [int(x) - 1 for x in np.diff(nrows)]
    col_steps = [int(x) - 1 for x in np.diff(ncols)] + ([cols - ncols[-1] + ncols[0] - 1] if closed else [])
    lay = {"node_rows": len(nrows), "node_cols": len(ncols), "sub_rows": int(round(np.mean(row_steps))),
           "sub_cols": int(round(np.mean(col_steps))), "row_steps": row_steps, "col_steps": col_steps,
           "side_cols": [left, right], "closed": closed, "nodes": names, "diagonal_bend": bend,
           "anchor_rows": above, "anchor_gap": gap, "hem_rows": below}
    if across:                                          # taken only when no placement runs down the chains
        lay["across"] = True
    return lay, ""


def _other_diagonal(f, sel, lay) -> bool:
    """Whether every quad of the part, laid out as ``lay`` (``_recognise``), is split at the second-fourth corner
    diagonal; a mixed split returns False."""
    base, n = int(sel[0]), len(sel)
    to = np.empty(n, np.int64)
    to[np.asarray(lay.get("order", np.arange(n)), np.int64)] = np.arange(n)
    mine = {tuple(sorted(int(to[int(v) - base]) for v in t)) for t in f["tris"] if base <= t[0] < base + n}
    quads = grid.shape(lay["rows"], lay["cols"], lay["closed"], lay.get("mask", ()), lay.get("slits", ())).faces
    other = {tuple(sorted(t)) for a, b, c, d in quads for t in ((a, b, d), (b, c, d))}
    return mine == other


def _joint_hashes(f, r) -> list:
    """Return the hashes of the file's capsule ends and part root joints."""
    return [h for c in f["caps"] for h in c[:2]] + [c[0] for c in f["spheres"] + f["planes"]] \
        + [p["root_hash"] for p in r["parts"] if p["use_root_joint"]]


def _remove_cloth(coll) -> None:
    for obj in list(coll.all_objects):
        data = obj.data
        bpy.data.objects.remove(obj)
        if isinstance(data, bpy.types.Mesh) and not data.users:
            bpy.data.meshes.remove(data)
        elif isinstance(data, bpy.types.Armature) and not data.users:
            bpy.data.armatures.remove(data)
    for c in list(coll.children_recursive) + [coll]:
        bpy.data.collections.remove(c)


def _preset_of(part) -> str:
    """Return the link preset whose float32 tails match the Part's as written, else CUSTOM."""
    mine = [gp.tail_bytes(*getattr(part, s).tail()) for s in gp.SHAPES]
    for key, (_, _, tails) in props.LINK_PRESETS.items():
        f32 = [[float(np.float32(x)) for x in t] for t in tails]
        if mine == [gp.tail_bytes(k, k2, lo, hi) if k2 != 1.0 else gp.tail_bytes(k, 1.0, 1.0, 1.0)
                    for k, k2, lo, hi in f32]:
            return key
    return "CUSTOM"


def import_attach(path: str, mesh_coll, force: bool = False) -> tuple:
    """Import the file as a new cloth (``import_keep``) and attach each Part to its bones
    (``structure.attach_to_bones``); return (collection, notes). A Part that is no grid of bones, or whose grid
    changes it (kept with ``force``), stays as imported; when none attaches, the first note starts ``NOT_ATTACHED``.
    A file that drives mesh vertices, other than RE4, is made a cloth generated from the bones (``_rebuild_generated``)."""
    raw = read_file(path)
    f = file_parts(raw)
    is_re4 = re4.matches(raw)                         # its skin and joints name places in the mesh's remap
    if f["vertex"] and not is_re4:
        return _rebuild_generated(path, mesh_coll, force)
    arm = mesh_armature(mesh_coll)
    used = f["skin"][f["skin"] >= 0]
    if not is_re4 and len(used) and used.max() >= len(arm.data.bones):
        raise ImportProblem(f"its skinning names bone {int(used.max())}, the armature has {len(arm.data.bones)}: "
                            f"pick the mesh this .gpuc belongs to")
    from . import structure
    coll, notes = import_keep(path, mesh_coll)
    objs = file_part_objects(props.parts(coll))
    left, changed = [], []
    for obj in objs:
        name = f"part {int(obj[canon.FILE_KEY])} {obj.ree_gpuc_part.part_name}".rstrip()
        if canon.FILE_PIECE_KEY in obj.keys():
            name += f" piece {int(obj[canon.FILE_PIECE_KEY])}"
        try:
            text = structure.attach_to_bones(obj, force)
        except ValueError as e:
            left.append(f"{name}: {e}")
            continue
        if text.startswith(structure.CHANGED):
            changed.append(f"{name}: {text[len(structure.CHANGED):text.index(')')]}")
    if len(left) == len(objs):
        return coll, [f"{NOT_ATTACHED}{'; '.join(left[:2])}"
                      f"{f' and {len(left) - 2} more' if len(left) > 2 else ''}): its Parts stay as in the file"] + notes
    notes = [f"Attached, changed: {c}" for c in changed] + [f"{NOT_ATTACHED_PART}{why}" for why in left] + notes
    return coll, list(dict.fromkeys(notes))


def _rebuild_generated(path: str, mesh_coll, force: bool = False) -> tuple:
    """Import the file as Parts regenerated from the mesh's bones with the file's values; return (collection, notes).

    Each link shape takes its commonest tail, the other links keep theirs (``canon.set_overrides``), and the
    particles keep their offsets from the bones. The rebuild is kept only when its export matches the file's
    ``fingerprint``; otherwise the file is imported as it is (``import_keep``) and the first note starts
    ``NOT_ATTACHED``. ``force`` keeps a mismatching rebuild, but a part that is no grid of bones still falls back.
    Used for files that drive mesh vertices: their imported Parts cannot be attached to bones."""
    raw = read_file(path)
    arm = mesh_armature(mesh_coll)
    f = file_parts(raw)
    if not _contiguous(f["part_of"]):
        raise ImportProblem("a part's particles are not all together")
    bones = [b.name for b in arm.data.bones]
    used = f["skin"][f["skin"] >= 0]
    if len(used) and used.max() >= len(bones):
        raise ImportProblem(f"its skinning names bone {int(used.max())}, the armature has {len(bones)}: pick the "
                            f"mesh this .gpuc belongs to")
    r = gp.read(raw)

    def keep(why):
        coll, notes = import_keep(path, mesh_coll)
        return coll, [f"{NOT_ATTACHED}{why}): its Parts stay as in the file"] + notes

    found = []
    for i in range(len(r["parts"])):
        lay, links, gl = _recognise(f, i, bones, ancestors(arm), bone_heads(arm))
        if lay is None:
            return keep(f"part {i} {r['parts'][i]['part_name']}: {links}")
        found.append((lay, links, gl))
    notes, changed = [], []
    by_hash = {gpuc_build.name_hash(b): b for b in bones}
    to_arm = np.linalg.inv(ROTATE_BACK @ np.array(arm.matrix_world, float))
    coll = generate.new_collection(file_stem(path), arm)
    head = props.header(coll)
    head[SOURCE_KEY] = path
    set_asset_path(coll, path)
    head.ree_gpuc_header.game = r["ext"]
    _set_header(head.ree_gpuc_header, r["header"], notes)
    if f["vertex"]:
        _rebuild_drive(head.ree_gpuc_header, f, path, notes)
    cfg_objs = _set_configs(coll, arm, r["configs"], notes)
    placed, more = reference.resolve(coll, arm, _joint_hashes(f, r))
    by_hash.update(placed)
    notes += more
    for i, (block, (lay, links, gl)) in enumerate(zip(r["parts"], found)):
        sel = np.where(f["part_of"] == i)[0]
        node_co = generate.heads(arm, lay["nodes"])
        lay["centre"] = grid.order_columns(generate.tops(node_co, lay["node_cols"]),
                                         "CLOSED" if lay["closed"] else "OPEN")[2]
        lay.update(generate._particles(lay, node_co))
        obj = generate.new_part(coll, arm, lay, cfg_objs[min(block["config"], len(cfg_objs) - 1)])
        tails = {}
        for a, b, t, s in gl:
            tails.setdefault(gp.SHAPES[s], collections.Counter())[links[(int(a), int(b), int(t))]] += 1
        common = {s: gp.tail_values(c.most_common(1)[0][0]) for s, c in tails.items()}
        _set_part(obj, block, common, None, cfg_objs, notes)
        p = obj.ree_gpuc_part
        p.link_preset = _preset_of(p)
        p.other_diagonal = _other_diagonal(f, sel, lay)
        p.diagonal_bend, p.long_bend = lay["diagonal_bend"], lay.get("long_bend", False)
        if block["use_root_joint"] and block["root_hash"] not in by_hash:
            obj[ROOT_HASH_KEY] = gp.signed(block["root_hash"])
        d = canon.recipe(obj)
        mine = sel[np.asarray(lay["order"], np.int64)]             # the file's particles in the layout's order
        canon.fit_ranges(obj, {field: f["values"][field][mine] for field in canon.FIELD_NAMES})
        for field in canon.FIELD_NAMES:
            d[field] = f["values"][field][mine]
        d["rest_offset"] = (f["pos"][mine] @ to_arm[:3, :3].T + to_arm[:3, 3]) - d["base_co"]   # the file's rest pose
        canon.store(obj, d)
        canon.write_groups(obj)
        default = [common.get(s, (0.0, 1.0, 1.0, 1.0)) for s in gp.SHAPES]
        canon.set_overrides(obj, canon.recipe(obj), [gp.tail_values(links[(int(a), int(b), int(t))])
                                                     for a, b, t, _ in gl], default)
        canon.rebake(obj)
    _keep_capsules(coll, arm, f["caps"], by_hash, notes)
    _keep_shapes(coll, arm, f, by_hash, notes)
    for name in _keep_welds(coll, f, notes):         # after the collisions: the chain editor's order
        changed.append(f"{name}: its links have more than one tail or type (the commonest taken)")
    for obj in weld.objects(coll):                   # a rebuilt weld's pairs are its Parts' shared bones'
        flat = list(obj[weld.PAIRS_KEY])
        if set(weld.pairs(obj)) != set(zip(flat[0::2], flat[1::2])):
            changed.append(f"{obj.name}: its particles are not the ones of the bones its Parts share")
    try:
        mine, _ = build_bytes(coll, mesh_coll)
        changed += differences(fingerprint(mine, bones, arm=arm), fingerprint(raw, bones, arm=arm))
    except ExportError as e:
        changed.append(f"the rebuilt cloth does not export: {e}")
    changed = list(dict.fromkeys(changed))
    if changed and not force:
        _remove_cloth(coll)
        return keep("; ".join(changed[:2]) + (f" and {len(changed) - 2} more" if len(changed) > 2 else ""))
    if changed:
        notes = [f"Attached, changed: {c}" for c in changed] + notes
    return coll, list(dict.fromkeys(notes))


def _rebuild_drive(h, f, path, notes) -> None:
    """Set a rebuilt cloth to drive mesh vertices as the file does: its triangles per vertex, and a Drive Distance
    between its driven and other vertices of the .mesh beside it when one distance parts them."""
    J, S, V, L, out = f["vertex"]
    h.drive_mode = "VERTICES"
    h.drive_slots = min(max(S, 1), vertex_drive.MAX_SLOTS)
    mesh, why = companion_mesh(path)
    try:
        if not mesh:
            raise ExportError(why)
        pos, _, _ = mesh_file_vertices(mesh)
        if len(pos) != V:
            raise ExportError(f"it has {len(pos)} vertices, the .gpuc drives a mesh of {V}")
    except ExportError:
        return                                        # no .mesh to part the vertices by: Drive Distance stays
    near = vertex_drive.distances(pos, vertex_drive.tri_frames(f["pos"], f["tris"])).min(1)
    drv = out >= 0
    inside, outside = near[drv].max(initial=0.0), near[~drv].min(initial=np.inf)
    if inside < outside:
        h.drive_distance = float(min((inside + outside) / 2, inside + 0.01))
    else:
        h.drive_distance = float(inside + 1e-4)


DRIVEN_KEY = "ree_gpuc_driven"     # on an imported RE4 header: the LOD0 vertices its file drives (As Imported)


def _rebuild_drive_re4(head, f, path, notes) -> None:
    """``_rebuild_drive`` for an RE4 file that drives LOD0's vertices (``f["vertex"]``: their indices, the slots
    used): Vertex Selection As Imported keeps them; the Drive Distance parts them from the other LOD0 vertices of
    the .mesh beside it, for By Distance."""
    h = head.ree_gpuc_header
    driven, slots = f["vertex"]
    head[DRIVEN_KEY] = [int(v) for v in driven]
    h.drive_mode = "VERTICES"
    h.drive_selection = "FILE"
    h.drive_slots = min(max(slots, 1), vertex_drive.MAX_SLOTS)
    mesh, why = companion_mesh(path)
    try:
        if not mesh:
            raise ExportError(why)
        pos, lod_of, _ = mesh_file_vertices(mesh)
        pos = pos[lod_of == 0]
        if len(driven) and driven.max() >= len(pos):
            raise ExportError(f"its LOD0 has {len(pos)} vertices, the .gpuc drives vertex {int(driven.max())}")
    except ExportError:
        return                                        # no .mesh to part the vertices by: Drive Distance stays
    near = vertex_drive.distances(pos, vertex_drive.tri_frames(f["pos"], f["tris"])).min(1)
    drv = np.zeros(len(pos), bool)
    drv[driven] = True
    inside, outside = near[drv].max(initial=0.0), near[~drv].min(initial=np.inf)
    if inside < outside:
        h.drive_distance = float(min((inside + outside) / 2, inside + 0.01))
    else:
        h.drive_distance = float(inside + 1e-4)


# --- comparing structures -----------------------------------------------------------------------------------

def fingerprint(raw: bytes, bones=None, weighted=None, arm=None) -> dict:
    """Return the structure two .gpuc must share to count as the same; skin uses bone names when ``bones`` is
    given and driven joints use bound bones when ``arm`` is given, else indices."""
    f = file_parts(raw)

    def name(b):
        return bones[b] if bones and 0 <= b < len(bones) else f"#{b}"

    skin = [tuple(sorted((name(b), int(w)) for b, w in zip(row, ws) if w)) for row, ws in zip(f["skin"], f["skin_w"])]
    ids = joint_bones(f, arm)[0] if arm is not None else [j["palette"] for j in f["joints"]]
    joints = sorted((str(k), tuple(sorted((int(cp), round(float(w), 3)) for cp, w in j["drivers"])))
                    for k, j in zip(ids, f["joints"]))
    driven = tuple(np.flatnonzero(f["vertex"][4] >= 0).tolist()) if f.get("vertex") else None
    return {"parts": np.bincount(f["part_of"]).tolist(), "tris": {tuple(sorted(t)) for t in f["tris"].tolist()},
            "links": {(min(a, b), max(a, b), t) for a, b, t, _ in f["links"]}, "pos": f["pos"], "skin": skin,
            "joints": joints, "caps": [(ha, hb) for ha, hb, *_ in f["caps"]], "driven": driven}


def differences(a: dict, b: dict) -> list:
    """Describe how fingerprint ``b`` (the file) differs from ``a`` (the cloth), most basic first."""
    out = []
    if a["parts"] != b["parts"]:
        return [f"particles per part {a['parts']} / {b['parts']}"]
    if a["tris"] != b["tris"]:
        out.append(f"triangles: {len(b['tris'] - a['tris'])} more, {len(a['tris'] - b['tris'])} fewer")
    if a["links"] != b["links"]:
        out.append(f"links: {len(b['links'] - a['links'])} more, {len(a['links'] - b['links'])} fewer")
    far = float(np.linalg.norm(a["pos"] - b["pos"], axis=1).max()) if len(a["pos"]) else 0.0
    if far > 1e-3:
        out.append(f"rest positions off by up to {far * 1000:.1f} mm")
    skin = sum(x != y for x, y in zip(a["skin"], b["skin"]))
    if skin:
        out.append(f"skinning of {skin} particles differs")
    if a["joints"] != b["joints"]:
        out.append(f"driven joints differ ({len(a['joints'])} / {len(b['joints'])})")
    if a["caps"] != b["caps"]:
        out.append(f"own capsules differ ({len(a['caps'])} / {len(b['caps'])})")
    if a.get("driven") != b.get("driven"):
        count = lambda d: "joints" if d is None else f"{len(d)} vertices"  # noqa: E731
        out.append(f"driven mesh vertices differ ({count(a.get('driven'))} / {count(b.get('driven'))})")
    return out


# --- Update Existing ----------------------------------------------------------------------------------------

def update_existing(path: str, coll, mesh_coll=None) -> list:
    """Write the file's values onto a cloth with the same ``fingerprint``, else raise ``ImportProblem``; return notes.
    Link tails go per link on a locked Part and per shape on a generated one."""
    if path.endswith(re4.EXT) or props.is_re4(coll):
        raise ImportProblem("RE4 imports as a new cloth only; import the file as a new collection")
    raw = read_file(path)
    game, mine_game = gp.ext_of(gpuc.Gpuc(raw).layout), props.header(coll).ree_gpuc_header.game
    if game != mine_game:
        raise ImportProblem(f"a {game_name(game)} file onto a {game_name(mine_game)} cloth: import the file as a new "
                            f"collection")
    arm = mesh_armature(mesh_coll) if mesh_coll is not None else generate._armature(coll)
    if (arm is None or arm.type != "ARMATURE") and not keeps_structure(coll):
        raise ImportProblem("pick the mesh collection (the cloth has no armature)")
    bones = [b.name for b in arm.data.bones] if arm is not None and arm.type == "ARMATURE" else None
    mesh_coll = mesh_coll or (mesh_collection(arm) if bones else None)
    try:
        weighted = weighted_bones(arm, mesh_coll) if mesh_coll is not None else None
    except ExportError:
        weighted = None
    if keeps_structure(coll):
        if any(canon.edited(o) for o in props.parts(coll)):
            raise ImportProblem("its Parts' particles or faces were edited: import the file as a new collection")
        mine = stored_file(coll)
    else:
        if weighted is None:
            raise ImportProblem("pick the mesh collection: comparing a cloth made from bones needs its weighted bones")
        try:
            mine, _ = build_bytes(coll, mesh_coll)
        except ExportError as e:
            raise ImportProblem(f"the cloth cannot be compared: {e}") from e
    diff = differences(fingerprint(mine, bones, weighted), fingerprint(raw, bones, weighted))
    if diff:
        more = f" (and {len(diff) - 2} more)" if len(diff) > 2 else ""
        raise ImportProblem("not the same structure: " + "; ".join(diff[:2]) + more)
    notes = []
    r, f = gp.read(raw), file_parts(raw)
    head = props.header(coll)
    _set_header(head.ree_gpuc_header, r["header"], notes)
    cfg_objs = _set_configs(coll, arm, r["configs"], notes)
    if keeps_structure(coll):                          # each file part's Parts (its pieces)
        pairs = [(o, int(o[canon.FILE_KEY])) for o in file_part_objects(props.parts(coll))]
    else:
        part_blocks = props.blocks(by_name(props.parts(coll)))
        if any(len(b) > 1 for b in part_blocks):
            raise ImportProblem("its Part Groups hold several Parts each: import the file as a new collection")
        pairs = [(b[0], i) for i, b in enumerate(part_blocks)]
    for obj, i in pairs:
        block = r["parts"][i]
        sel = np.where(f["part_of"] == i)[0]
        if canon.FILE_PIECE_KEY in obj.keys():         # a piece of the part
            sel = sel[canon.load(obj)["src"]]
        _set_part(obj, block, r["tails"][i], None, cfg_objs, notes)
        d = canon.load(obj)
        p = obj.ree_gpuc_part
        canon.fit_ranges(obj, {field: f["values"][field][sel] for field in canon.FIELD_NAMES})
        for field in canon.FIELD_NAMES:
            v = f["values"][field][sel]
            d[field] = v
        if d["locked"] and not d["attached"]:
            inside = set(sel.tolist())
            d["tails"] = np.array([gp.tail_values(t) for a, b, _, t in f["links"] if a in inside and b in inside],
                                  np.float32).reshape(-1, 4)
            d["own"] = np.ones(len(d["tails"]), bool)  # the file's tails
        canon.store(obj, d)
        canon.write_groups(obj)
    roots = by_name(rt for rt in collision.roots(bpy.context.scene) if rt.name in coll.all_objects)
    native = own_shapes(coll)
    for root, (_, _, oa, ra, ob, rb) in zip([rt for rt in roots if not (native and collision.is_sphere(
            rt.ree_gpuc_capsule))], f["caps"]):
        c = root.ree_gpuc_capsule
        c.offset_a, c.radius_a, c.offset_b, c.radius_b = oa, ra, ob, rb
    if native:
        for root, (_, _, off, r) in zip([rt for rt in roots if collision.is_sphere(rt.ree_gpuc_capsule)], f["spheres"]):
            c = root.ree_gpuc_capsule
            c.offset_a, c.radius_a, c.offset_b, c.radius_b = off, r, off, r
        planes = by_name(o for o in collision.planes(bpy.context.scene) if o.name in coll.all_objects)
        for obj, (_, _, normal, d) in zip(planes, f["planes"]):
            obj.ree_gpuc_plane.normal, obj.ree_gpuc_plane.distance = normal, d
    _update_welds(coll, f, pairs, notes)
    if keeps_structure(coll):
        head[RAW_KEY] = base64.b64encode(raw).decode("ascii")
        head[RAW_GAME_KEY] = game
    head[SOURCE_KEY] = path
    set_asset_path(coll, path)
    return list(dict.fromkeys(notes))


def _update_welds(coll, f, pairs, notes) -> None:
    """Set each weld's tail and type to the commonest among its file links and clear its edited flag, so a Keep
    Structure cloth exports each link's own tail again. ``pairs``: (Part, its file part)."""
    start = {obj: int(np.argmax(f["part_of"] == k)) for obj, k in pairs}
    by_pair = {(a, b): (t, tail) for a, b, t, tail in f["links"]}
    for obj in weld.objects(coll):
        w = obj.ree_gpuc_weld
        if w.part_a not in start or w.part_b not in start:
            continue
        found = [by_pair.get((start[w.part_a] + ia, start[w.part_b] + ib)) for ia, ib in weld.pairs(obj)]
        found = [x for x in found if x is not None]
        if not found:
            continue
        tails = collections.Counter(tail for _, tail in found)
        types = collections.Counter(t for t, _ in found)
        k, k2, lo, hi = gp.tail_values(tails.most_common(1)[0][0])
        w.k, w.k2, w.lo, w.hi, w.link_type = k, k2, lo, min(hi, props.HI_MAX), types.most_common(1)[0][0]
        if weld.EDITED_KEY in obj.keys():
            del obj[weld.EDITED_KEY]
