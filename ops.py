"""Operators that import, export and edit GPUC cloth, and the msgbus hooks that make the active cloth and Config
follow the selection."""
import os
import re
import struct

import bmesh
import bpy
import numpy as np
from bpy_extras.io_utils import ExportHelper, ImportHelper
from mathutils import Matrix, Vector

from . import canon, collision, fileio, generate, props, sim
from .modules import gpuc_params


def _settings(context):
    return context.scene.ree_gpuc


def refused(op, message: str) -> set:
    """Report the operator's failure, its named problem (``errors``) shown with how to fix it."""
    problem(op, message)
    return {"CANCELLED"}


MESH_CHANGED = "The particle mesh was changed. Leave Edit Mode to restore it first"


def greyed(cls, why: str) -> bool:
    """A ``poll`` result that greys out the operator's button, ``why`` in its tooltip."""
    cls.poll_message_set(why)
    return False


def problem(op, message: str) -> str:
    """Report ``message`` as an error; a named problem (``errors.explain``) gets its name in the report and a popup
    that says what it means and how to fix it. Returns the name, "" for none."""
    from . import errors
    name = errors.show(message)
    op.report({"ERROR"}, f"{message} [{name}]" if name else message)
    return name


def _select_only(context, obj) -> None:
    for o in context.view_layer.objects.selected:
        o.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj


# --- import / export ----------------------------------------------------------------------------------------

def _mesh_guess(context, path=""):
    """Prefer a unique matching mesh for a dropped file before falling back to the current scene selection."""
    if path:
        stem = fileio.file_stem(path).casefold() + ".mesh"
        matches = [c for c in context.scene.collection.children_recursive
                   if re.sub(r"\.\d{3,}$", "", c.name).casefold() == stem
                   and c.get("~TYPE") == "RE_MESH_COLLECTION"]
        if len(matches) == 1:
            return matches[0]
    obj = context.active_object
    if obj is not None and obj.type == "ARMATURE":
        coll = fileio.mesh_collection(obj)
        if coll is not None:
            return coll
    coll = bpy.data.collections.get(context.scene.get("REMeshLastImportedCollection", ""))
    if coll is not None:
        return coll
    meshes = [c for c in bpy.data.collections if any("Main Mesh LOD" in k.name for k in c.children)]
    return meshes[0] if len(meshes) == 1 else None


IMPORT_MODES = [
    ("NEW", "New Cloth", "Create a new GPUC collection from the file: its particles, faces, links, skinning and values, "
                         "with the file kept for export. Values can be edited, and the particles and faces in Edit "
                         "Mode"),
    ("UPDATE", "Update Existing", "Write the file's values onto the GPUC collection it was imported or exported "
                                  "from. Refused if the two structures differ"),
]



def _cloth_of(obj):
    from . import reference
    return reference.cloth_of(obj)

class REE_GPUC_OT_import(bpy.types.Operator, ImportHelper):
    """Import .gpuc files as new cloth, or write their values onto an existing cloth"""
    bl_idname = "ree_gpuc.import_file"
    bl_label = "Import"
    bl_options = {"PRESET", "REGISTER", "UNDO"}

    filter_glob: bpy.props.StringProperty(default="*.gpuc.*", options={"HIDDEN"})
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement, options={"HIDDEN", "SKIP_SAVE"})
    directory: bpy.props.StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})
    import_mode: bpy.props.EnumProperty(name="Import Mode", items=IMPORT_MODES, default="NEW")
    gpuc_collection: bpy.props.StringProperty(name="", description="The GPUC collection that receives the file's values")
    mesh_collection: bpy.props.StringProperty(
        name="", options={"SKIP_SAVE"},
        description="The RE Mesh Editor collection of the mesh this cloth belongs to. Its armature is used "
                             "to name bones, find driven joints, place capsules and attach parts to bones. Without "
                             "it a new cloth is the shape only")
    attach_bones: bpy.props.BoolProperty(
        name="Attach to Bones", default=True,
        description="Attach each part to the mesh's bones, so it is regenerated when they move and its density can "
                    "change. A part that no grid of bone chains reproduces stays as in the file. Parts this editor "
                    "made from bones always attach. Needs the Mesh Collection")
    force_attach: bpy.props.BoolProperty(
        name="Force Attach", default=False,
        description="Attach a part even when its bone grid changes it: its positions, links or skinning become "
                    "the ones the editor generates, so it no longer matches the file and may behave differently "
                    "in game. The changes are reported")

    def invoke(self, context, event):
        if not self.mesh_collection:
            paths = self.paths() if self.directory else []
            mesh = _mesh_guess(context, paths[0] if len(paths) == 1 else "")
            self.mesh_collection = mesh.name if mesh is not None else ""
        target = _settings(context).target
        if target is not None and not self.gpuc_collection:
            self.gpuc_collection = target.name
        if self.directory:                                   # dropped on the 3D view: no file browser
            return context.window_manager.invoke_props_dialog(self, title=f"Import {len(self.paths())} .gpuc")
        return super().invoke(context, event)

    def paths(self) -> list:
        """The files picked or dropped (several when the file browser or a drop gives several)."""
        if self.directory and len(self.files) and self.files[0].name:
            return [os.path.join(self.directory, f.name) for f in self.files]
        return [self.filepath]

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "import_mode", text="")
        if self.import_mode == "UPDATE":
            layout.label(text="GPUC Collection:")
            layout.prop_search(self, "gpuc_collection", bpy.data, "collections", icon="COLLECTION_COLOR_06")
        layout.label(text="Mesh Collection:" if self.import_mode == "NEW" and self.attach_bones
                     else "Mesh Collection (optional):")
        layout.prop_search(self, "mesh_collection", bpy.data, "collections")
        if self.import_mode == "NEW":
            layout.prop(self, "attach_bones")
            sub = layout.row()
            sub.enabled = self.attach_bones
            sub.separator()
            sub.prop(self, "force_attach")
            if not self.mesh_collection:
                layout.label(text="Without a mesh: shape only, not attached to bones, cannot be posed", icon="INFO")

    def execute(self, context):
        paths = self.paths()
        wrong = [os.path.basename(p) for p in paths
                 if not (".gpuc" in os.path.basename(p) and fileio.gp.ext_of_path(p))]
        if wrong:
            return refused(self, f"Only MH Wilds, RE9, Onimusha, DD2 and RE4 .gpuc files can be "
                                 f"imported ({wrong[0]})")
        if self.import_mode == "UPDATE" and len(paths) > 1:
            return refused(self, "Update Existing imports one file at a time")
        mesh = bpy.data.collections.get(self.mesh_collection) if self.mesh_collection else None
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        mode = self.import_mode
        attach = mode == "NEW" and self.attach_bones
        if attach and mesh is None:
            attach = False
        done = []
        for path in paths:
            name = os.path.basename(path)
            try:
                if mode == "UPDATE":
                    coll = bpy.data.collections.get(self.gpuc_collection)
                    if coll is None or not props.is_gpuc_collection(coll):
                        return refused(self, "Choose the GPUC collection that receives the values")
                    notes = fileio.update_existing(path, coll, mesh)
                elif attach:
                    coll, notes = fileio.import_attach(path, mesh, self.force_attach)
                else:
                    coll, notes = fileio.import_keep(path, mesh)
            except fileio.ImportProblem as e:
                problem(self, f"{name} not imported: {e}")
                continue
            except (OSError, ValueError, KeyError, IndexError, struct.error) as e:
                problem(self, f"Cannot read {name}: {e}")
                continue
            _settings(context).target = coll
            done.append(name)
            for note in notes:
                optional = note.startswith((fileio.NOT_ATTACHED, fileio.NOT_ATTACHED_PART))  # attaching is optional
                self.report({"INFO"} if optional else {"WARNING"}, f"{name}: {note}" if len(paths) > 1 else note)
        if not done:
            return {"CANCELLED"}
        context.scene["REEGpucLastImportedVersion"] = int(fileio.gp.ext_of_path(paths[-1])[1:])
        return {"FINISHED"}


class REE_GPUC_FH_import(bpy.types.FileHandler):
    """Import a .gpuc dropped on the 3D view"""
    bl_idname = "REE_GPUC_FH_import"
    bl_label = "RE GPUC import"
    bl_import_operator = "ree_gpuc.import_file"
    # Blender matches only the last extension (the version, shared with other formats); the import refuses non-.gpuc.
    bl_file_extensions = ";".join(fileio.gp.EXTS)

    @classmethod
    def poll_drop(cls, context):
        return context.area is not None and context.area.type == "VIEW_3D"


EXPORT_KEY = "ree_gpuc_last_export"     # on the header and the scene: the path last exported to


