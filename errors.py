"""Named problems, as RE Mesh Editor names its export errors: each with what it means and how to fix it. A message
is named by the first entry whose pattern it matches (``explain``); the message itself still says the particulars
(which Part, which bone, which file). ``show`` puts one in a popup beside the report."""
import re
import textwrap

import bpy

# (name, title, patterns, what it means, how to fix it)
TABLE = [
    ("MeshNotReadable", "The .mesh cannot be read",
     [r"RE Mesh Editor is not enabled", r"(?<!preset) cannot be read", r"could not import", r"has no skeleton",
      r"weighted-bone table is invalid", r"belong to no submesh"],
     "Reading a .mesh needs RE Mesh Editor, and the file must be one it reads.",
     "Enable RE Mesh Editor in the add-on preferences, and check that the file is the exported .mesh of this "
     "character."),
    ("NoDrivenVertices", "No mesh vertex to drive",
     [r"lies within .* of the cloth", r"holds no vertex", r"no LOD0 vertex is driven", r"has no vertex in"],
     "No vertex of the mesh is near enough to the cloth, or none is picked on the reference mesh.",
     "Raise Drive Distance in the Header, or pick the driven vertices on the reference mesh in Edit Mode."),
    ("NothingDriven", "No bone is driven",
     [r"no bone is driven"],
     "No Part drives a bone that has weights in the mesh, so nothing in game would move. Skin Bones "
     "never drives body bones.",
     "Skin the Parts to the cloth's own bones, or list the bones a Part drives (Driven Bones in the Part panel), "
     "and give those bones weights in the mesh."),
    ("TooManySkinBones", "Too many skin bones",
     [r"bones skin the cloth's particles, and .* take", r"more than 8 skin bones"],
     "The game indexes only so many skin bones in one cloth (RE9 256) or one particle (RE4 8).",
     "Skin the Parts to fewer bones: Normalize Skin in the Part panel keeps the heaviest, or split the cloth."),
    ("SkinBoneMissing", "A skin bone is missing",
     [r"skin bone .* is not in the armature", r"skin bones are gone", r"skinning names bone",
      r"skin names bones the armature lacks"],
     "A Part is skinned to a bone the armature does not have (renamed, deleted, or another character's mesh).",
     "Pick the mesh collection the cloth belongs to, rename the bone back, or paint the particles to other bones."),
    ("PartOffItsBones", "A Part no longer fits its bones",
     [r"\(regenerate it( first)?\)", r"moved off the rest heads"],
     "The bones a Part was made from moved since it was laid out.",
     "Regenerate the Part (Regenerate Particles From Part), or move the bones back."),
    ("ClothIncomplete", "The cloth is incomplete",
     [r"the cloth has no header", r"the cloth has no Parts", r"has no Config of this cloth",
      r"the cloth has no armature", r" has no particles$"],
     "A cloth needs its Header on its armature, a Config, and Parts with particles under it.",
     "Create the cloth with Create in General Tools and make its Parts from bones or a mesh, or import a .gpuc."),
    ("FileStructureKept", "The file's structure must stay",
     [r"keeps its file's structure as it is", r"keeps a file's structure in a cloth", r"of its file's .* Parts",
      r"are not its file's", r"were edited: import the file", r"not the same structure",
      r"import it again", r"import the original file again", r"import again"],
     "An imported cloth that cannot be written again from its Parts exports by patching its file, and the file's "
     "Parts and particles must be the ones it holds.",
     "Import the file again as a new cloth, or undo the change."),
    ("RE4Limits", "RE4 keeps its file",
     [r"RE4 cannot", r"RE4 has no"],
     "An imported RE4 cloth is written onto its file, which keeps its Parts, Configs, welds and objects' places; "
     "RE4 files also lack some particle values other games have.",
     "Change only what the panels show for RE4, or make a new RE4 cloth from bones."),
    ("BadGeometry", "Degenerate particles",
     [r"degenerate rest triangle", r"cannot construct rest", r"non-finite", r"merge or move those particles"],
     "Some triangles have no area, or particles sit on one another, so their normals cannot be made.",
     "Move or merge the particles named (Edit Mode, Merge by Distance), or undo the edit."),
    ("PickMeshCollection", "Pick the mesh collection",
     [r"pick the mesh collection", r"pick the mesh this", r"no mesh collection"],
     "The cloth is checked against the character's armature and weights, which come with its RE Mesh Editor "
     "collection.",
     "Import the character's .mesh with RE Mesh Editor, and pick its collection in Mesh Collection."),
    ("NotReadableGpuc", "The .gpuc cannot be taken",
     [r"Kernel Flags lack", r"particles are not all together", r"can be imported", r"^Cannot read "],
     "The file is no cloth the editor reads: another format, or a layout it does not know.",
     "Check that it is a .gpuc of a supported game (Wilds, RE9, Onimusha, DD2, RE4)."),
    ("NotACloth", "The mesh is no cloth",
     [r"more than 4 corners", r"has no UV map", r"particles are on no face", r"two faces share all",
      r"has no skin weights", r"no weight to a bone", r"has no faces"],
     "A Part's mesh needs faces of 3 or 4 corners, a UV map, every vertex on a face and weighted to a bone.",
     "Fix the mesh as the message says (split n-gons, unwrap it, delete loose vertices, give the vertices weights,"
     " for example with a Data Transfer modifier from the body mesh), then try again."),
    ("NotABoneGrid", "No grid of bone chains",
     [r"lie on no lattice", r"lie on no rows-by-columns grid", r"bones down a column", r"a bone sits on two",
      r"its bone grid would change it", r"links are not the ones"],
     "Attach to Bones needs the Part to be a grid whose particles sit on its bones; this one is not.",
     "Keep it as it is (it still edits, follows its bones and fits to a mesh), or use Force Attach to take the "
     "changed grid."),
    ("NoMeshPairs", "No mesh pairs",
     [r"pairs with one in"],
     "Fit to Mesh pairs the meshes of the two collections by their material names (after \"__\"), and found none.",
     "Pick the collections of the same character's meshes, or rename the target's meshes to the source's material "
     "names; with Use Its Armature on and another armature, the particles go by its bones alone."),
    ("NoMeshToProject", "No mesh to project onto",
     [r"no mesh skinned to its bones"],
     "Project onto Mesh takes the faces of the armature's mesh collection skinned to the Part's bones, and there "
     "are none.",
     "Import the character's .mesh with RE Mesh Editor, with the cloth on its armature, and check that the cloth "
     "mesh is weighted to these bones."),
    ("SkinBoneNotWritten", "A skin bone cannot be written into the file",
     [r"its skin bone .* is no bone of", r"skin bones, no room for", r"is not one of its file's",
      r"outside the mesh's bone list"],
     "A Part whose particles and faces stay its file's writes its painted skin into the file, which names each "
     "skin bone by its place in the mesh's skeleton.",
     "Paint the weights on bones of the cloth's armature (the mesh's skeleton), or move them to fewer bones."),
    ("ChainsInvalid", "The bones make no chains",
     [r"a column must not branch", r"at least two chains", r"at least two bones"],
     "Create Part takes chains of bones, one column each, from their first bones down.",
     "Select only the first bone of each chain (or whole chains with Selected Bones), at least two chains of "
     "two bones, none branching."),
]


def explain(message: str):
    """The entry that names ``message``: (name, title, what, fix), else None."""
    for name, title, patterns, what, fix in TABLE:
        if any(re.search(p, message, re.IGNORECASE) for p in patterns):
            return name, title, what, fix
    return None


def show(message: str, title: str = "") -> str:
    """Pop the named problem of ``message`` up beside the report (not in background Blender); return its name, ""
    when it has none."""
    found = explain(message)
    if found is None:
        return ""
    name, heading, what, fix = found
    popup([message, "", what, "", "How to fix:", fix], f"{title or heading} ({name})")
    return name


def popup(texts, title: str) -> None:
    """Pop ``texts`` (paragraphs) up with an error icon (not in background Blender, nor without a window)."""
    if bpy.app.background or bpy.context.window_manager is None:
        return

    def draw(menu, _context):
        col = menu.layout.column(align=True)
        for text in texts:
            for line in textwrap.wrap(text, 90) or [""]:
                col.label(text=line)
    try:
        bpy.context.window_manager.popup_menu(draw, title=title, icon="ERROR")
    except RuntimeError:                               # no window to show it in
        pass
