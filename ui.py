"""Panels of the 3D view's RE GPUC tab and the per-object panels in Properties > Object.

Panels only draw: a value that applies only while its switch is on, or whose effect is unknown
(``props.UNVERIFIED``, the Unknown fields), is drawn inactive but stays editable.
"""
import os

import bpy

from . import canon, props

CATEGORY = "RE GPUC"


def _split(layout):
    col = layout.column()
    col.use_property_split, col.use_property_decorate = True, False
    return col


def _collections(layout, s):
    """Draw the active cloth."""
    layout.label(text="Active GPUC Collection")
    layout.prop(s, "target", text="", icon="COLLECTION_COLOR_06")


def _bits(layout, data, prop, target):
    """Draw a flag field with the button that opens its bit dialog."""
    row = layout.row()
    row.prop(data, prop)
    row.operator("ree_gpuc.set_bits", text="", icon="DOWNARROW_HLT").target = target


# --- the 3D view's RE GPUC tab -------------------------------------------------------------------------------

class _Sidebar:
    bl_space_type, bl_region_type, bl_category = "VIEW_3D", "UI", CATEGORY


class REE_GPUC_PT_cloth(_Sidebar, bpy.types.Panel):
    bl_label = "GPUC: Collection"

    def draw(self, context):
        s = context.scene.ree_gpuc
        layout = self.layout
        row = layout.row(align=True)
        row.operator("ree_gpuc.import_file", icon="IMPORT")
        row.operator("ree_gpuc.export_file", icon="EXPORT")
        row = layout.row(align=True)
        row.operator("ree_gpuc.create_header", text="Create", icon="ADD")
        row.operator("ree_gpuc.check", icon="VIEWZOOM")
        _collections(layout, s)
        layout.label(text="Config for New Parts")
        row = layout.row(align=True)
        row.prop(s, "config", text="")
        row.operator("ree_gpuc.new_config", text="", icon="ADD")


def _settings_part(context, s):
    """The Part or Part Group the Settings tab shows: the one chosen, else the active one."""
    if s.settings_part is not None and s.target is not None and s.settings_part.name in s.target.all_objects:
        return s.settings_part
    obj = context.active_object
    return obj if props.is_part(obj) or props.is_group(obj) else None


def _settings_config(context, s):
    """The Config the Settings tab shows: the one chosen, else the active Part's, else the one for new Parts."""
    if s.settings_config is not None and s.target is not None and s.settings_config.name in s.target.all_objects:
        return s.settings_config
    part = _settings_part(context, s)
    if part is not None and part.ree_gpuc_part.config is not None:
        return part.ree_gpuc_part.config
    return s.config or (props.configs(s.target) or [None])[0]


def _chooser(layout, s, prop, obj):
    """A dropdown of the Settings tab's object and a button that selects it."""
    row = layout.row(align=True)
    row.prop(s, prop, text="")
    sub = row.row(align=True)
    sub.enabled = obj is not None
    sub.operator("ree_gpuc.locate", text="", icon="RESTRICT_SELECT_OFF").name = obj.name if obj else ""


class REE_GPUC_PT_settings(_Sidebar, bpy.types.Panel):
    """The cloth's settings, one kind at a time; the same as the Object properties' GPUC panels."""
    bl_label = "GPUC: Settings"

    def draw(self, context):
        s = context.scene.ree_gpuc
        layout = self.layout
        layout.row().prop(s, "settings_tab", expand=True)
        head = props.header(s.target)
        if s.settings_tab in {"FILE", "HEADER"}:
            if head is None:
                layout.label(text="No cloth chosen")
            elif s.settings_tab == "FILE":
                draw_file(layout, context, head)
            else:
                draw_header(layout, head)
        elif s.settings_tab == "CONFIG":
            cfg = _settings_config(context, s)
            _chooser(layout, s, "settings_config", cfg)
            if cfg is None:
                return
            users = [o for o in props.parts(s.target) if (props.group_of(o) or o).ree_gpuc_part.config == cfg]
            layout.label(text=f"Used by {len(users)} Parts")
            draw_config(layout, context, cfg)
        else:
            obj = _settings_part(context, s)
            _chooser(layout, s, "settings_part", obj)
            if obj is None:
                return
            if props.is_group(obj):
                draw_group(layout, context, obj)
            else:
                draw_part(layout, context, obj)


class REE_GPUC_PT_proxy(_Sidebar, bpy.types.Panel):
    """The tools that make or change the proxy mesh itself: its particles, faces and rest places."""
    bl_label = "GPUC: Proxy Mesh"

    def draw(self, context):
        s = context.scene.ree_gpuc
        layout = self.layout
        obj = context.active_object
        layout.label(text="Create")
        col = layout.column(align=True)
        col.operator("ree_gpuc.part_from_parents", icon="BONE_DATA")
        col.operator("ree_gpuc.part_from_selected", icon="BONE_DATA")
        col.operator("ree_gpuc.part_from_render_mesh", icon="MOD_REMESH")
        col.operator("ree_gpuc.part_from_mesh", icon="MESH_DATA")
        layout.label(text="Edit")
        col = layout.column(align=True)
        col.operator("ree_gpuc.regenerate_part", icon="FILE_REFRESH")
        if props.is_part(obj) and canon.from_bones(obj) and not canon.attached(obj):
            col.operator("ree_gpuc.back_to_bones", icon="LOOP_BACK")
        else:
            col.operator("ree_gpuc.edit_as_mesh", icon="EDITMODE_HLT")
        col.operator("ree_gpuc.select_part_bones", icon="RESTRICT_SELECT_OFF")
        layout.label(text="Shape")
        col = layout.column(align=True)
        for key, label in (("SLIT", "Cut Slit"), ("REMOVE", "Remove Faces"), ("RESTORE", "Restore Shape")):
            col.operator("ree_gpuc.part_shape", text=label).action = key
        layout.label(text="Rest Offsets")
        layout.prop(s, "show_base_positions")
        row = layout.row(align=True)
        row.operator("ree_gpuc.reset_rest_offsets", text="Reset Selected").selected_only = True
        row.operator("ree_gpuc.reset_rest_offsets", text="Reset All").selected_only = False
        header, body = layout.panel("ree_gpuc_proxy_fit", default_closed=True)
        header.label(text="Fit to Mesh")
        if body is not None:
            body.operator("ree_gpuc.fit_to_mesh", icon="MOD_SHRINKWRAP")
            row = body.row(align=True)
            row.operator("ree_gpuc.refit_to_mesh", icon="FILE_REFRESH")
            row.operator("ree_gpuc.anchor_to_mesh", icon="PINNED")