class REE_GPUC_OT_export(bpy.types.Operator, ExportHelper):
    """Export a GPUC collection as a .gpuc file"""
    bl_idname = "ree_gpuc.export_file"
    bl_label = "Export"
    bl_options = {"PRESET"}

    filename_ext: bpy.props.EnumProperty(name="", description="The game to export the .gpuc for",
                                         items=fileio.GAMES)
    filter_glob: bpy.props.StringProperty(default="*.gpuc*", options={"HIDDEN"})
    target_collection: bpy.props.StringProperty(name="", description="The GPUC collection to export")
    mesh_collection: bpy.props.StringProperty(
        name="", description="The RE Mesh Editor collection of the mesh this cloth belongs to: with Force Export and "
                             "no matching .mesh, its weighted bones give the driven joints' indices. Leave blank to "
                             "use the armature's collection")
    mesh_file: bpy.props.StringProperty(
        name="Mesh File", description="The exported .mesh whose weighted bones give the driven joints' indices "
                                      "(paste its full path). Blank: the same-name .mesh beside the .gpuc, else the "
                                      "one the last export used", options={"SKIP_SAVE"})
    joint_indices: bpy.props.EnumProperty(
        name="Joint Indices", items=fileio.JOINT_INDICES, default="FILE",
        description="How driven joint indices are written. An imported cloth defaults to As Imported; cloth made "
                    "from bones always uses From Mesh")
    force_export: bpy.props.BoolProperty(
        name="Force Export", default=False, options={"SKIP_SAVE"},
        description="Export without an exported .mesh to check the cloth against: the driven joints' indices then "
                    "come from the scene's weights, and a mesh that does not match makes the cloth behave wrongly "
                    "in game. A cloth that drives mesh vertices still needs the .mesh")

    def invoke(self, context, event):
        coll = _settings(context).target
        if coll is not None and not self.target_collection:
            self.target_collection = coll.name
        if coll is not None:
            head = props.header(coll)
            if head is not None:
                self.filename_ext = head.ree_gpuc_header.game
            name = coll.name.split(".gpuc")[0] + ".gpuc" + self.filename_ext
            # folder: this cloth's last export, else its source file, else the scene's last export
            last = head.get(EXPORT_KEY, "") if head is not None else ""
            source = head.get(fileio.SOURCE_KEY, "") if head is not None else ""
            folder = os.path.dirname(last or source or context.scene.get(EXPORT_KEY, ""))
            self.filepath = os.path.join(folder, name) if folder else name
        target = bpy.data.collections.get(self.target_collection)
        # An imported cloth assumes its original mesh; a cloth made from bones assumes a mesh re-exported by the
        # RE Mesh Editor, whose bone indices follow the new weights.
        self.joint_indices = "FILE" if fileio.keeps_structure(target) else "MESH"
        return super().invoke(context, event)

    def check(self, context):
        """Name the file ``<name>.gpuc<game>``: a dropped ``<name>.mesh.<version>`` gives its name and is the mesh
        the export reads."""
        folder, name = os.path.split(self.filepath)
        name = re.sub(r"\.\d+$", "", name)
        kind = re.search(r"\.(gpuc|mesh)$", name, re.I)
        if kind is not None:
            name = name[:kind.start()]
        changed = False
        if kind is not None and kind.group(1).lower() == "mesh" and os.path.isfile(self.filepath) \
                and self.mesh_file != self.filepath:
            self.mesh_file, changed = self.filepath, True
        want = os.path.join(folder, f"{name}.gpuc{self.filename_ext}")
        if want != self.filepath:
            self.filepath, changed = want, True
        return changed

    def draw(self, context):
        layout = self.layout
        layout.label(text="Game:")
        layout.prop(self, "filename_ext")
        layout.label(text="GPUC Collection:")
        layout.prop_search(self, "target_collection", bpy.data, "collections", icon="COLLECTION_COLOR_06")
        coll = bpy.data.collections.get(self.target_collection)
        if coll is not None and fileio.keeps_structure(coll):
            layout.label(text="Exported with the imported file's structure", icon="INFO")
            if props.header(coll).ree_gpuc_header.game == fileio.re4.EXT:     # RE4 keeps its file's indices
                return
            layout.label(text="Joint Indices:")
            layout.prop(self, "joint_indices", text="")
            if self.joint_indices == "MESH":
                self._draw_mesh(layout)
            return
        head = props.header(coll) if coll is not None else None
        if head is not None and head.ree_gpuc_header.drive_mode == "VERTICES":
            layout.label(text="Drives mesh vertices: read from the exported .mesh", icon="INFO")
        else:
            layout.label(text="Joint Indices: From Mesh (cloth made from bones)")
        self._draw_mesh(layout)

    def _draw_mesh(self, layout):
        # a text field: a file path button would open a second file browser inside this one
        layout.label(text="Mesh File (blank: same name beside):")
        layout.prop(self, "mesh_file", text="")
        layout.prop(self, "force_export")
        layout.label(text="Mesh Collection (blank: the armature's):")
        layout.prop_search(self, "mesh_collection", bpy.data, "collections")

    def execute(self, context):
        self.check(context)
        coll = bpy.data.collections.get(self.target_collection)
        if coll is None or not props.is_gpuc_collection(coll):
            return refused(self, "Choose the GPUC collection to export")
        mesh = bpy.data.collections.get(self.mesh_collection) if self.mesh_collection else None
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        try:
            notes = fileio.export(coll, self.filepath, mesh, self.joint_indices, self.filename_ext, self.mesh_file,
                                  self.force_export)
        except fileio.ExportError as e:
            return refused(self, f"Not exported: {e}")
        for note in notes:
            self.report({"INFO"} if isinstance(note, fileio.Info) else {"WARNING"}, note)
        written = props.header(coll).get(fileio.EXPORTED_KEY, self.filepath)    # renamed after a matching .mesh
        props.header(coll)[EXPORT_KEY] = written
        context.scene[EXPORT_KEY] = written
        return {"FINISHED"}


# --- Object Mode --------------------------------------------------------------------------------------------

def _mesh_name(coll) -> str:
    """Return a RE Mesh Editor collection's name without ``.mesh``, or "" for any other collection."""
    if coll is None or coll.get("~TYPE") != "RE_MESH_COLLECTION" and ".mesh" not in coll.name:
        return ""
    return coll.name.split(".mesh")[0]


def suggest(context) -> tuple[str, str]:
    """Return a default cloth name and armature name.

    The name comes from the armature's mesh collection, else the last imported mesh, else the armature; the
    armature is the active one, else the one in the last imported mesh collection.
    """
    obj = context.active_object
    arm = obj if obj is not None and obj.type == "ARMATURE" else None
    last = bpy.data.collections.get(context.scene.get("REMeshLastImportedCollection", ""))
    if arm is None and last is not None:
        arm = next((o for o in last.all_objects if o.type == "ARMATURE"), None)
    name = next((n for n in map(_mesh_name, arm.users_collection if arm else ()) if n), "")
    name = name or _mesh_name(last) or (arm.name if arm else "") or "newCloth"
    return name, arm.name if arm else ""


class REE_GPUC_OT_create_header(bpy.types.Operator):
    """Create a new cloth: a .gpuc collection with a header on the armature and one Config"""
    bl_idname = "ree_gpuc.create_header"
    bl_label = "Create GPUC Header"
    bl_options = {"REGISTER", "UNDO"}

    name: bpy.props.StringProperty(name="Name", default="newCloth",
                                   description="The .gpuc's name. Use the mesh file's name, e.g. ch03_039_0012 "
                                               "for ch03_039_0012.mesh")
    armature: bpy.props.StringProperty(name="Armature")
    game: bpy.props.EnumProperty(name="Game", items=props.GAMES, description="The game the .gpuc is for")
    drive: bpy.props.EnumProperty(name="Drive", items=props.DRIVE_MODES, default="JOINTS",
                                  description="What the file drives: the mesh's joints, or its vertices directly")

    def invoke(self, context, event):
        self.name, self.armature = suggest(context)
        last = f".{context.scene.get('REEGpucLastImportedVersion', '')}"   # default to the last imported game
        if last in fileio.gp.EXTS:
            self.game = last
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "game")
        if self.game in props.VERTEX_DRIVE_GAMES:
            col.prop(self, "drive")
        col.prop(self, "name")
        col.prop_search(self, "armature", bpy.data, "objects")

    def execute(self, context):
        arm = bpy.data.objects.get(self.armature)
        if arm is None or arm.type != "ARMATURE":
            return refused(self, "Choose the armature the cloth is on")
        coll = generate.new_collection(self.name, arm, self.game)
        if self.game in props.VERTEX_DRIVE_GAMES:
            props.header(coll).ree_gpuc_header.drive_mode = self.drive
        _settings(context).target = coll
        return {"FINISHED"}


class REE_GPUC_OT_locate(bpy.types.Operator):
    """Select this object and make it the active one"""
    bl_idname = "ree_gpuc.locate"
    bl_label = "Locate"
    bl_options = {"REGISTER", "UNDO"}

    name: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        return context.view_layer is not None

    def execute(self, context):
        obj = bpy.data.objects.get(self.name)
        if obj is None or obj.name not in context.view_layer.objects:
            return refused(self, f"{self.name} is not in this view layer")
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        obj.hide_set(False)
        _select_only(context, obj)
        return {"FINISHED"}


class REE_GPUC_OT_new_config(bpy.types.Operator):
    """Add a Config under the active cloth's header and make it current; new parts go under it"""
    bl_idname = "ree_gpuc.new_config"
    bl_label = "Create GPUC Config"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _settings(context).target is not None

    def execute(self, context):
        generate.new_config(_settings(context).target)
        return {"FINISHED"}


def _group_items(self, context):
    from . import reference
    obj = context.object
    coll = reference.cloth_of(obj) if obj is not None else None
    items = [(g.name, g.name, f"Into {g.name}: its part block settings, {len(props.group_parts(g))} Parts in it")
             for g in props.groups(coll)]
    items.append(("NEW", "New Part Group", "Into a new Part Group with the active Part's part block settings"))
    _group_items.keep = items                      # Blender reads the strings after the call
    return items


class REE_GPUC_OT_move_to_group(bpy.types.Operator):
    """Move the selected Parts into a Part Group, where they take its part block settings and are written as one
    part block. An empty Part Group is not written"""
    bl_idname = "ree_gpuc.move_to_group"
    bl_label = "Move to Part Group"
    bl_options = {"REGISTER", "UNDO"}
    bl_property = "group"

    group: bpy.props.EnumProperty(name="Part Group", items=_group_items)

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and props.is_part(context.object)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        from . import reference
        active = context.object
        coll = reference.cloth_of(active)          # the selected Parts of the active Part's cloth
        moving = [o for o in context.selected_objects if props.is_part(o) and reference.cloth_of(o) == coll] or [active]
        if self.group == "NEW":
            group = props.new_group(coll, active.ree_gpuc_part.config, active)
        else:
            group = bpy.data.objects.get(self.group)
            if not props.is_group(group):
                return refused(self, f"No Part Group {self.group}")
        for obj in moving:
            props.put_in_group(obj, group)
        return {"FINISHED"}


class REE_GPUC_OT_new_group(bpy.types.Operator):
    """Add an empty Part Group with the active Part Group's part block settings, under the same Config: move Parts
    into it to try them with these settings"""
    bl_idname = "ree_gpuc.new_group"
    bl_label = "New Part Group"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and props.is_group(context.object)

    def execute(self, context):
        from . import reference
        src = context.object
        name = generate.unique_name("GPUC_GROUP_", "_" + src.ree_gpuc_part.part_name)
        props.new_group(reference.cloth_of(src), src.ree_gpuc_part.config, src, name)
        return {"FINISHED"}


class REE_GPUC_OT_check(bpy.types.Operator):
    """Compare every part of the active cloth with its bones, and with the mesh its particles were anchored to"""
    bl_idname = "ree_gpuc.check"
    bl_label = "Check"

    @classmethod
    def poll(cls, context):
        return bool(props.parts(_settings(context).target))

    def execute(self, context):
        bad = 0
        from . import anchors
        for obj in props.parts(_settings(context).target):
            problems = generate.check(obj) + anchors.problems(obj)
            obj["ree_gpuc_check"] = "; ".join(problems) if problems else "ok"
            bad += bool(problems)
            if problems:
                self.report({"WARNING"}, f"{obj.name}: {'; '.join(problems)}")
        self.report({"WARNING"} if bad else {"INFO"},
                    f"{bad} parts need attention" if bad else "Every part ok")
        return {"FINISHED"}


# --- Pose Mode: parts from bones ----------------------------------------------------------------------------

RING = [("AUTO", "Auto", "Closed if the chains go all the way around"),
        ("CLOSED", "Closed", "Join the last chain to the first, e.g. a skirt"),
        ("OPEN", "Open", "Leave one side open, e.g. a cape or a panel")]


SKIN_STYLES = [("HEADS", "Bone Heads", "A particle on a bone's head is that bone's alone; the ones between two bones "
                                       "share them"),
               ("SEGMENTS", "Bone Segments", "Each bone has the particles halfway down it alone and shares the one "
                                             "on its head with the bone above, as RE9's coats are skinned")]


class _PartOptions:
    closed: bpy.props.EnumProperty(name="Ring", items=RING, default="AUTO")
    truncate: bpy.props.BoolProperty(
        name="Cut to the shortest chain",
        description="Cut every chain to the shortest one's length. Off, the bones line up by height and the faces "
                    "above or below a shorter chain are left out")
    sub_rows: bpy.props.IntProperty(name="Between bones, down", default=0, min=0, max=8,
                                    description="Extra particles between two bones of a chain. 0: one per bone")
    sub_cols: bpy.props.IntProperty(name="Between chains, across", default=0, min=0, max=8,
                                    description="Extra columns of particles between two neighbouring chains")
    anchor_rows: bpy.props.IntProperty(
        name="Anchor Rows", default=0, min=0, max=3,
        description="Pinned rows above the top bones, skinned as the top row, as the game's files hold the cloth "
                    "(RE9: one, 5 to 18 mm above the first bones)")
    anchor_gap: bpy.props.FloatProperty(
        name="Anchor Gap", default=0.01, min=0.001, max=0.2, subtype="DISTANCE", unit="LENGTH",
        description="How far apart the anchor rows are, from the top row up")
    hem_rows: bpy.props.IntProperty(
        name="Hem Rows", default=0, min=0, max=3,
        description="Rows past the chains' ends, as far apart as the last rows and skinned as the bottom row, "
                    "so the cloth reaches a hem below the last bones")
    side_cols: bpy.props.IntProperty(
        name="Side Columns", default=0, min=0, max=3,
        description="Columns beside an open part's first and last chains, as far apart as the edge columns and "
                    "skinned as them, so the cloth reaches past the outer chains")
    skin_style: bpy.props.EnumProperty(name="Skin", items=SKIN_STYLES, default="HEADS",
                                       description="How the particles down a chain are skinned to its bones")
    project: bpy.props.BoolProperty(
        name="Project onto Mesh", default=False,
        description="Move the particles onto the mid-surface of the cloth mesh skinned to these bones, as rest "
                    "offsets: the Part still regenerates, and Reset returns it to the bones. Particles that find no "
                    "such surface nearby take their neighbours' offsets")

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if obj is None or obj.type != "ARMATURE" or obj.mode != "POSE":
            return greyed(cls, "Select the chains' bones on the armature in Pose Mode")
        if props.re4_without_bones(_settings(context).target):
            return greyed(cls, "The cloth was imported without its mesh collection: import it again with the mesh "
                               "collection to add Parts")
        return True

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        col = self.layout.column()
        col.use_property_split = True
        for name in ("closed", "truncate", "sub_rows", "sub_cols", "anchor_rows", "anchor_gap", "hem_rows",
                     "side_cols", "skin_style", "project"):
            col.prop(self, name)

    def execute(self, context):
        s = _settings(context)
        arm = context.active_object
        try:
            lay = generate.layout(arm, self.chains(arm), self.closed, self.truncate, self.sub_rows, self.sub_cols,
                                  self.anchor_rows, self.anchor_gap, self.hem_rows, self.side_cols,
                                  self.skin_style)
        except (generate.GenerateError, ValueError) as e:
            return refused(self, str(e))
        if s.target is None:
            s.target = generate.new_collection(arm.name, arm)
        obj = generate.new_part(s.target, arm, lay, s.config)
        if self.project:
            _project(self, obj)
        return {"FINISHED"}


def _project(op, obj) -> str:
    """Project a Part onto its mesh (``project.project_part``), its notice; the reason it could not, reported."""
    from . import project
    try:
        text = project.project_part(obj)
    except ValueError as e:
        text = f"not projected: {e}"
        op.report({"WARNING"}, f"{obj.name} {text}")
    obj["ree_gpuc_notice"] = text
    return text


class REE_GPUC_OT_part_from_parents(_PartOptions, bpy.types.Operator):
    """Create a part from the selected first bone of each chain; each chain runs down to its last bone and must
    not branch"""
    bl_idname = "ree_gpuc.part_from_parents"
    bl_label = "Proxy from Parent Bones"
    bl_options = {"REGISTER", "UNDO"}

    @staticmethod
    def chains(arm):
        return generate.chains_from_parents(arm)


class REE_GPUC_OT_part_from_selected(_PartOptions, bpy.types.Operator):
    """Create a part from the selected bones: each chain becomes a column, with a particle on every bone"""
    bl_idname = "ree_gpuc.part_from_selected"
    bl_label = "Proxy from Selected Bones"
    bl_options = {"REGISTER", "UNDO"}

    @staticmethod
    def chains(arm):
        return generate.chains_from_selected(arm)


_PART_ITEMS: list = []                 # Blender keeps no reference to a dynamic enum's strings


def _part_items(self, context):
    s = _settings(context)
    _PART_ITEMS[:] = [(o.name, o.name, "") for o in props.parts(s.target) if canon.has(o)] or [("", "No part", "")]
    return _PART_ITEMS


def _default_part(context):
    s = _settings(context)
    obj = context.active_object
    if props.is_part(obj):
        return obj.name
    under = [c for c in (s.config.children if s.config else ()) if props.is_part(c)]
    return (under or props.parts(s.target) or [None])[0]


class REE_GPUC_OT_regenerate_part(bpy.types.Operator):
    """Lay out the part's particles again from its bones, optionally with a new density or ring. Values are kept
    and carried over when the grid size changes"""
    bl_idname = "ree_gpuc.regenerate_part"
    bl_label = "Regenerate Particles From Part"
    bl_options = {"REGISTER", "UNDO"}

    closed: bpy.props.EnumProperty(name="Ring", items=RING[1:])
    sub_rows: bpy.props.IntProperty(name="Between bones, down", min=0, max=8)
    sub_cols: bpy.props.IntProperty(name="Between chains, across", min=0, max=8)
    anchor_rows: bpy.props.IntProperty(
        name="Anchor Rows", default=0, min=0, max=3,
        description="Pinned rows above the top bones, skinned as the top row, as the game's files hold the cloth "
                    "(RE9: one, 5 to 18 mm above the first bones)")
    anchor_gap: bpy.props.FloatProperty(
        name="Anchor Gap", default=0.01, min=0.001, max=0.2, subtype="DISTANCE", unit="LENGTH",
        description="How far apart the anchor rows are, from the top row up")
    hem_rows: bpy.props.IntProperty(
        name="Hem Rows", default=0, min=0, max=3,
        description="Rows past the chains' ends, as far apart as the last rows and skinned as the bottom row, "
                    "so the cloth reaches a hem below the last bones")
    side_cols: bpy.props.IntProperty(
        name="Side Columns", default=0, min=0, max=3,
        description="Columns beside an open part's first and last chains, as far apart as the edge columns and "
                    "skinned as them, so the cloth reaches past the outer chains")
    skin_style: bpy.props.EnumProperty(name="Skin", items=SKIN_STYLES, default="HEADS",
                                       description="How the particles down a chain are skinned to its bones")
    project: bpy.props.BoolProperty(
        name="Project onto Mesh", default=False, options={"SKIP_SAVE"},
        description="Move the particles onto the mid-surface of the cloth mesh skinned to these bones, as rest "
                    "offsets: the Part still regenerates, and Reset returns it to the bones. Particles that find no "
                    "such surface nearby take their neighbours' offsets")

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not (props.is_part(obj) and obj.select_get() and canon.attached(obj)):
            return greyed(cls, "Select a Part that follows its bones")
        return context.mode == "OBJECT" or greyed(cls, "Leave Edit Mode first")

    def invoke(self, context, event):
        self._fill(context.active_object)
        return context.window_manager.invoke_props_dialog(self)

    def _fill(self, obj):
        if props.is_part(obj):
            p = obj.ree_gpuc_part
            self.closed = "CLOSED" if p.closed else "OPEN"
            self.sub_rows, self.sub_cols = p.sub_rows, p.sub_cols
            if canon.attached(obj):
                d = canon.recipe(obj)
                self.anchor_rows, self.anchor_gap, self.hem_rows = d["anchor_rows"], d["anchor_gap"], d["hem_rows"]
                self.side_cols = max(d["side_cols"])
                self.skin_style = d["skin_style"]

    def draw(self, context):
        col = self.layout.column()
        col.use_property_split = True
        for name in ("closed", "sub_rows", "sub_cols", "anchor_rows", "anchor_gap", "hem_rows", "side_cols",
                     "skin_style", "project"):
            col.prop(self, name)

    def execute(self, context):
        obj = context.active_object
        try:
            side = canon.recipe(obj)["side_cols"] if canon.attached(obj) else [0, 0]
            generate.regenerate(obj, self.closed == "CLOSED", self.sub_rows, self.sub_cols, self.anchor_rows,
                                self.anchor_gap, self.hem_rows,
                                side_cols=None if self.side_cols == max(side) else self.side_cols,
                                skin_style=self.skin_style)
        except (generate.GenerateError, ValueError) as e:
            return refused(self, str(e))
        obj["ree_gpuc_check"] = "ok"
        if self.project:
            _project(self, obj)
        return {"FINISHED"}


class REE_GPUC_OT_select_part_bones(bpy.types.Operator):
    """Select the bones a Part follows: the ones it was made from, or an imported Part's skin bones (Pose Mode on
    its armature)"""
    bl_idname = "ree_gpuc.select_part_bones"
    bl_label = "Select Part Bones"
    bl_options = {"REGISTER", "UNDO"}

    part: bpy.props.EnumProperty(name="Part", items=_part_items)

    @classmethod
    def poll(cls, context):
        return bool(props.parts(_settings(context).target))

    def invoke(self, context, event):
        default = _default_part(context)
        name = default if isinstance(default, str) else default.name if default else ""
        if name in {key for key, _, _ in _part_items(self, context)}:
            self.part = name
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        obj = bpy.data.objects.get(self.part)
        if not props.is_part(obj) or obj.ree_gpuc_part.armature is None:
            return {"CANCELLED"}
        arm = obj.ree_gpuc_part.armature
        nodes = set(canon.load(obj)["nodes"])
        if context.mode != "OBJECT" and context.active_object != arm:
            bpy.ops.object.mode_set(mode="OBJECT")
        if context.mode != "POSE":
            _select_only(context, arm)
            bpy.ops.object.mode_set(mode="POSE")
        for pb in arm.pose.bones:
            on = pb.name in nodes
            if hasattr(pb, "select"):
                pb.select = on
            else:
                pb.bone.select = on
        first = canon.load(obj)["nodes"][0]
        if first in arm.data.bones:
            arm.data.bones.active = arm.data.bones[first]
        return {"FINISHED"}