def _value_range(layout, context):
    """The chosen particle value's mapping range on the active Part (Simulation weight: fixed)."""
    s = context.scene.ree_gpuc
    obj = context.active_object
    if s.field == "sim_weight":
        layout.label(text="Mapping Range: 0 - 1 (fixed)")
    elif props.is_part(obj):
        layout.label(text=f"Mapping Range · {obj.name}")
        row = layout.row(align=True)
        row.prop(obj.ree_gpuc_part, s.field + "_range", index=0, text="Min")
        row.prop(obj.ree_gpuc_part, s.field + "_range", index=1, text="Max")


def _value_tool(layout, context, setting: bool):
    """The particle value chooser, its mapping range and, with ``setting``, the value to set (the UV editor's)."""
    s = context.scene.ree_gpuc
    _split(layout).prop(s, "field")
    _value_range(layout, context)
    if setting:
        col = _split(layout)
        col.active = context.mode == "EDIT_MESH"
        col.prop(s, "value")
        layout.operator("ree_gpuc.set_value", icon="CHECKMARK")


def _value_rows(layout, context, items):
    s = context.scene.ree_gpuc
    edit = context.mode == "EDIT_MESH"
    col = layout.column(align=True)
    for key, label, *_ in items:
        row = col.row(align=True)
        row.prop_enum(s, "field", key, text=label)
        row.operator("ree_gpuc.paint", text="", icon="BRUSH_DATA").field = key
        if edit:
            row.operator("ree_gpuc.set_value", text="", icon="CHECKMARK").field = key


class REE_GPUC_PT_particles(_Sidebar, bpy.types.Panel):
    """What the proxy mesh carries for the gpuc: particle values, links, welds and skin."""
    bl_label = "GPUC: Particles & Constraints"

    def draw(self, context):
        s = context.scene.ree_gpuc
        layout = self.layout
        layout.label(text="Particle Values")
        items = props._field_items(s, context)
        _value_rows(layout, context, [x for x in items if not x[0].startswith("unkn")])
        unknown = [x for x in items if x[0].startswith("unkn")]
        if unknown:
            header, body = layout.panel("ree_gpuc_values_unknown", default_closed=True)
            header.label(text="Unknown Values")
            if body is not None:
                _value_rows(body, context, unknown)
        _value_range(layout, context)
        if context.mode == "EDIT_MESH":
            _split(layout).prop(s, "value")
        from . import linkedit
        if linkedit.part(context) is not None:
            layout.separator()
            layout.label(text="Links")
            _links(layout, context)
        layout.separator()
        layout.operator("ree_gpuc.weld_parts", icon="AUTOMERGE_ON")
        obj = context.active_object
        if props.is_part(obj) and canon.skin_part(obj):
            layout.separator()
            layout.label(text="Skin")
            _skin_rows(layout, obj)


class REE_GPUC_PT_collision(_Sidebar, bpy.types.Panel):
    bl_label = "GPUC: Collision"

    def draw(self, context):
        s = context.scene.ree_gpuc
        layout = self.layout
        _split(layout).prop(s, "collider_kind")
        layout.operator("ree_gpuc.collider_from_bones", icon="MESH_CAPSULE")


class REE_GPUC_PT_presets(_Sidebar, bpy.types.Panel):
    bl_label = "GPUC: Presets"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        from . import presets
        layout = self.layout
        s = context.scene.ree_gpuc_presets
        layout.prop(s, "kind")
        game = presets.context_game(s, context)
        label = "Preview (all games)" if game == "ANY" else dict((x[0], x[1]) for x in props.GAMES)[game]
        layout.label(text=label)
        layout.prop(s, "preset")
        layout.operator("ree_gpuc.apply_preset", icon="CHECKMARK")
        row = layout.row(align=True)
        row.operator("ree_gpuc.save_preset", icon="ADD")
        row.operator("ree_gpuc.open_preset_folder", text="", icon="FILE_FOLDER")
        layout.separator()
        row = layout.row(align=True)
        row.operator("ree_gpuc.copy")
        row.operator("ree_gpuc.paste")
        clip = context.scene.get("ree_gpuc_clipboard")
        layout.label(text=f"Copied: {clip['type']} ({clip['source']})" if clip else "Copied: nothing")