# --- collision: test colliders and .gpuc collision ----------------------------------------------------------

def new_collider(context, kind: str, label: str = "") -> bpy.types.Object:
    obj = bpy.data.objects.new(generate.unique_name("COL_", f"_{kind.title()}{' ' + label if label else ''}"), None)
    obj["TYPE"] = props.COLLIDER_TYPE
    obj.hide_render = True
    coll = _settings(context).target
    (collision.sim_collection(coll) if coll is not None else context.scene.collection).objects.link(obj)
    obj.ree_gpuc_collider.kind = kind
    props._collider(obj.ree_gpuc_collider, context)      # sets the empty's display for the kind
    return obj


class REE_GPUC_OT_add_collider(bpy.types.Operator):
    """Add a test collider at the 3D cursor. It affects only the preview simulation and is not exported"""
    bl_idname = "ree_gpuc.add_collider"
    bl_label = "Add Collider"
    bl_options = {"REGISTER", "UNDO"}

    kind: bpy.props.EnumProperty(items=props.TEST_KINDS)

    def execute(self, context):
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        obj = new_collider(context, self.kind)
        obj.location = context.scene.cursor.location
        _select_only(context, obj)
        return {"FINISHED"}


class REE_GPUC_OT_remove_collider(bpy.types.Operator):
    """Delete the test collider picked in the list (the active object)"""
    bl_idname = "ree_gpuc.remove_collider"
    bl_label = "Remove Collider"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return props.is_collider(context.active_object)

    def execute(self, context):
        bpy.data.objects.remove(context.active_object)
        return {"FINISHED"}


def _selected_bones(arm) -> list:
    return [pb for pb in arm.pose.bones if getattr(pb, "select", False) or getattr(pb.bone, "select", False)]


class REE_GPUC_OT_collider_from_bones(bpy.types.Operator):
    """Add .gpuc collision on the selected bones: a sphere on each bone's head, a capsule between the heads of
    two bones, or a plane through each bone's head facing its +Y"""
    bl_idname = "ree_gpuc.collider_from_bones"
    bl_label = "Collision From Bones"
    bl_options = {"REGISTER", "UNDO"}

    radius: bpy.props.FloatProperty(name="Radius", default=0.05, min=0.001, precision=3, subtype="DISTANCE")

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if obj is None or obj.type != "ARMATURE" or obj.mode != "POSE":
            return greyed(cls, "Select the bones on the armature in Pose Mode")
        n = len(_selected_bones(obj))
        if not n:
            return greyed(cls, "Select the bones to add collision on")
        if _settings(context).collider_kind == "CAPSULE" and n > 2:
            return greyed(cls, "Select one or two bones for a capsule")
        return True

    def execute(self, context):
        from . import collision
        s = _settings(context)
        arm = context.active_object
        sel = _selected_bones(arm)
        if s.target is None:
            s.target = generate.new_collection(arm.name, arm)
        if s.collider_kind == "PLANE":
            for pb in sel:
                collision.new_plane(s.target, arm, pb.name)
            return {"FINISHED"}
        zero, r = (0.0, 0.0, 0.0), self.radius
        if s.collider_kind == "SPHERE":
            made = [(pb.name, zero, pb.name, zero) for pb in sel]
        elif len(sel) == 1:
            made = [(sel[0].name, zero, sel[0].name, zero)]
        else:
            made = [(sel[0].name, zero, sel[1].name, zero)]
        for bone_a, off_a, bone_b, off_b in made:
            collision.new_capsule(s.target, arm, bone_a, off_a, r, bone_b, off_b, r, shape=s.collider_kind)
        return {"FINISHED"}


# --- clipboard ----------------------------------------------------------------------------------------------

# The property group Copy reads per object type; CLIP_SKIP keeps names, links and a Part's grid out of the clipboard.
CLIP_GROUPS = {props.HEADER_TYPE: "ree_gpuc_header", props.CONFIG_TYPE: "ree_gpuc_config",
               props.PART_TYPE: "ree_gpuc_part"}
CLIP_SKIP = {"rna_type", "name", "config", "armature", "rows", "cols", "sub_rows", "sub_cols", "closed", "uv_tile",
             "part_name", "root_joint", "use_root_joint"}


def _to_dict(pg) -> dict:
    out = {}
    for prop in pg.bl_rna.properties:
        key = prop.identifier
        if key in CLIP_SKIP or prop.is_readonly and prop.type not in {"POINTER", "COLLECTION"}:
            continue
        if prop.type == "POINTER":
            if isinstance(getattr(pg, key), bpy.types.PropertyGroup):
                out[key] = _to_dict(getattr(pg, key))
            continue
        if prop.type == "COLLECTION":
            out[key] = [_to_dict(item) for item in getattr(pg, key)]
            continue
        value = getattr(pg, key)
        out[key] = list(value) if prop.type in {"FLOAT", "INT", "BOOLEAN"} and getattr(prop, "array_length", 0) else value
    return out


def _from_dict(pg, values: dict) -> None:
    later = []
    for key, value in values.items():
        if key == "link_preset":
            later.append((key, value))              # after the tails: editing a tail sets the preset to Custom
        elif isinstance(value, dict):
            _from_dict(getattr(pg, key), value)
        elif isinstance(value, list) and isinstance(getattr(pg, key), bpy.types.bpy_prop_collection):
            items = getattr(pg, key)
            items.clear()
            for item in value:
                _from_dict(items.add(), item)
        else:
            setattr(pg, key, value)
    for key, value in later:
        setattr(pg, key, value)


class REE_GPUC_OT_copy(bpy.types.Operator):
    """Copy the values of the active header, Config or Part"""
    bl_idname = "ree_gpuc.copy"
    bl_label = "Copy"

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.get("TYPE") in CLIP_GROUPS

    def execute(self, context):
        obj = context.active_object
        context.scene["ree_gpuc_clipboard"] = {"type": obj["TYPE"], "source": obj.name,
                                               "values": _to_dict(getattr(obj, CLIP_GROUPS[obj["TYPE"]]))}
        return {"FINISHED"}


class REE_GPUC_OT_paste(bpy.types.Operator):
    """Paste the copied values onto every selected object of the same kind"""
    bl_idname = "ree_gpuc.paste"
    bl_label = "Paste"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        clip = context.scene.get("ree_gpuc_clipboard")
        return clip is not None and any(o.get("TYPE") == clip["type"] for o in context.selected_objects)

    def execute(self, context):
        clip = context.scene["ree_gpuc_clipboard"]
        values = clip["values"].to_dict()
        for obj in context.selected_objects:
            if obj.get("TYPE") == clip["type"]:
                _from_dict(getattr(obj, CLIP_GROUPS[clip["type"]]), values)
        return {"FINISHED"}


# --- bit flags ----------------------------------------------------------------------------------------------

# Bit names of the full-body CLSP made by the RE Chain Editor's Create Full Body CLSP (its FULL_BODY_CLSP_NAMES).
FULL_BODY_CLSP = {0: "Hip_HJ_00", 1: "Spine_0", 2: "Spine_1", 3: "Spine_2", 4: "Neck_0 > L_UpperArm",
                  5: "Neck_0 > R_UpperArm", 6: "L_UpperArm > L_Forearm", 7: "R_UpperArm > R_Forearm",
                  8: "L_Forearm > L_Hand", 9: "R_Forearm > R_Hand", 10: "L_Hand > L_MiddleF1", 11: "R_Hand > R_MiddleF1",
                  12: "Neck_0 > Head", 13: "Head", 14: "L_Thigh > L_Knee", 15: "R_Thigh > R_Knee",
                  16: "L_Shin > L_Foot", 17: "R_Shin > R_Foot", 18: "L_Foot > L_Toe", 19: "R_Foot > R_Toe",
                  23: "Hip_HJ_00 (second shape)"}
KERNEL_FLAGS = {1: "Joint Deform Info (uncertain)", 2: "Mesh Multi Joint Deform", 3: "Solve Constraint Legacy",
                4: "Tangent Passes"}


def _bit_names(context, target) -> dict:
    """Return {bit: name} for the known bits of a flag field; other bits are listed by number.

    CLSP flags are named by the Reference CLSP shapes that set them; sphere and capsule bits follow the shape order
    (the cloth's own capsules, then the Reference CLSP's).
    """
    from . import collision
    clsp = collision.clsp_shapes(collision.reference_clsp(context.scene))
    if target in ("ree_gpuc_part.clsp_flags_a", "ree_gpuc_part.clsp_flags_b") and clsp:
        k = 6 if target.endswith("_a") else 7
        names = {}
        for shape in clsp:
            for i in range(32):
                if (shape[k] & 0xFFFFFFFF) >> i & 1:
                    names.setdefault(i, []).append(_short(shape[0]))
        return {i: ", ".join(n) for i, n in names.items()}
    if target == "ree_gpuc_part.clsp_flags_a":
        return FULL_BODY_CLSP
    coll = _settings(context).target
    if target == "ree_gpuc_part.plane_bits" and coll is not None:
        own = sorted(o.name for o in collision.planes(context.scene) if o.name in coll.all_objects)
        return {i: name for i, name in enumerate(own) if i < 32}
    if target == "ree_gpuc_part.sphere_bits":
        own = sorted(o.name for o in collision.roots(context.scene) if coll and o.name in coll.all_objects
                     and collision.is_sphere(o.ree_gpuc_capsule))
        names = own + [_short(s[0]) + " (CLSP)" for s in clsp if s[1] == "SPHERE"]
        return {i: name for i, name in enumerate(names) if i < 32}
    if target == "ree_gpuc_header.kernel_flags":
        return KERNEL_FLAGS
    if target == "ree_gpuc_config.info_state":
        return props.STATE_BITS
    if target.endswith("_curve.clamp_flags"):
        return {0: "Clamp"}
    if target == "ree_gpuc_part.capsule_bits":
        own = sorted((o.name for o in collision.roots(context.scene) if coll and o.name in coll.all_objects
                      and not collision.is_sphere(o.ree_gpuc_capsule)))
        names = own + [_short(s[0]) + " (CLSP)" for s in clsp if s[1] == "CAPSULE"]
        return {i: name for i, name in enumerate(names) if i < 32}
    return {}


def _short(name: str) -> str:
    """Return the joint part of a RE Chain Editor collision name, without its ``COL_NN_`` prefix."""
    return name.split(" - ", 1)[1] if " - " in name else name.split(" ", 1)[-1]


BIT_FIELDS = ("ree_gpuc_part.clsp_flags_a", "ree_gpuc_part.clsp_flags_b", "ree_gpuc_part.plane_bits",
              "ree_gpuc_part.sphere_bits", "ree_gpuc_part.capsule_bits", "ree_gpuc_part.obb_bits",
              "ree_gpuc_header.kernel_flags", "ree_gpuc_config.info_state",
              "ree_gpuc_config.translation_curve.clamp_flags", "ree_gpuc_config.rotation_curve.clamp_flags")