class REE_GPUC_PT_simulate(_Sidebar, bpy.types.Panel):
    bl_label = "GPUC: Preview Simulation"

    @classmethod
    def poll(cls, context):
        from . import sim
        return context.mode != "EDIT_MESH" or sim.running()   # still shown while running, to stop it

    def draw(self, context):
        from . import sim
        layout = self.layout
        st, s = context.scene.ree_gpuc_sim, context.scene.ree_gpuc
        row = layout.row(align=True)
        running = sim.running()
        row.operator("ree_gpuc.simulate", text="Stop" if running else "Simulate",
                     icon="PAUSE" if running else "PLAY", depress=running)
        row.operator("ree_gpuc.sim_reset", icon="FILE_REFRESH")
        error = context.scene.get("ree_gpuc_sim_error")
        if error:
            layout.label(text=f"Stopped: {error}", icon="ERROR")
        header, body = layout.panel("ree_gpuc_sim_settings")
        header.label(text="Sim Settings")
        if body is not None:
            col = _split(body)
            col.prop(st, "iterations")
            col.prop(st, "follow_pose")
        header, body = layout.panel("ree_gpuc_sim_force")
        header.label(text="Sim Force")
        if body is not None:
            for switch, kind in (("use_gravity", "CONSTANT"), ("use_wind", "WIND")):
                col = _split(body)
                col.prop(st, switch)
                obj = sim.force_object(context.scene, kind)
                if obj is None or not getattr(st, switch):
                    continue
                f = obj.ree_gpuc_force
                sub = col.column(align=True)
                for name in (("accel",) if kind == "CONSTANT" else ("lo", "hi", "period")):
                    sub.prop(f, name)
                sub.label(text=f"Scale x {sim.gain(obj):.3g}")
        header, body = layout.panel("ree_gpuc_sim_collider")
        header.label(text="Sim Collider")
        if body is not None:
            row = body.row()
            row.template_list("REE_GPUC_UL_colliders", "", context.scene, "objects", st, "collider_index", rows=3)
            side = row.column(align=True)
            side.operator("ree_gpuc.add_collider", text="", icon="ADD").kind = s.test_collider_kind
            side.operator("ree_gpuc.remove_collider", text="", icon="REMOVE")
            _split(body).prop(s, "test_collider_kind", text="New Shape")
            obj = context.active_object
            if props.is_collider(obj):
                _collider(body, obj.ree_gpuc_collider)


class REE_GPUC_UL_colliders(bpy.types.UIList):
    """Test colliders of the active cloth"""

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "name", text="", emboss=False, icon="SPHERE" if item.ree_gpuc_collider.kind == "SPHERE"
                 else {"CAPSULE": "MESH_CAPSULE", "PLANE": "MESH_PLANE", "BOX": "MESH_CUBE"}[item.ree_gpuc_collider.kind])
        row.prop(item, "hide_viewport", text="", emboss=False)

    def filter_items(self, context, data, propname):
        from . import sim
        objects = getattr(data, propname)
        flags = [self.bitflag_filter_item if props.is_collider(o) and sim.ours(context.scene, o) else 0
                 for o in objects]
        order = bpy.types.UI_UL_list.sort_items_by_name(objects, "name")
        return flags, order


class REE_GPUC_PT_display(_Sidebar, bpy.types.Panel):
    bl_label = "GPUC: Display"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        s = context.scene.ree_gpuc
        layout = self.layout
        header, body = layout.panel("ree_gpuc_display_general")
        header.label(text="General Display")
        if body is not None:
            col = _split(body)
            col.prop(s, "follow_pose")
            sub = col.column(heading="Draw Selected Only")
            sub.prop(s, "selected_only_object")
            sub.prop(s, "selected_only_edit")
        header, body = layout.panel("ree_gpuc_display_particles", default_closed=True)
        header.prop(s, "show_particles")
        if body is not None:
            col = _split(body)
            col.prop(s, "in_front")              # also applies to part meshes and base positions: never inactive
            col = _split(body)
            col.active = s.show_particles
            col.prop(s, "particle_style")
            col.prop(s, "sphere_alpha" if s.particle_style == "SPHERE" else "point_size")
            col.prop(s, "colour_by")
        header, body = layout.panel("ree_gpuc_display_links", default_closed=True)
        header.prop(s, "show_links")
        if body is not None:
            col = _split(body)
            col.active = s.show_links
            col.prop(s, "selected_links_in_front")
            col.prop(s, "links_in_front")
            col.prop(s, "link_colour")
            shapes = col.column(heading="Shapes")
            for name, label, _ in props.LINK_SHAPES:
                shapes.prop(s, "show_" + name, text=label)
        header, body = layout.panel("ree_gpuc_display_limits", default_closed=True)
        header.prop(s, "show_limits")
        if body is not None:
            col = _split(body)
            col.active = s.show_limits
            col.prop(s, "show_max_distance")
            if not props.is_re4(s.target):            # RE4 has no space limits
                col.prop(s, "show_space_limit")
            col.prop(s, "show_backstop")
            sub = col.column()
            sub.active = s.show_max_distance or s.show_space_limit or s.show_backstop
            sub.prop(s, "limits_in_front")
        header, body = layout.panel("ree_gpuc_display_colliders", default_closed=True)
        header.prop(s, "show_colliders")
        if body is not None:
            col = _split(body)
            col.active = s.show_colliders
            col.prop(s, "colliders_in_front")
        header, body = layout.panel("ree_gpuc_display_other", default_closed=True)
        re4 = props.is_re4(s.target)              # RE4 Configs have no curves
        header.label(text="UV" if re4 else "Curves and UV")
        if body is not None:
            col = _split(body)
            if not re4:
                col.prop(s, "show_curves")
            col.prop(s, "show_uv_values")


class REE_GPUC_PT_uv(bpy.types.Panel):
    bl_space_type, bl_region_type, bl_category = "IMAGE_EDITOR", "UI", CATEGORY
    bl_label = "GPUC: Particles"

    @classmethod
    def poll(cls, context):
        return context.mode == "EDIT_MESH" and any(props.is_part(o) for o in context.objects_in_mode)

    def draw(self, context):
        s = context.scene.ree_gpuc
        _value_tool(self.layout, context, setting=True)
        col = _split(self.layout)
        col.prop(s, "colour_by")
        col.prop(s, "show_uv_values")


# --- Properties > Object: one panel per kind of object -------------------------------------------------------

class _ObjectPanel:
    bl_space_type, bl_region_type, bl_context = "PROPERTIES", "WINDOW", "object"
    KIND = None

    @classmethod
    def poll(cls, context):
        return cls.KIND(context.object)


class REE_GPUC_PT_object_header(_ObjectPanel, bpy.types.Panel):
    bl_label = "GPUC Header"
    KIND = staticmethod(props.is_header)

    def draw(self, context):
        draw_header(self.layout, context.object)


def draw_file(layout, context, head) -> None:
    """The settings of the whole file: game, what it drives and how, its mesh and reference collision."""
    h = head.ree_gpuc_header
    keep = "ree_gpuc_raw" in head.keys()
    col = _split(layout)
    sub = col.column()
    sub.enabled = not keep                                     # an imported cloth: the game is the file's
    sub.prop(h, "game")
    if h.game in props.MESH_HASH_GAMES:
        col.prop(h, "mesh_path")
    if h.game != ".221108868":                                 # RE4 has no CLSP
        col.prop(h, "reference_clsp")
    if h.game in props.VERTEX_DRIVE_GAMES:
        sub = col.column()
        sub.prop(h, "drive_mode")
        if h.drive_mode == "VERTICES" and h.game in props.EXPERIMENTAL_DRIVE:
            sub.label(text="Experimental", icon="EXPERIMENTAL")
    if h.drive_mode == "VERTICES" and h.game in props.VERTEX_DRIVE_GAMES:
        col.prop(h, "drive_selection")
        if h.drive_selection == "DISTANCE":
            col.prop(h, "drive_distance")
        elif h.drive_selection == "BONES":
            col.prop(h, "drive_limit")
            sub = col.column()
            sub.active = h.drive_limit
            sub.prop(h, "drive_distance")
        elif h.drive_selection == "REFERENCE":
            col.prop(h, "drive_reference")
            col.operator("ree_gpuc.import_reference",
                         text="Import Reference Mesh Again" if h.drive_reference else "Import Reference Mesh",
                         icon="IMPORT")
        col.prop(h, "drive_slots")
    from . import reference
    coll = reference.cloth_of(head)
    if coll is not None and h.drive_mode != "VERTICES":
        _driven_bones(layout, coll, head)


def draw_header(layout, head) -> None:
    """The values of the file's header."""
    from .modules import gpuc_params
    h = head.ree_gpuc_header
    keep = "ree_gpuc_raw" in head.keys()
    col = _split(layout)
    if h.game == ".221108868" and not keep:
        col.prop(h, "re4_unk44")
        if h.drive_mode != "VERTICES":
            col.prop(h, "re4_unk60")
    fields = gpuc_params.header_fields(h.game)
    for name, label, _, kind, known, _, _ in props.HEADER_FIELDS:
        if name not in fields:
            continue
        if name == "kernel_flags":
            _bits(col, h, name, "ree_gpuc_header.kernel_flags")
            continue
        sub = col.column()
        sub.active = known
        sub.prop(h, name, text=label)


class REE_GPUC_PT_driven_vertices(_Sidebar, bpy.types.Panel):
    """The reference mesh's driven vertices (a cloth that drives mesh vertices picks them here)"""
    bl_label = "GPUC: Driven Vertices"

    @classmethod
    def poll(cls, context):
        from . import fileio
        return fileio.reference_of(context.object) is not None

    def draw(self, context):
        from . import fileio
        layout = self.layout
        ref = fileio.reference_of(context.object)
        heads = [o for o in bpy.data.objects if props.is_header(o) and o.ree_gpuc_header.drive_reference == ref]
        layout.label(text=f"Reference of {os.path.basename(str(ref[fileio.REFERENCE_KEY]))}", icon="MESH_DATA")
        layout.label(text="Cloth: " + (", ".join(h.users_collection[0].name for h in heads if h.users_collection)
                                       or "none uses it"))
        counts = {}
        for obj in fileio.reference_objects(ref):
            li = int(obj[fileio.SUBMESH_KEY][0])
            counts[li] = counts.get(li, 0) + len(fileio.group_members(obj))
        layout.label(text="Driven: " + ", ".join(f"LOD{k} {n}" for k, n in sorted(counts.items())))
        # selecting changes no driven vertex; Add / Remove Selected then change GPUC_Drive
        layout.label(text="Select:")
        row = layout.row(align=True)
        op = row.operator("ree_gpuc.drive_select_near", text="Near the Cloth", icon="RESTRICT_SELECT_OFF")
        if heads:
            op.distance = heads[0].ree_gpuc_header.drive_distance
        row.operator("ree_gpuc.drive_vertices", text="Driven", icon="RESTRICT_SELECT_OFF").action = "SELECT"
        layout.label(text="Change:")
        row = layout.row(align=True)
        row.operator("ree_gpuc.drive_vertices", text="Add Selected", icon="ADD").action = "ADD"
        row.operator("ree_gpuc.drive_vertices", text="Remove Selected", icon="REMOVE").action = "REMOVE"
        layout.operator("ree_gpuc.drive_spread_lods", icon="MOD_DECIM")