class REE_GPUC_OT_set_bits(bpy.types.Operator):
    """Set the individual bits of this flag field"""
    bl_idname = "ree_gpuc.set_bits"
    bl_label = "Set Flags"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}
    __annotations__ = {"target": bpy.props.StringProperty(options={"HIDDEN"}),
                       **{f"bit{i}": bpy.props.BoolProperty(name=f"Bit {i}") for i in range(32)}}

    def _data(self, context):
        *path, prop = self.target.split(".")
        data = context.active_object
        for name in path:
            data = getattr(data, name)
        return data, prop

    def invoke(self, context, event):
        if self.target not in BIT_FIELDS or context.active_object is None:
            return {"CANCELLED"}
        data, prop = self._data(context)
        value = getattr(data, prop) & 0xFFFFFFFF
        for i in range(32):
            setattr(self, f"bit{i}", bool(value >> i & 1))
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        names = _bit_names(context, self.target)
        listed = max(names) + 1 if names else 0          # a list up to the last named bit, then a grid
        col = self.layout.column()
        for i in range(listed):
            col.prop(self, f"bit{i}", text=names.get(i, f"bit{i}"))
        flow = self.layout.grid_flow(row_major=True, columns=4, even_columns=True)
        for i in range(listed, 32):
            flow.prop(self, f"bit{i}", text=f"bit{i}")

    def execute(self, context):
        data, prop = self._data(context)
        value = sum(1 << i for i in range(32) if getattr(self, f"bit{i}"))
        setattr(data, prop, value - (1 << 32) if value >= 1 << 31 else value)       # a signed 32-bit integer
        return {"FINISHED"}


# --- config curves ------------------------------------------------------------------------------------------

_CURVE = {"curve": bpy.props.EnumProperty(items=[(name, label, "") for name, label, _, _ in props.CURVES],
                                          options={"HIDDEN"})}


def _curve(context, name):
    obj = context.active_object
    return getattr(obj.ree_gpuc_config, name) if props.is_config(obj) else None


class REE_GPUC_OT_curve_key_add(bpy.types.Operator):
    """Add a key halfway between the active key and the next"""
    bl_idname = "ree_gpuc.curve_key_add"
    bl_label = "Add Key"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}
    __annotations__ = _CURVE

    def execute(self, context):
        curve = _curve(context, self.curve)
        if curve is None:
            return {"CANCELLED"}
        keys, i = curve.keys, curve.active_key
        if len(keys) and i < len(keys):
            a = keys[i]
            b = keys[i + 1] if i + 1 < len(keys) else None
            time, value, kind = ((a.time + b.time) / 2, (a.value + b.value) / 2, a.type) if b else (1.0, a.value, a.type)
        else:
            i, time, value, kind = len(keys) - 1, 0.0, 0.0, "LINEAR"
        k = keys.add()
        k.time, k.value, k.type = time, value, kind
        keys.move(len(keys) - 1, i + 1)
        curve.active_key = i + 1
        return {"FINISHED"}


class REE_GPUC_OT_curve_key_remove(bpy.types.Operator):
    """Remove the active key"""
    bl_idname = "ree_gpuc.curve_key_remove"
    bl_label = "Remove Key"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}
    __annotations__ = _CURVE

    def execute(self, context):
        curve = _curve(context, self.curve)
        if curve is None or not len(curve.keys):
            return {"CANCELLED"}
        curve.keys.remove(min(curve.active_key, len(curve.keys) - 1))
        curve.active_key = max(0, min(curve.active_key, len(curve.keys) - 1))
        return {"FINISHED"}


class REE_GPUC_OT_curve_sort(bpy.types.Operator):
    """Put the keys in time order"""
    bl_idname = "ree_gpuc.curve_sort"
    bl_label = "Sort Keys"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}
    __annotations__ = _CURVE

    def execute(self, context):
        curve = _curve(context, self.curve)
        if curve is None:
            return {"CANCELLED"}
        keys = sorted(((k.time, k.value, k.type, k.in_tangent, k.in_weight, k.out_tangent, k.out_weight)
                       for k in curve.keys), key=lambda k: k[0])
        curve.set_keys(keys)
        return {"FINISHED"}


class REE_GPUC_OT_curve_reset(bpy.types.Operator):
    """Reset the curve's keys to the default"""
    bl_idname = "ree_gpuc.curve_reset"
    bl_label = "Reset Curve"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}
    __annotations__ = _CURVE

    def execute(self, context):
        curve = _curve(context, self.curve)
        if curve is None:
            return {"CANCELLED"}
        curve.set_keys(props.CURVE_DEFAULTS[self.curve])
        return {"FINISHED"}


# --- particles ----------------------------------------------------------------------------------------------

class REE_GPUC_OT_edit_particles(bpy.types.Operator):
    """Enter Edit Mode on the cloth's visible parts to select particles in the 3D view or the UV Editor"""
    bl_idname = "ree_gpuc.edit_particles"
    bl_label = "Select Particles"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        parts = props.parts(_settings(context).target)
        if not parts:
            return False
        if not any(o.visible_get() for o in parts):
            return greyed(cls, "Every Part of the cloth is hidden: show the Parts to select particles on")
        return True

    def execute(self, context):
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        objs = [o for o in props.parts(_settings(context).target) if o.visible_get()]
        for o in context.view_layer.objects.selected:
            o.select_set(False)
        for o in objs:
            o.select_set(True)
        context.view_layer.objects.active = objs[0]
        bpy.ops.object.mode_set(mode="EDIT")
        bpy.ops.mesh.select_mode(type="VERT")
        context.scene.tool_settings.use_uv_select_sync = True
        return {"FINISHED"}


class REE_GPUC_OT_reset_rest_offsets(bpy.types.Operator):
    """Move particles back to the positions generated from the current rest bones"""
    bl_idname = "ree_gpuc.reset_rest_offsets"
    bl_label = "Reset Rest Offsets"
    bl_options = {"REGISTER", "UNDO"}
    selected_only: bpy.props.BoolProperty(default=True)

    @classmethod
    def poll(cls, context):
        objs = context.objects_in_mode if context.mode == "EDIT_MESH" else [context.object]
        return (any(props.is_part(o) and canon.attached(o) for o in objs if o)
                or greyed(cls, "Select a Part that follows its bones"))

    def execute(self, context):
        objs = list(context.objects_in_mode) if context.mode == "EDIT_MESH" else [context.object]
        for obj in objs:
            if not props.is_part(obj) or not canon.attached(obj):
                continue
            d = canon.recipe(obj)
            if obj.mode == "EDIT":
                bm = bmesh.from_edit_mesh(obj.data)
                layer = bm.verts.layers.int.get(canon.PARTICLE_ID)
                if layer is None or len(bm.verts) != canon.count(d):
                    return refused(self, MESH_CHANGED)
                for v in bm.verts:
                    if self.selected_only and not v.select:
                        continue
                    k = v[layer]
                    if k < 0 or k >= len(d["base_co"]):
                        return refused(self, "A particle has an invalid ID. Leave Edit Mode to restore the mesh")
                    v.co = d["base_co"][k]
                bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
            else:
                canon.restore(obj)
                d = canon.recipe(obj)
                co = d["co"].copy()
                indices = [v.index for v in obj.data.vertices if v.select or not self.selected_only]
                co[indices] = d["base_co"][indices]
                try:
                    canon.set_positions(obj, co)
                except ValueError as e:
                    return refused(self, str(e))
                obj.data.vertices.foreach_set("co", co.ravel())
                obj.data.update()
        return {"FINISHED"}


SHAPE_EDITS = [("SLIT", "Cut Slit", "Cut the grid down the selected particles' column, from below the top one "
                                     "selected to the bottom: the particles there are doubled, one for each side"),
               ("REMOVE", "Remove Faces", "Leave the selected faces out of the grid; particles no face uses go"),
               ("RESTORE", "Restore Shape", "Close every slit and bring back every face left out")]


class REE_GPUC_OT_part_shape(bpy.types.Operator):
    """Change the shape of a Part that follows its bones: cut a slit, leave faces out, or restore it. It keeps
    following its bones, and the shape carries over a change of density"""
    bl_idname = "ree_gpuc.part_shape"
    bl_label = "Part Shape"
    bl_options = {"REGISTER", "UNDO"}

    action: bpy.props.EnumProperty(items=SHAPE_EDITS, options={"SKIP_SAVE"})

    @classmethod
    def description(cls, context, properties):
        return next(d for k, _, d in SHAPE_EDITS if k == properties.action)

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if context.mode == "EDIT_MESH" and props.is_part(obj) and canon.attached(obj):
            return True
        return greyed(cls, "In Edit Mode, select particles or faces of a Part that follows its bones")

    def execute(self, context):
        obj = context.active_object
        d = canon.recipe(obj)
        sh = canon.shape(d)
        mask, slits = list(sh.mask), list(sh.slits)
        if self.action == "RESTORE":
            mask, slits = [], []
        else:
            bm = bmesh.from_edit_mesh(obj.data)
            layer = bm.verts.layers.int.get(canon.PARTICLE_ID)
            if layer is None or len(bm.verts) != len(sh) or len(bm.faces) != len(sh.faces):
                return refused(self, MESH_CHANGED)
            if self.action == "SLIT":
                picked = {divmod(int(sh.point[v[layer]]), d["cols"]) for v in bm.verts if v.select}
                cols = {c for _, c in picked}
                if len(cols) != 1:
                    return refused(self, "Select particles down one column: the slit runs below the top one")
                col, top = cols.pop(), min(r for r, _ in picked)
                slits = [x for x in slits if x[0] != col] + [(col, top)]
            else:
                gone = {sh.cells[f.index] for f in bm.faces if f.select}
                if not gone:
                    return refused(self, "Select the faces to leave out")
                mask = sorted(set(mask) | gone)
        bpy.ops.object.mode_set(mode="OBJECT")
        try:
            generate.regenerate(obj, mask=mask, slits=slits)
        except (generate.GenerateError, ValueError) as e:
            bpy.ops.object.mode_set(mode="EDIT")
            return refused(self, str(e))
        bpy.ops.object.mode_set(mode="EDIT")
        return {"FINISHED"}


def _field_in_game(cls, context, objs) -> bool:
    """``poll``: whether the chosen particle value is one the game of each Part in ``objs`` has."""
    field = _settings(context).field
    if field not in fileio.re4.PARTICLE_VALUES and any(props.is_re4_object(o) for o in objs):
        return greyed(cls, "RE4 Parts have no such particle value: choose another")
    return True