# (switch, the Config values that apply only while it is on)
CONFIG_GATES = (("second_damping", ("second_velocity_damping", "second_damping_speed")),
                ("overwrite_translation", ("blend_translation",)),
                ("overwrite_rotation", ("blend_rotation",)),
                ("use_speed_limit", ("speed_limit",)),
                ("use_angular_speed_limit", ("angular_speed_limit",)))


class REE_GPUC_PT_object_config(_ObjectPanel, bpy.types.Panel):
    bl_label = "GPUC Config"
    KIND = staticmethod(props.is_config)

    def draw(self, context):
        draw_config(self.layout, context, context.object)
class REE_GPUC_UL_bones(bpy.types.UIList):
    """A cloth's driven bones: each with its index on the armature"""

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        from . import generate
        arm = generate._armature(data.id_data)
        bones = arm.data.bones if arm is not None and arm.type == "ARMATURE" else None
        at = bones.find(item.name) if bones is not None and item.name else -1
        row = layout.row(align=True)
        number = row.row()
        number.ui_units_x = 2.2
        number.alert = at < 0
        number.label(text=f"#{at}" if at >= 0 else "?")
        row.prop(item, "name", text="", emboss=False, icon="BONE_DATA")


def draw_config(layout, context, obj) -> None:
    """A Config's values."""
    cfg = obj.ree_gpuc_config
    if props.is_re4_object(obj):
        from .modules import re4
        col = _split(layout)
        for name in re4.CONFIG:
            sub = col.column()
            sub.active = name in props.RE4_CONFIG_FIELDS          # the flags: effect unknown
            sub.prop(cfg, name)
        return
    gated = ({n for _, names in CONFIG_GATES for n in names} | {g for g, _ in CONFIG_GATES}
             | {speed for _, _, _, speed in props.CURVES})
    col = _split(layout)
    _bits(col, cfg, "info_state", "ree_gpuc_config.info_state")
    for name, label, _, _ in props.CONFIG_FIELDS:
        if name not in gated:
            sub = col.column()
            sub.active = name not in props.UNVERIFIED
            sub.prop(cfg, name, text=label, slider=name in props.SLIDERS)
    labels = {name: label for name, label, _, _ in props.CONFIG_FIELDS}
    for switch, names in CONFIG_GATES:
        col = _split(layout)
        col.prop(cfg, switch, text=labels[switch])
        sub = col.column()
        sub.active = getattr(cfg, switch)
        for name in names:
            sub.prop(cfg, name, text=labels[name], slider=name in props.SLIDERS)
    for name, label, switch, speed in props.CURVES:
        header, body = layout.panel(f"ree_gpuc_{name}", default_closed=True)
        curve = getattr(cfg, name)
        header.label(text=f"{label} ({len(curve.keys)} keys)" if not getattr(cfg, switch)
                     else f"{label} (off: {labels[switch]})")
        if body is not None:
            body.active = not getattr(cfg, switch)
            _curve(body, cfg, curve, name, labels[speed], speed)
    header, body = layout.panel("ree_gpuc_config_unknown", default_closed=True)
    header.label(text="Unknown")
    if body is not None:
        col = _split(body)
        col.active = False
        for name, label, _, _ in props.CONFIG_UNKNOWNS:
            col.prop(cfg, name, text=label)


def _driven_bones(layout, coll, head):
    """The cloth's Driven Bones, and the joints its file drives (kept as they are)."""
    from . import fileio
    c = coll.ree_gpuc_cloth
    col = _split(layout)
    col.prop(c, "driven_bones")
    if c.driven_bones == "LISTED":
        row = layout.row()
        row.template_list("REE_GPUC_UL_bones", "", c, "driven_list", c, "driven_index", rows=4)
        side = row.column(align=True)
        side.operator("ree_gpuc.driven_add", text="", icon="ADD")
        side.operator("ree_gpuc.driven_remove", text="", icon="REMOVE")
        side.separator()
        side.operator("ree_gpuc.driven_from_skin", text="", icon="BONE_DATA")
        if not c.driven_list:
            layout.label(text="No bone listed: the new Parts drive none", icon="INFO")
    else:
        layout.operator("ree_gpuc.driven_from_skin", icon="BONE_DATA")
    joints = [n for n in head.get(fileio.JOINTS_KEY, ()) if n]
    if joints:
        header, body = layout.panel("ree_gpuc_file_joints", default_closed=True)
        header.label(text=f"The File's Joints ({len(joints)}, kept)")
        if body is not None:
            col = body.column(align=True)
            col.active = False
            for name in joints:
                col.label(text=name, icon="BONE_DATA")


class REE_GPUC_UL_keys(bpy.types.UIList):
    """Keys of a Config curve"""

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item, "time", text="", emboss=False)
        row.prop(item, "value", text="", emboss=False)
        row.prop(item, "type", text="", emboss=False)


def _curve(layout, cfg, curve, name, speed_label, speed):
    col = _split(layout)
    col.prop(cfg, speed, text=speed_label, slider=speed in props.SLIDERS)
    row = layout.row()
    row.template_list("REE_GPUC_UL_keys", name, curve, "keys", curve, "active_key", rows=4)
    side = row.column(align=True)
    for op, icon in (("curve_key_add", "ADD"), ("curve_key_remove", "REMOVE")):
        side.operator(f"ree_gpuc.{op}", text="", icon=icon).curve = name
    side.separator()
    side.operator("ree_gpuc.curve_sort", text="", icon="SORTTIME").curve = name
    side.operator("ree_gpuc.curve_reset", text="", icon="FILE_REFRESH").curve = name
    if not curve.ordered():
        layout.label(text="Keys out of time order", icon="ERROR")
    if 0 <= curve.active_key < len(curve.keys):
        key = curve.keys[curve.active_key]
        col = _split(layout)
        col.prop(key, "time")
        col.prop(key, "value")
        col.prop(key, "type")
        sub = col.column(align=True)
        sub.active = key.type in props.HERMITE_TYPES
        sub.prop(key, "in_tangent")
        sub.prop(key, "out_tangent")
        sub = col.column(align=True)
        sub.active = key.type in props.WEIGHTED_TYPES
        sub.prop(key, "in_weight")
        sub.prop(key, "out_weight")
    col = _split(layout)
    _bits(col, curve, "clamp_flags", f"ree_gpuc_config.{name}.clamp_flags")
    sub = col.column(align=True)
    sub.active = bool(curve.clamp_flags & 1)
    sub.prop(curve, "clamp_min")
    sub.prop(curve, "clamp_max")
    sub = col.column()
    sub.active = False
    for prop in ("unk04", "unk08", "unk14", "unk1c"):
        sub.prop(curve, prop)


def _skin_rows(layout, obj):
    arm = canon.skin_armature(obj)
    if arm is None:
        layout.label(text="No armature: Blender's Normalize also changes the value groups", icon="ERROR")
    else:
        lost = [n for n in canon.skin_group_names(obj) if n not in arm.data.bones]
        if lost:
            layout.label(text=f"{len(lost)} skin groups name no bone of {arm.name}: Blender's Normalize leaves "
                              f"them out", icon="INFO")
    layout.operator("ree_gpuc.normalize_skin", icon="MOD_VERTEX_WEIGHT")


def _fix(layout, text) -> None:
    """Under a Part's problem, how to fix it (``errors``), its first sentence."""
    from . import errors
    found = errors.explain(str(text))
    if found is None:
        return
    name, _, _, fix = found
    col = layout.column(align=True)
    col.scale_y = 0.8
    import textwrap
    for k, line in enumerate(textwrap.wrap(fix.split(". ")[0].rstrip(".") + ".", 70)):
        col.label(text=line, icon="INFO" if k == 0 else "BLANK1")


def _overall_stiffness(layout, context, obj) -> None:
    """The Part's overall stiffness of each link shape, which the links without one of their own take; a
    stiffness preset to apply to it or save it as."""
    from . import linkedit
    p, s = obj.ree_gpuc_part, context.scene.ree_gpuc
    layout.separator()
    layout.label(text="Overall Stiffness Settings")
    row = layout.row(align=True)
    row.prop(s, "stiffness_preset", text="")
    row.operator("ree_gpuc.stiffness_apply_overall", text="Apply", icon="CHECKMARK")
    row.operator("ree_gpuc.stiffness_save_overall", text="", icon="ADD")
    counts = linkedit.own_counts(obj)
    for k, (name, label, _) in enumerate(props.LINK_SHAPES):
        tail = getattr(p, name)
        own, n = counts[k]
        header, body = layout.panel(f"ree_gpuc_link_{name}", default_closed=True)
        row = header.row(align=True)
        row.label(text=label + (" *" if tail.conditional else "") + (f" ({own} own)" if own else ""))
        row.prop(tail, "k", text="Stiffness", slider=True)
        if body is None:
            continue
        row = body.row(align=True)
        row.label(text=f"{n - own} of {n} links take it" if n else "No links of this shape")
        sub = row.row()
        sub.enabled = own > 0
        sub.operator("ree_gpuc.links_follow_all", text="Apply to All").shape = k
        body.prop(tail, "conditional")
        sub = body.column(align=True)
        sub.active = tail.conditional
        sub.prop(tail, "k2", slider=True)
        row = sub.row(align=True)
        row.prop(tail, "lo", text="Low", slider=True)
        row.prop(tail, "hi", text="High", slider=True)
        body.label(text=tail.summary())


def _links(layout, context):
    """The links between the selected particles of the Part in Edit Mode."""
    from . import linkedit
    obj = linkedit.part(context)
    d = canon.load(obj)
    s = context.scene.ree_gpuc
    why = linkedit.why_not(obj)
    if why:
        layout.label(text=why, icon="INFO")
        return
    every, idx = linkedit.between(obj, d), linkedit.picked(obj, d, context.scene)
    ln, tails = canon.links(d), canon.link_tails(obj, d)
    col = layout.column(align=True)
    col.label(text=f"{len(idx)} of {len(every)} links between the selected particles")
    for k, (_, label, _) in enumerate(props.LINK_SHAPES):
        mine = every[ln[every, 3] == k]
        text = f"{label}: 0"
        if len(mine):
            ks = tails[mine, 0]
            stiff = f"{ks.min():.3g}" if ks.min() == ks.max() else f"{ks.min():.3g}-{ks.max():.3g}"
            own = int(d["own"][mine].sum())
            text = f"{label}: {len(mine)} ({own} own), stiffness {stiff}"
        row = col.row(align=True)
        row.active = bool(len(mine))
        row.prop(s, "link_pick", index=k, text=text)
    layout.label(text="Stiffness")
    row = layout.row(align=True)
    row.operator("ree_gpuc.link_stiffness", icon="MODIFIER")
    row.operator("ree_gpuc.link_follow", icon="LINKED")
    row = layout.row(align=True)
    row.prop(s, "stiffness_preset", text="")
    row.operator("ree_gpuc.link_save_preset", text="", icon="ADD")
    layout.operator("ree_gpuc.link_apply_preset", text=f"Apply to {len(idx)} Selected Links", icon="CHECKMARK")
    layout.label(text="Links")
    sub = layout.column(align=True)
    sub.enabled = not linkedit.why_not(obj, structure=True)
    sub.operator("ree_gpuc.link_remove", text=f"Remove {len(idx)} Links", icon="X")
    sub.operator_menu_enum("ree_gpuc.link_add", "shape", text="Add Link Between Two", icon="ADD")
    if not sub.enabled:
        layout.label(text="Its file's structure stays: tails only", icon="INFO")