def _paint_target(context):
    """The Part Paint acts on: the active one, else the cloth's first."""
    if props.is_part(context.active_object):
        return context.active_object
    parts = props.parts(_settings(context).target)
    return parts[0] if parts else None


class REE_GPUC_OT_set_value(bpy.types.Operator):
    """Set the chosen particle value on the selected particles"""
    bl_idname = "ree_gpuc.set_value"
    bl_label = "Set on Selected"
    bl_options = {"REGISTER", "UNDO"}

    field: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        if context.mode != "EDIT_MESH" or not any(props.is_part(o) for o in context.objects_in_mode):
            return greyed(cls, "Select particles of a Part in Edit Mode")
        return _field_in_game(cls, context, context.objects_in_mode)

    def execute(self, context):
        s = _settings(context)
        if self.field:
            s.field = self.field
        value = float(np.float32(s.value))
        s.colour_by = s.field
        if s.field == "sim_weight":
            value = min(max(value, 0.0), 1.0)
        clipped = []
        for obj in context.objects_in_mode:
            g = obj.vertex_groups.get(canon.group_name(s.field)) if props.is_part(obj) else None
            if g is None or not canon.has(obj):
                continue
            lo, hi = canon.field_range(obj, s.field)
            if not lo <= value <= hi:
                clipped.append(obj.name)
            weight = float(canon.to_weight(obj, s.field, [value])[0])
            bm = bmesh.from_edit_mesh(obj.data)
            layer = bm.verts.layers.deform.verify()
            index = [v.index for v in bm.verts if v.select]
            for v in bm.verts:
                if v.select:
                    v[layer][g.index] = weight
            bmesh.update_edit_mesh(obj.data, loop_triangles=False, destructive=False)
            canon.set_values(obj, s.field, index, float(canon.to_value(obj, s.field, [weight])[0]))
        if clipped:
            self.report({"WARNING"}, f"Clipped to the mapping range of {', '.join(clipped)}: widen the Part's range "
                                     "to allow this value")
        return {"FINISHED"}


class REE_GPUC_OT_paint(bpy.types.Operator):
    """Weight Paint the chosen value on the active part, or on the cloth's first part"""
    bl_idname = "ree_gpuc.paint"
    bl_label = "Paint"
    bl_options = {"REGISTER", "UNDO"}

    field: bpy.props.StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        obj = _paint_target(context)
        return obj is not None and _field_in_game(cls, context, [obj])

    def execute(self, context):
        s = _settings(context)
        if self.field:
            s.field = self.field
        obj = _paint_target(context)
        s.colour_by = s.field
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        _select_only(context, obj)
        g = obj.vertex_groups.get(canon.group_name(s.field))
        if g is not None:
            obj.vertex_groups.active_index = g.index
        bpy.ops.object.mode_set(mode="WEIGHT_PAINT")
        return {"FINISHED"}


class REE_GPUC_OT_edit_as_mesh(bpy.types.Operator):
    """Make the Part an editable mesh: add, remove and reconnect particles in Edit Mode and paint its skin in one
    group per bone. It no longer follows its bones; Regenerate from Bones goes back, losing the edits"""
    bl_idname = "ree_gpuc.edit_as_mesh"
    bl_label = "Edit as Mesh"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not (props.is_part(obj) and canon.attached(obj) and canon.skin_armature(obj) is not None):
            return greyed(cls, "Select a Part that follows its bones")
        return context.mode == "OBJECT" or greyed(cls, "Leave Edit Mode first")

    def execute(self, context):
        from . import structure
        obj = context.active_object
        problems = generate.check(obj)
        if problems:
            return refused(self, f"{obj.name}: {problems[0]} (regenerate it first)")
        try:
            structure.edit_as_mesh(obj)
        except ValueError as e:
            return refused(self, str(e))
        obj["ree_gpuc_notice"] = "Edited as a mesh: Regenerate from Bones goes back to the bone grid"
        return {"FINISHED"}


class REE_GPUC_OT_part_from_mesh(bpy.types.Operator):
    """Make a Part of the active cloth from the active mesh: its vertices become the particles, its faces give the
    links, its weights to the armature's bones the skin. The mesh must have a UV map and every vertex a bone
    weight; it is left as it is"""
    bl_idname = "ree_gpuc.part_from_mesh"
    bl_label = "Use Mesh as Proxy"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        coll = _settings(context).target
        if coll is None or props.re4_without_bones(coll):
            return greyed(cls, "Choose the cloth to add the Part to")
        if obj is None or obj.type != "MESH" or props.is_part(obj):
            return greyed(cls, "Select the mesh to make the Part from")
        return context.mode == "OBJECT" or greyed(cls, "Leave Edit Mode first")

    def execute(self, context):
        from . import structure
        src = context.active_object
        s = _settings(context)
        try:
            obj, text = structure.from_mesh(src, s.target, s.config)
        except ValueError as e:
            return refused(self, f"{src.name}: {e}")
        obj["ree_gpuc_notice"] = text
        _select_only(context, obj)
        return {"FINISHED"}


class REE_GPUC_OT_part_from_render_mesh(bpy.types.Operator):
    """Make one Part over the selected meshes. In Edit Mode, use the selected faces across all meshes, or all
    faces if none are selected. The source meshes keep their geometry and weights"""
    bl_idname = "ree_gpuc.part_from_render_mesh"
    bl_label = "Generate Proxy over Mesh"
    bl_options = {"REGISTER", "UNDO"}

    separate: bpy.props.BoolProperty(
        name="Fit Each Island", default=False, options={"SKIP_SAVE"},
        description="Fit a grid to each connected set of faces and keep all grids in one Part. "
                    "Faces sharing a vertex stay together. Auto chooses the shape for each grid")
    edge: bpy.props.FloatProperty(name="Edge", default=0.05, min=0.01, max=0.5, subtype="DISTANCE", unit="LENGTH",
                                  description="How far apart the particles are")
    shape: bpy.props.EnumProperty(
        name="Shape", default="AUTO",
        items=[("AUTO", "Auto", "A plane when the faces are flat, else a cylinder"),
               ("CYLINDER", "Cylinder", "Rows down the cloth and columns round it: skirts, coats, sleeves"),
               ("PLANE", "Plane", "Rows and columns across the faces' flattest direction: capes, panels")])
    axis: bpy.props.EnumProperty(
        name="Axis", default="AUTO", options={"SKIP_SAVE"},
        description="What a cylinder's columns go round, in world space",
        items=[("AUTO", "Auto", "Vertical, or along a sleeve that is held out level"),
               ("ALONG", "Along Cloth", "Along the faces' own direction at any tilt: sleeves in an A pose"),
               ("X", "X", "Left to right"),
               ("Y", "Y", "Front to back"),
               ("Z", "Z", "Vertical")])
    surface: bpy.props.EnumProperty(
        name="Surface", default="MIDDLE",
        items=[("OUTSIDE", "Outside", "On the outermost layer: for a smooth outside over an uneven inside"),
               ("MIDDLE", "Middle", "Between the outermost layer and a lining within 3 cm of it, else on the outside"),
               ("INSIDE", "Inside", "On the innermost layer: for a smooth inside under an uneven outside")])

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        coll = _settings(context).target
        if coll is None or props.re4_without_bones(coll):
            return greyed(cls, "Choose the cloth to add the Part to")
        if obj is None or obj.type != "MESH" or props.is_part(obj) or not obj.select_get():
            return greyed(cls, "Select the game mesh, and in Edit Mode its cloth's faces")
        return context.mode in {"OBJECT", "EDIT_MESH"}

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        col = self.layout.column()
        col.use_property_split = True
        for name in ("shape", "axis", "surface", "edge", "separate"):
            if name != "axis" or self.shape != "PLANE":
                col.prop(self, name)

    def execute(self, context):
        from . import proxy
        src = context.active_object
        s = _settings(context)
        editing = context.mode == "EDIT_MESH"
        objects = context.objects_in_mode if editing else context.selected_objects
        others = [o for o in objects if o != src and o.type == "MESH" and not props.is_part(o)]
        if editing:
            bpy.ops.object.mode_set(mode="OBJECT")
        try:
            obj, text = proxy.part_from_render_mesh(src, s.target, s.config, self.edge, self.shape,
                                                    self.surface, others=others, use_selection=editing or not others,
                                                    separate=self.separate, axis=self.axis)
        except ValueError as e:
            if editing:
                bpy.ops.object.mode_set(mode="EDIT")
            return refused(self, f"{src.name}: {e}")
        obj["ree_gpuc_notice"] = text
        _select_only(context, obj)
        return {"FINISHED"}


class REE_GPUC_OT_fit_to_mesh(bpy.types.Operator):
    """Move the active cloth's particles from the mesh they sit on to another mesh with the same faces (the same
    mesh sculpted, or converted for another character or game): each particle keeps its place on the mesh and its
    distance from it. Meshes pair by material name"""
    bl_idname = "ree_gpuc.fit_to_mesh"
    bl_label = "Fit to Mesh"
    bl_options = {"REGISTER", "UNDO"}

    source_mesh: bpy.props.StringProperty(
        name="From", description="The RE Mesh Editor collection of the mesh the particles sit on now")
    target_mesh: bpy.props.StringProperty(
        name="To", description="The RE Mesh Editor collection of the mesh to move them to. Its meshes must have the "
                               "same faces as the ones they pair with")
    use_target_armature: bpy.props.BoolProperty(
        name="Use Its Armature", default=True,
        description="Put the cloth on the target's armature: its Parts' skin, the header and the collisions follow "
                    "its bones. Off, the cloth stays on its armature")
    game: bpy.props.EnumProperty(
        name="Game", items=[g for g in props.GAMES if g[0] != gpuc_params.RE4_EXT],
        description="The game the target mesh is for: the cloth's header takes it. Its values stay as they are")

    @classmethod
    def poll(cls, context):
        coll = _settings(context).target
        return context.mode == "OBJECT" and coll is not None and not props.is_re4(coll) and bool(props.parts(coll))

    def invoke(self, context, event):
        arm = generate._armature(_settings(context).target)
        mesh = fileio.mesh_collection(arm) if arm is not None else None
        if mesh is not None and not self.source_mesh:
            self.source_mesh = mesh.name
        head = props.header(_settings(context).target)
        if head is not None and head.ree_gpuc_header.game != gpuc_params.RE4_EXT:
            self.game = head.ree_gpuc_header.game
        return context.window_manager.invoke_props_dialog(self, width=360)

    def draw(self, context):
        layout = self.layout
        layout.prop_search(self, "source_mesh", bpy.data, "collections")
        layout.prop_search(self, "target_mesh", bpy.data, "collections")
        layout.prop(self, "use_target_armature")
        layout.prop(self, "game")

    def execute(self, context):
        from . import fit
        coll = _settings(context).target
        src, dst = bpy.data.collections.get(self.source_mesh), bpy.data.collections.get(self.target_mesh)
        if src is None or dst is None:
            return refused(self, "Pick the mesh collections to move the particles from and to")
        try:
            text = fit.fit_cloth(coll, src, dst, self.use_target_armature, self.game)
        except (ValueError, generate.GenerateError) as e:
            return refused(self, f"Fit to Mesh: {e}")
        for obj in props.parts(coll):
            obj["ree_gpuc_notice"] = text
        self.report({"INFO"}, text)
        return {"FINISHED"}