class REE_GPUC_PT_object_part(_ObjectPanel, bpy.types.Panel):
    bl_label = "GPUC Part"
    KIND = staticmethod(props.is_part)

    def draw(self, context):
        draw_part(self.layout, context, context.object)
def _block_settings(layout, obj, re4_part, re4_kept) -> None:
    """The part block settings a Part Group holds for its Parts (a Part in none: its own)."""
    p = obj.ree_gpuc_part
    col = _split(layout)
    identity = col.column()
    identity.prop(p, "config")
    identity.prop(p, "part_name")
    identity.prop(p, "use_root_joint")
    sub = col.column()
    sub.active = p.use_root_joint
    if p.armature is not None and p.armature.type == "ARMATURE":
        sub.prop_search(p, "root_joint", p.armature.data, "bones", text="Joint")
    else:
        sub.prop(p, "root_joint", text="Joint")
    layout.label(text="Collision")
    col = _split(layout)
    if not re4_part:                        # RE4 has no CLSP flags: written -1 on export
        _bits(col, p, "clsp_flags_a", "ree_gpuc_part.clsp_flags_a")
        _bits(col, p, "clsp_flags_b", "ree_gpuc_part.clsp_flags_b")
    for name in ("friction", "bounce", "stickiness", "surface_area"):
        if re4_part and name == "surface_area":
            continue
        sub = col.column()
        sub.active = name not in props.UNVERIFIED
        sub.prop(p, name, slider=name in props.SLIDERS)
    for name in ("plane_bits", "sphere_bits", "capsule_bits", "obb_bits"):
        if re4_part and name == "obb_bits":
            continue
        _bits(col, p, name, f"ree_gpuc_part.{name}")
    if re4_part:
        col.prop(p, "re4_value_30")


def _source(obj) -> str:
    """Where the Part comes from, in a few words."""
    if canon.attached(obj):
        return "From bones" if not canon.file_part(obj) else "From the file, on its bones"
    if canon.from_bones(obj):
        return "From bones, edited as a mesh"
    if canon.made_here(obj):
        return "From a mesh"
    if canon.edited(obj):
        return "From the file, edited"
    if canon.editable_part(obj):
        return "From the file"
    if canon.skin_part(obj):
        return "From the file: values and skin only"
    return "From the file: values only"


def draw_part(layout, context, obj) -> None:
    """A Part's state and settings."""
    p = obj.ree_gpuc_part
    for key, icon in (("ree_gpuc_check", "ERROR"), ("ree_gpuc_notice", "INFO")):
        text = obj.get(key)
        if text and text != "ok":
            layout.label(text=text, icon="ERROR" if text.startswith(canon.RESTORED) else icon)
            if key == "ree_gpuc_check":
                _fix(layout, text)
    row = layout.row(align=True)
    row.label(text=_source(obj), icon="BONE_DATA" if canon.attached(obj) else "MESH_DATA")
    if canon.from_bones(obj) and not canon.attached(obj):
        row.operator("ree_gpuc.back_to_bones", text="Back to Bones", icon="LOOP_BACK")
    elif canon.editable_part(obj) and canon.file_part(obj) and not canon.edited(obj):
        from . import reference
        if not props.re4_without_bones(reference.cloth_of(obj)):
            row.operator("ree_gpuc.attach_to_bones", text="Attach to Bones", icon="BONE_DATA")
    if canon.has(obj) and not canon.attached(obj) and "Follow Bones" in str(obj.get("ree_gpuc_check", "")):
        layout.operator("ree_gpuc.follow_bones", icon="BONE_DATA")
    re4_part = props.is_re4_object(obj)
    re4_kept = re4_part and canon.file_part(obj)          # RE4 imported: one Part a Group, its export settings the file's
    group = props.group_of(obj)
    row = layout.row(align=True)
    row.label(text=f"Part Group: {group.name if group else '(none)'}"
                   + (f" ({len(props.group_parts(group))} Parts)" if group else ""), icon="OUTLINER_OB_EMPTY")
    sub = row.row()
    sub.enabled = not re4_kept
    sub.operator("ree_gpuc.move_to_group", text="Move", icon="FORWARD")
    _block_settings(layout, group or obj, re4_part, re4_kept)
    _overall_stiffness(layout, context, obj)
    if not re4_kept:
        header, body = layout.panel("ree_gpuc_part_export", default_closed=True)
        header.label(text="Export Settings")
        if body is not None:
            col = _split(body)
            col.prop(p, "flip_normals")
            col.prop(p, "other_diagonal")
            col.prop(p, "diagonal_bend")
            col.prop(p, "long_bend")


class REE_GPUC_PT_object_group(_ObjectPanel, bpy.types.Panel):
    bl_label = "GPUC Part Group"
    KIND = staticmethod(props.is_group)

    def draw(self, context):
        draw_group(self.layout, context, context.object)


def draw_group(layout, context, obj) -> None:
    """A Part Group's Parts and the settings it holds for them."""
    parts = props.group_parts(obj)
    re4_part = props.is_re4_object(obj)
    re4_kept = re4_part and any(canon.file_part(o) for o in parts)
    layout.label(text=f"One part block: {len(parts)} Parts" if parts else "Empty: not written on export",
                 icon="OUTLINER_OB_EMPTY")
    col = layout.column(align=True)
    for part in parts:
        col.label(text=part.name, icon="MESH_DATA")
    layout.operator("ree_gpuc.new_group", icon="ADD")
    _block_settings(layout, obj, re4_part, re4_kept)


class REE_GPUC_PT_object_collision(_ObjectPanel, bpy.types.Panel):
    bl_label = "GPUC Collision"

    @staticmethod
    def KIND(obj):
        from . import collision
        return collision.root_of(obj) is not None

    def draw(self, context):
        from . import collision
        root = collision.root_of(context.object)
        from . import reference
        c = root.ree_gpuc_capsule
        targets = []
        for end in collision.ends(root):
            con = end.constraints.get("BoneName") if end else None
            targets.append(con.target if con is not None and con.target is not None
                           and con.target.type == "ARMATURE" else None)
        if not collision.bound(root):
            self.layout.label(text="A joint has no bone. Set one, or export keeps the joint from the file",
                              icon="ERROR")
        elif any(reference.is_reference(t) for t in targets):
            self.layout.label(text="A joint is missing from the mesh; placed by the reference skeleton", icon="INFO")
        col = _split(self.layout)
        for arm, (joint, offset, radius) in zip(targets, (("joint_a", "offset_a", "radius_a"),
                                                          ("joint_b", "offset_b", "radius_b"))):
            if arm is not None:
                col.prop_search(c, joint, arm.data, "bones")
            else:
                col.prop(c, joint)
            col.prop(c, offset)
            col.prop(c, radius)
        from . import fileio
        if fileio.PAIR_KEY in root and collision.is_sphere(c):
            col.prop(root, f'["{fileio.PAIR_KEY}"]', text="Second Joint Hash")


class REE_GPUC_PT_object_plane(_ObjectPanel, bpy.types.Panel):
    bl_label = "GPUC Collision Plane"

    @staticmethod
    def KIND(obj):
        from . import collision
        return collision.is_plane(obj)

    def draw(self, context):
        obj = context.object
        pl = obj.ree_gpuc_plane
        con = obj.constraints.get("BoneName")
        arm = con.target if con is not None and con.target is not None and con.target.type == "ARMATURE" else None
        if (con is None or not con.subtarget) and pl.joint_hash and not props.is_re4_object(obj):
            self.layout.label(text="The joint has no bone: written by the file's hash", icon="INFO")
        elif con is None or not con.subtarget:
            self.layout.label(text="The joint has no bone: set one, or the plane is left out of the export",
                              icon="ERROR")
        col = _split(self.layout)
        if arm is not None:
            col.prop_search(pl, "joint", arm.data, "bones")
        else:
            col.prop(pl, "joint")
        col.prop(pl, "normal")
        col.prop(pl, "distance")


class REE_GPUC_PT_object_collider(_ObjectPanel, bpy.types.Panel):
    bl_label = "GPUC Test Collider"
    KIND = staticmethod(props.is_collider)

    def draw(self, context):
        _collider(self.layout, context.object.ree_gpuc_collider)


def _collider(layout, c):
    """Draw a test collider's shape and sizes."""
    col = _split(layout)
    col.prop(c, "kind")
    if c.kind in {"SPHERE", "CAPSULE"}:
        col.prop(c, "radius")
    if c.kind == "CAPSULE":
        col.prop(c, "length")
    elif c.kind == "BOX":
        col.prop(c, "size")
    elif c.kind == "PLANE":
        col.prop(c, "plane_size")


class REE_GPUC_PT_object_force(_ObjectPanel, bpy.types.Panel):
    bl_label = "GPUC Force"
    KIND = staticmethod(props.is_force)

    def draw(self, context):
        from . import sim
        obj = context.object
        f = obj.ree_gpuc_force
        col = _split(self.layout)
        col.prop(f, "enabled")
        sub = col.column()
        sub.active = f.enabled
        for name in (("accel",) if f.kind == "CONSTANT" else ("lo", "hi", "period")):
            sub.prop(f, name)
        sub.label(text=f"Scale x {sim.gain(obj):.3g}")


CLASSES = (REE_GPUC_PT_driven_vertices, REE_GPUC_PT_cloth, REE_GPUC_PT_settings, REE_GPUC_PT_proxy, REE_GPUC_PT_particles,
           REE_GPUC_PT_collision, REE_GPUC_UL_colliders, REE_GPUC_PT_simulate, REE_GPUC_PT_display, REE_GPUC_PT_presets,
           REE_GPUC_PT_uv, REE_GPUC_PT_object_header, REE_GPUC_UL_keys, REE_GPUC_UL_bones, REE_GPUC_PT_object_config,
           REE_GPUC_PT_object_part, REE_GPUC_PT_object_group, REE_GPUC_PT_object_collision, REE_GPUC_PT_object_plane, REE_GPUC_PT_object_collider, REE_GPUC_PT_object_force)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