class REE_GPUC_OT_attach_to_bones(bpy.types.Operator):
    """Make a Part imported from its file follow its bones: found as a grid of bone chains, it is regenerated when
    they move and its density can change. Refused, the Part left as it is, when no such grid makes the same
    particles, links and skin"""
    bl_idname = "ree_gpuc.attach_to_bones"
    bl_label = "Attach to Bones"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        if not (context.mode == "OBJECT" and props.is_part(obj) and canon.file_part(obj)
                and not canon.attached(obj) and not props.re4_without_bones(_cloth_of(obj))):
            return False
        if canon.edited(obj):
            return greyed(cls, "Its particles or faces were edited: import the file again to attach it")
        return True

    def execute(self, context):
        from . import structure
        obj = context.active_object
        try:
            obj["ree_gpuc_notice"] = structure.attach_to_bones(obj)
        except ValueError as e:
            return refused(self, f"{obj.name}: {e}")
        return {"FINISHED"}


class REE_GPUC_OT_follow_bones(bpy.types.Operator):
    """Move the Part's particles with its skin bones, from where the bones were when the particles were placed to
    where they are now, as the armature carries the skin. A Part does this by itself when the bones change"""
    bl_idname = "ree_gpuc.follow_bones"
    bl_label = "Follow Bones"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        from . import fit
        obj = context.active_object
        if not (context.mode == "OBJECT" and props.is_part(obj) and canon.has(obj) and not canon.attached(obj)):
            return False
        if fit._fittable(obj):
            return greyed(cls, "Its particles keep their file's places: an imported RE4 cloth, or one simulated in "
                               "several LODs")
        return True

    def execute(self, context):
        from . import fit, follow
        objs = [o for o in context.selected_objects
                if props.is_part(o) and canon.has(o) and not canon.attached(o) and not fit._fittable(o)]
        objs = objs or [context.active_object]
        total = 0
        for obj in objs:
            try:
                total += follow.follow(obj)
            except ValueError as e:
                return refused(self, f"{obj.name}: {e}")
            obj["ree_gpuc_check"] = "; ".join(generate.check(obj)) or "ok"
        return {"FINISHED"}


class _AnchorOp:
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return context.mode == "OBJECT" and bool(props.parts(_settings(context).target))

    @staticmethod
    def _parts(context):
        coll = _settings(context).target
        chosen = [o for o in context.selected_objects if props.is_part(o) and o.name in coll.all_objects]
        return chosen or props.parts(coll)


class REE_GPUC_OT_refit_to_mesh(_AnchorOp, bpy.types.Operator):
    """Move the particles with the mesh they were anchored to, by how far it moved under each since: an edit made
    to them stays. Then anchor them to it again. The selected Parts of the active cloth, else all of them"""
    bl_idname = "ree_gpuc.refit_to_mesh"
    bl_label = "Refit to Mesh"

    @classmethod
    def poll(cls, context):
        from . import anchors
        if not super().poll(context):
            return False
        if not any(anchors.ANCHOR_KEY in o.keys() for o in cls._parts(context)):
            return greyed(cls, "No Part is anchored to the mesh: Anchor to Mesh first")
        return True

    def execute(self, context):
        from . import anchors
        total, left = 0, []
        for obj in self._parts(context):                 # Parts with no anchors, or that cannot move, are passed over
            try:
                moved = anchors.refit(obj)
            except ValueError as e:
                left.append(f"{obj.name}: {e}")
                continue
            if moved is None:
                continue
            total += moved
            obj["ree_gpuc_check"] = "; ".join(generate.check(obj) + anchors.problems(obj)) or "ok"
        if left and not total:
            return refused(self, "; ".join(left[:2]))
        if left:
            self.report({"WARNING"}, f"Not moved: {'; '.join(left[:2])}")
        return {"FINISHED"}


class REE_GPUC_OT_anchor_to_mesh(_AnchorOp, bpy.types.Operator):
    """Anchor the particles to their armature's mesh as they are now, so that a later change of the mesh shows in
    Check and Refit to Mesh moves them with it. The selected Parts of the active cloth, else all of them"""
    bl_idname = "ree_gpuc.anchor_to_mesh"
    bl_label = "Anchor to Mesh"

    def execute(self, context):
        from . import anchors
        objs = self._parts(context)
        counts = [anchors.record(o) for o in objs]
        for obj in objs:
            obj["ree_gpuc_check"] = "; ".join(generate.check(obj) + anchors.problems(obj)) or "ok"
        if not any(counts):
            return refused(self, "No particle lies within 10 cm of a mesh of the armature's mesh collection")
        left = sum(int(o[canon.KEY]["count"]) - n for o, n in zip(objs, counts) if n)
        if left:
            self.report({"WARNING"}, f"{left} particles lie over 10 cm from the mesh: not anchored")
        return {"FINISHED"}


class REE_GPUC_OT_back_to_bones(bpy.types.Operator):
    """Lay the Part out from its bones again, as before Edit as Mesh: its particle, face and skin edits are lost,
    its values and settings from then are back"""
    bl_idname = "ree_gpuc.back_to_bones"
    bl_label = "Regenerate from Bones"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return context.mode == "OBJECT" and props.is_part(obj) and canon.from_bones(obj)

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        from . import structure
        obj = context.active_object
        structure.back_to_bones(obj)
        obj["ree_gpuc_notice"] = "Regenerated from its bones"
        return {"FINISHED"}


def _driven_cloth(context):
    """The cloth whose Driven Bones the buttons change: the active one, when it drives joints."""
    coll = _settings(context).target
    head = props.header(coll)
    if head is None or head.ree_gpuc_header.drive_mode == "VERTICES":
        return None
    return coll


class REE_GPUC_OT_driven_add(bpy.types.Operator):
    """Add the bones selected on the cloth's armature to its driven bones, else an empty entry to pick one"""
    bl_idname = "ree_gpuc.driven_add"
    bl_label = "Add Driven Bones"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _driven_cloth(context) is not None

    def execute(self, context):
        coll = _driven_cloth(context)
        canon.own_driven(coll)
        c = coll.ree_gpuc_cloth
        arm = generate._armature(coll)
        have = {b.name for b in c.driven_list}
        sel = generate._selected(arm) if arm is not None and arm.type == "ARMATURE" else set()
        picked = [b.name for b in arm.data.bones if b.name in sel] if sel else []
        new = [n for n in picked if n not in have]
        for name in new or [""]:
            c.driven_list.add().name = name
        c.driven_index = len(c.driven_list) - 1
        c.driven_bones = "LISTED"
        if picked and not new:
            self.report({"INFO"}, "The selected bones are listed already")
        return {"FINISHED"}


class REE_GPUC_OT_driven_remove(bpy.types.Operator):
    """Remove the active entry from the cloth's driven bones"""
    bl_idname = "ree_gpuc.driven_remove"
    bl_label = "Remove Driven Bone"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        coll = _driven_cloth(context)
        return coll is not None and 0 <= coll.ree_gpuc_cloth.driven_index < len(coll.ree_gpuc_cloth.driven_list)

    def execute(self, context):
        c = _driven_cloth(context).ree_gpuc_cloth
        c.driven_list.remove(c.driven_index)
        c.driven_index = min(c.driven_index, len(c.driven_list) - 1)
        return {"FINISHED"}


class REE_GPUC_OT_driven_from_skin(bpy.types.Operator):
    """List the bones Skin Bones drives (every bone the Parts are skinned to but the body's), to edit them"""
    bl_idname = "ree_gpuc.driven_from_skin"
    bl_label = "List Skin Bones"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _driven_cloth(context) is not None

    def execute(self, context):
        coll = _driven_cloth(context)
        canon.own_driven(coll)
        c = coll.ree_gpuc_cloth
        c.driven_list.clear()
        for name in canon.cloth_bones(props.parts(coll)):
            c.driven_list.add().name = name
        c.driven_bones = "LISTED"
        return {"FINISHED"}


class REE_GPUC_OT_normalize_skin(bpy.types.Operator):
    """Make each particle's bone weights as the export writes them: at most the game's number of bones, the
    lightest dropped, summing to 1. Locked groups keep their weights. In Weight Paint with a selection mask, only
    the selected particles"""
    bl_idname = "ree_gpuc.normalize_skin"
    bl_label = "Normalize Skin"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return props.is_part(obj) and canon.skin_part(obj) and obj.mode in {"OBJECT", "WEIGHT_PAINT"}

    def execute(self, context):
        from . import structure
        obj = context.active_object
        me = obj.data
        only = None
        if obj.mode == "WEIGHT_PAINT" and me.use_paint_mask_vertex:
            only = [v.index for v in me.vertices if v.select]
        elif obj.mode == "WEIGHT_PAINT" and me.use_paint_mask:
            only = sorted({i for p in me.polygons if p.select for i in p.vertices})
        empty = structure.normalize_skin(obj, only)[2]
        me.update()
        if empty:
            self.report({"WARNING"}, f"{empty} particles have no skin weight: paint them in a bone's group")
        return {"FINISHED"}


# --- preview simulation -------------------------------------------------------------------------------------

class REE_GPUC_OT_simulate(bpy.types.Operator):
    """Start or stop the preview simulation of the cloth's parts"""
    bl_idname = "ree_gpuc.simulate"
    bl_label = "Simulate"

    @classmethod
    def poll(cls, context):
        return sim.running() or bool(sim.parts(context.scene))

    def execute(self, context):
        if sim.running():
            sim.stop()
        else:
            sim.start(context.scene)
        for area in context.screen.areas:
            area.tag_redraw()
        return {"FINISHED"}


class REE_GPUC_OT_sim_reset(bpy.types.Operator):
    """Move the simulated particles back to their skinned positions"""
    bl_idname = "ree_gpuc.sim_reset"
    bl_label = "Reset"

    @classmethod
    def poll(cls, context):
        return sim.running()

    def execute(self, context):
        for obj in sim.parts(context.scene):
            sim.reset(obj, context.scene)
        return {"FINISHED"}


# --- the current Config follows the selection ---------------------------------------------------------------

def follow_selection(obj, scene) -> None:
    """Make the active object's cloth and Config current: a Config itself, a Part's Config, or a header's cloth."""
    s = scene.ree_gpuc
    from . import presets
    presets.follow_selection(obj, scene)
    cfg = obj if props.is_config(obj) else obj.ree_gpuc_part.config if props.is_part(obj) else None
    owner = cfg if props.is_config(cfg) else obj if props.is_header(obj) else None
    if owner is None:
        return
    coll = next((c for c in owner.users_collection if props.is_gpuc_collection(c)), None)
    if coll is not None and s.target != coll:
        s.target = coll
    if props.is_config(cfg) and s.config != cfg:
        s.config = cfg


_owner = object()


def _active_changed():
    ctx = bpy.context
    if ctx.view_layer is not None and ctx.view_layer.objects.active is not None:
        follow_selection(ctx.view_layer.objects.active, ctx.scene)


def _collection_changed():
    """Make a cloth active when its collection, or one inside it, becomes the active layer collection."""
    ctx = bpy.context
    lc = ctx.view_layer.active_layer_collection if ctx.view_layer is not None else None
    if lc is None:
        return
    coll = lc.collection
    cloth = coll if props.is_gpuc_collection(coll) else next(
        (c for c in bpy.data.collections if props.is_gpuc_collection(c) and coll in c.children_recursive), None)
    if cloth is not None and ctx.scene.ree_gpuc.target != cloth:
        ctx.scene.ree_gpuc.target = cloth


@bpy.app.handlers.persistent
def _subscribe(*_):          # loading a file clears msgbus subscriptions, so load_post subscribes again
    bpy.msgbus.clear_by_owner(_owner)
    bpy.msgbus.subscribe_rna(key=(bpy.types.LayerObjects, "active"), owner=_owner, args=(),
                             notify=_active_changed)
    bpy.msgbus.subscribe_rna(key=(bpy.types.ViewLayer, "active_layer_collection"), owner=_owner, args=(),
                             notify=_collection_changed)


# --- reference mesh: the exported .mesh imported as it is, its driven vertices picked on it --------------------

def _cloth_head(context):
    """The header of the cloth an operator acts for: the active object's when it is one, else the sidebar's."""
    obj = context.object
    return obj if props.is_header(obj) else props.header(_settings(context).target)


def _cloth_of_head(head):
    return next((c for c in bpy.data.collections if props.is_gpuc_collection(c) and head.name in c.objects), None)


class REE_GPUC_OT_import_reference(bpy.types.Operator, ImportHelper):
    """Import the exported .mesh as it is (every LOD) as the cloth's reference mesh, to pick the vertices it drives.
    When the cloth has a reference already, its picked vertices carry over by place"""
    bl_idname = "ree_gpuc.import_reference"
    bl_label = "Import Reference Mesh"
    bl_options = {"REGISTER", "UNDO"}

    filter_glob: bpy.props.StringProperty(default="*.mesh.*", options={"HIDDEN"})

    @classmethod
    def poll(cls, context):
        return _cloth_head(context) is not None or greyed(cls, "Choose a cloth first")

    def invoke(self, context, event):
        head = _cloth_head(context)
        coll = _cloth_of_head(head)
        found = fileio.find_mesh(coll)[0] if coll is not None else ""
        if found:
            self.filepath = found
        return super().invoke(context, event)

    def execute(self, context):
        head = _cloth_head(context)
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        h = head.ree_gpuc_header
        old = h.drive_reference if fileio.is_reference(h.drive_reference) else None
        try:
            ref, notes = fileio.import_reference(self.filepath)
        except fileio.ExportError as e:
            return refused(self, f"Not imported: {e}")
        if old is not None:
            lost = fileio.carry_selection(old, ref)
            notes.append(f"Picked vertices carried over from {old.name}"
                         + (f"; {lost} found no vertex at their place: pick them again" if lost else "")
                         + f". {old.name} is kept: delete it when done")
        h.drive_reference = ref
        h.drive_mode, h.drive_selection = "VERTICES", "REFERENCE"
        for note in notes:
            self.report({"INFO"}, note)
        return {"FINISHED"}


def _reference_edit_objects(context) -> list:
    return [o for o in context.objects_in_mode_unique_data if fileio.SUBMESH_KEY in o.keys()]


DRIVE_ACTIONS = [("ADD", "Add Selected", "Put the selected vertices in GPUC_Drive: the cloth drives them"),
                 ("REMOVE", "Remove Selected", "Take the selected vertices out of GPUC_Drive"),
                 ("SELECT", "Select Driven", "Select the vertices in GPUC_Drive (the selection only)")]


class REE_GPUC_OT_drive_vertices(bpy.types.Operator):
    """Add or remove the selected reference mesh vertices as driven, or select the driven ones"""
    bl_idname = "ree_gpuc.drive_vertices"
    bl_label = "Driven Vertices"
    bl_options = {"REGISTER", "UNDO"}

    action: bpy.props.EnumProperty(items=DRIVE_ACTIONS, default="ADD")

    @classmethod
    def poll(cls, context):
        return (context.mode == "EDIT_MESH" and bool(_reference_edit_objects(context))
                or greyed(cls, "Pick the driven vertices in Edit Mode"))

    def execute(self, context):
        for obj in _reference_edit_objects(context):
            bm = bmesh.from_edit_mesh(obj.data)
            vg = obj.vertex_groups.get(fileio.DRIVE_GROUP) or obj.vertex_groups.new(name=fileio.DRIVE_GROUP)
            layer = bm.verts.layers.deform.verify()
            k = vg.index
            for v in bm.verts:
                dv = v[layer]
                if self.action == "SELECT":
                    v.select_set(dv.get(k, 0.0) > 0)
                elif v.select and self.action == "ADD":
                    dv[k] = 1.0
                elif v.select and k in dv:
                    del dv[k]
            bm.select_flush_mode()
            bmesh.update_edit_mesh(obj.data)
        return {"FINISHED"}


class REE_GPUC_OT_drive_select_near(bpy.types.Operator):
    """Select the reference mesh vertices within a distance of the cloth's rest surface. Only the selection changes:
    adjust it, then Add Selected"""
    bl_idname = "ree_gpuc.drive_select_near"
    bl_label = "Select Near the Cloth"
    bl_options = {"REGISTER", "UNDO"}

    distance: bpy.props.FloatProperty(name="Distance", default=0.02, min=0.0, soft_max=0.1, precision=3,
                                      unit="LENGTH")
    extend: bpy.props.BoolProperty(name="Extend", default=False, description="Add to the current selection")

    @classmethod
    def poll(cls, context):
        return (context.mode == "EDIT_MESH" and bool(_reference_edit_objects(context))
                or greyed(cls, "Pick the driven vertices in Edit Mode"))

    def execute(self, context):
        from .modules import vertex_drive
        objs = _reference_edit_objects(context)
        ref = fileio.reference_of(objs[0])
        head = next((o for o in bpy.data.objects if props.is_header(o) and o.ree_gpuc_header.drive_reference == ref),
                    None) or _cloth_head(context)
        coll = _cloth_of_head(head) if head is not None else None
        if coll is None:
            return refused(self, "No cloth uses this reference mesh")
        try:
            pts, tris = fileio.cloth_surface(coll)
        except fileio.ExportError as e:
            return refused(self, str(e))
        frames = vertex_drive.tri_frames(pts, tris)
        for obj in objs:
            bm = bmesh.from_edit_mesh(obj.data)
            mat = np.array(obj.matrix_world, float)
            co = np.array([v.co for v in bm.verts], float).reshape(-1, 3) @ mat[:3, :3].T + mat[:3, 3]
            near = vertex_drive.distances(co, frames).min(1) < self.distance if len(co) else []
            for v, on in zip(bm.verts, near):
                v.select_set(bool(on) or (self.extend and v.select))
            bm.select_flush_mode()
            bmesh.update_edit_mesh(obj.data)
        return {"FINISHED"}


class REE_GPUC_OT_drive_spread_lods(bpy.types.Operator):
    """Give the reference mesh's later LODs the driven vertices of LOD0: a vertex is driven when the LOD0 vertex
    nearest it is"""
    bl_idname = "ree_gpuc.drive_spread_lods"
    bl_label = "LOD0 to Later LODs"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return fileio.reference_of(context.object) is not None

    def execute(self, context):
        ref = fileio.reference_of(context.object)
        mode = context.mode
        if mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        try:
            done = fileio.spread_lods(ref)
        except fileio.ExportError as e:
            return refused(self, str(e))
        finally:
            if mode == "EDIT_MESH":
                bpy.ops.object.mode_set(mode="EDIT")
        if not done:
            self.report({"INFO"}, "The reference mesh has no later LOD")
        return {"FINISHED"}


CLASSES = (REE_GPUC_OT_import, REE_GPUC_FH_import, REE_GPUC_OT_export, REE_GPUC_OT_create_header, REE_GPUC_OT_new_config,
           REE_GPUC_OT_move_to_group, REE_GPUC_OT_new_group,
           REE_GPUC_OT_check, REE_GPUC_OT_locate, REE_GPUC_OT_part_from_parents,
           REE_GPUC_OT_part_from_selected, REE_GPUC_OT_regenerate_part, REE_GPUC_OT_select_part_bones,
           REE_GPUC_OT_add_collider, REE_GPUC_OT_remove_collider, REE_GPUC_OT_collider_from_bones, REE_GPUC_OT_copy, REE_GPUC_OT_paste,
           REE_GPUC_OT_set_bits, REE_GPUC_OT_curve_key_add, REE_GPUC_OT_curve_key_remove, REE_GPUC_OT_curve_sort,
           REE_GPUC_OT_curve_reset, REE_GPUC_OT_edit_particles,
           REE_GPUC_OT_reset_rest_offsets, REE_GPUC_OT_part_shape, REE_GPUC_OT_set_value, REE_GPUC_OT_paint, REE_GPUC_OT_normalize_skin,
           REE_GPUC_OT_edit_as_mesh, REE_GPUC_OT_back_to_bones, REE_GPUC_OT_driven_add,
           REE_GPUC_OT_driven_remove, REE_GPUC_OT_driven_from_skin, REE_GPUC_OT_part_from_mesh,
           REE_GPUC_OT_part_from_render_mesh,
           REE_GPUC_OT_attach_to_bones, REE_GPUC_OT_follow_bones, REE_GPUC_OT_refit_to_mesh,
           REE_GPUC_OT_anchor_to_mesh, REE_GPUC_OT_fit_to_mesh,
           REE_GPUC_OT_simulate, REE_GPUC_OT_sim_reset, REE_GPUC_OT_import_reference,
           REE_GPUC_OT_drive_vertices, REE_GPUC_OT_drive_select_near, REE_GPUC_OT_drive_spread_lods)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    _subscribe()
    bpy.app.handlers.load_post.append(_subscribe)


def unregister():
    bpy.msgbus.clear_by_owner(_owner)
    if _subscribe in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_subscribe)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
