# RE GPUC Editor

**V1.0.0**

[Change Log](CHANGELOG.md)

This addon allows for creating, editing, importing and exporting RE Engine GPU cloth (.gpuc) files in Blender.

### [Download RE GPUC Editor](https://github.com/Dimcirui/RE-GPUC-Editor/releases/latest)

## Features
 - Generates GPU cloth from bone chains, with extra particles between bones and between chains.
 - Imports existing .gpuc files with their own structure, kept for export; parts that are a grid of bone chains are attached to their bones so they can be regenerated.
 - Particle values can be painted as vertex weights or set exactly on selected particles.
 - Particles can be moved by hand in Edit Mode; the offsets survive rebuilds.
 - Previews an approximate simulation with gravity, wind and draggable colliders.
 - Presets of headers, configs and parts, and stiffness presets of the four link shapes, can be saved and shared.
 - Links can be edited one by one in Edit Mode: their own stiffness, a preset's, removed or added.

## Supported Games
| Game | Edit | Simulation |
|---|---|---|
| **Monster Hunter Wilds** | Full | Best result |
| **Resident Evil Requiem (RE9)** | Full | Basic |
| **Onimusha: Way of the Sword** | Full | Basic |
| **Resident Evil 4** | Full | Basic |
| **Dragon's Dogma 2** | Full | Basic |

The Wilds preview comes closest to the game. The other games' previews are adapted from it and may not look the same as in game.

## Requirements
* [Blender 4.2 or higher](https://www.blender.org/download/) (5.1 recommended)
* [RE Mesh Editor](https://github.com/NSACloud/RE-Mesh-Editor), to import the mesh and armature the cloth belongs to

## Installation
Download `re_gpuc_editor-<version>.zip` from [Releases](https://github.com/Dimcirui/RE-GPUC-Editor/releases).

In Blender, go to Edit > Preferences > Get Extensions, open the drop-down menu in the top right and click "Install from Disk". Select the zip file; the addon is then usable.

To update, uninstall the old version first. Earlier versions were installed as `ree_gpuc_editor`; uninstall that one too, or both will be loaded. Saved presets are kept.

## Usage Guide
**TL;DR Usage Guide**

1. Import the mesh with RE Mesh Editor.
2. In the RE GPUC sidebar tab, press "Create" under GPUC: Collection and pick the game, name and armature.
3. In Pose Mode, select the first bone of each chain and press "Proxy from Parent Bones" under GPUC: Proxy Mesh, or select whole chains and press "Proxy from Selected Bones". Each chain becomes one column of the cloth. Anchor Rows adds pinned rows above the top bones, Anchor Gap apart and skinned as the top row, as the game's files hold the cloth (RE9: one row 5 to 18 mm above the first bones); Hem Rows adds rows past the chains' ends, as far apart as the last rows, so the cloth reaches a hem below the last bones; Side Columns adds columns beside an open part's outer chains the same way. Skin chooses how the particles down a chain are skinned: Bone Heads (a particle on a bone's head is that bone's alone) or Bone Segments (each bone has the particles halfway down it alone and shares the one on its head with the bone above, as RE9's coats are skinned); Attach to Bones takes the one nearer its file's skin. Chains of different lengths are cut to the shortest with "Cut to the shortest chain"; otherwise the bones line up by height, so a chain may begin lower, end higher or have more bones than its neighbours, and the faces above or below a shorter chain are left out. A Part attached from a game file keeps the file's own number of particles between each two bones until Sub Rows or Sub Cols is changed. Project onto Mesh (in the same dialog, and in Regenerate) moves the particles from the lines between the bones onto the mid-surface of the cloth mesh skinned to those bones (between the outside and its lining), as rest offsets: the Part still regenerates, and Reset returns it to the bones. Faces skinned to other bones, such as buckles or the body, are passed over, and particles that find no surface nearby, or land far from their neighbours, take their neighbours' offsets.
4. Set particle values under GPUC: Particles & Constraints, one row per value: the brush paints it as vertex weights, and in Edit Mode the tick sets the value typed below on the selected particles. Weights 0 to 1 map to the Part's Mapping Range.
5. Configure the file, Header, Configs and Parts under GPUC: Settings (one tab each; the Object properties tab has the same panels), and colliders in the Object properties tab, or apply presets.
6. (Optional) Preview under GPUC: Preview Simulation > Simulate.
7. Export the mesh with the RE Mesh Editor, then export the cloth with "Export" under GPUC: Collection. The export checks the cloth against the exported `.mesh`: the one in Mesh File, else beside the `.gpuc` the `.mesh` named as the `.gpuc`, then as the Mesh Collection, then the same-name `.mesh` in a folder below or elsewhere in the same `natives` tree (RE4 keeps it apart from the `.gpuc`), then the one other `.mesh` beside it with the cloth's skeleton; a `.mesh` dropped into the file browser names the `.gpuc` and is the one checked; one named otherwise gives the `.gpuc` its name. The export says when the `.mesh` is another game's than the one exported for. Without one it is refused; Force Export exports anyway, the driven joints' indices then taken from the scene's weights. An imported cloth exported As Imported needs no `.mesh`.

RE9, Onimusha and DD2 cloth is tied to its `.mesh` by the mesh's path, as the prefab names it, case included: the game takes the cloth for that mesh only. A new cloth takes the path of the exported `.mesh` under `natives/STM` (in that folder's case) and its size, and the export names the path it used. Header > Mesh Path sets the path yourself; an imported file's is filled in when it can be found from the file's own path. To move a cloth to a renamed mesh, set Mesh Path and export.

After you move bones in Edit Mode, the affected Parts rebuild when you leave it. "Check" reports problems with every Part of the active cloth.

<details>
  <summary>Import modes</summary>

* **New Cloth** (default): a new GPUC collection with the file's particles, faces, links, skinning and values, and the file kept for export. You can edit the values, and the particles and faces themselves (see Editing a Part as a mesh). With no edits, the export is byte for byte the original file. A Wilds, RE9 or Onimusha file can also be exported for the other two (the whole file is then written again from the Parts); an RE4 file only for RE4.
  * **Attach to Bones** (on by default, needs a Mesh Collection) then attaches each part to its bones, as the button of that name does (see Editing a Part as a mesh), so it is regenerated when they move and its density can change. Attaching is optional: a part that no grid of bone chains reproduces stays as in the file, imports, edits and exports as such, and an info message says why; cloths this editor made from bones always attach. **Force Attach** attaches a part even when its grid changes it, its particles, links or skin then no longer the file's, and lists the changes. Onimusha files that drive vertices are instead made again from the bones, their Drive settings taken from the file.
* **Update Existing**: applies the file's values to an existing GPUC collection.

The export writes the particles in the armature's current pose, as RE Mesh Editor writes the mesh (its vertices posed, its bones at rest), so a cloth exported with its mesh in a pose still fits it; the driven joints stay bound at rest. Put the armature in its rest pose (or Rest Position) to export at rest. An imported cloth in a pose is written again from its Parts; one that cannot be, and RE4, keeps its file's rest positions, and the export says so.

Any Wilds, RE9 or Onimusha cloth can be converted between those three games by choosing the game in the export dialog. A particle skinned to more bones than the game takes (RE9 8, Wilds and Onimusha 6) keeps the heaviest, and the export says how many.

</details>

<details>
  <summary>Driving mesh vertices (experimental)</summary>

By default the cloth moves the bones its Parts are made from. With Drive set to Mesh Vertices in the Header, it moves the mesh's vertices near it directly, in every LOD (RE4: LOD0), as some Onimusha and RE4 files do. It is experimental for Wilds and RE9.

The vertices are those of the exported `.mesh`, so export the mesh first, and the `.gpuc` again after every mesh export. Which of them the cloth drives is an export setting (Header > Export Settings, Vertex Selection); the file keeps only the result:

* **By Cloth Bones** (the default when the cloth's particles are skinned to bones other than the body's): the `.mesh`'s vertices with a weight on one of those bones. A leg under a skirt, weighted to the leg alone, is not driven however near it lies. Limit by Distance also leaves out the vertices farther than Drive Distance from the cloth. The export says how many driven vertices lie far from the cloth, and in which submeshes, so that stray weights on the cloth's bones show.
* **By Distance**: the `.mesh`'s vertices within Drive Distance of the cloth's rest surface. Quick, but it takes everything that close, such as a body layer under the cloth. The `.mesh` comes from Mesh File, else the same-name `.mesh` beside the `.gpuc`.
* **Reference Mesh**: the vertices you pick. "Import Reference Mesh" imports the exported `.mesh` as it is (every LOD, groups not merged) and checks every vertex is the file's, in its order. In its Edit Mode, the GPUC: Driven Vertices panel adds the selected vertices to its `GPUC_Drive` vertex group, removes them or selects the driven ones; "Select Near the Cloth" selects by distance as a start, and "LOD0 to Later LODs" gives the later LODs LOD0's choice. The export checks the cloth against that `.mesh` (Mesh File must be blank or the same) and refuses when the reference no longer matches it. After exporting the mesh again, import the reference again: the picked vertices carry over (vertex for vertex where a submesh is unchanged, else by place) and the export says how many found no place.

Triangles per Vertex (Export Settings) sets how many nearby cloth triangles each driven vertex follows, the nearest weighted most.

Onimusha files that drive vertices import with Drive set to Mesh Vertices and its values from the file, and their Parts can be edited like any other's. An untouched export keeps the file's bindings; once the file is written again from its Parts (an edited Part, a new one, a change of Drive), the vertices are bound again from the exported .mesh, so export the mesh first or give its path in Mesh File. With Attach to Bones they are made again from the bones, Drive and its values set from the file.

</details>

<details>
  <summary>Moving particles</summary>

Select a generated Part and press Tab to enter Edit Mode. Move particles with `G`, axis constraints or proportional editing; valid positions are saved when you leave Edit Mode.

* Offsets are stored in the armature's rest space. They are kept when the cloth rebuilds after bone heads move, and interpolated over the grid when the density changes.
* Vertex count, connectivity and UVs are protected: deleting or merging vertices or changing UVs is undone when you leave Edit Mode. To change them, use Edit as Mesh (see Editing a Part as a mesh).
* "Reset Selected" / "Reset All" return particles to the positions generated from the bones.
* A file exported with offsets attaches to its bones again, its offsets kept.
* Imported Parts: see below.

</details>

<details>
  <summary>Editing a Part as a mesh</summary>

A Part imported from a file (not attached to bones), made from bones and turned with Edit as Mesh, or made from any mesh with Use Mesh as Proxy or Generate Proxy over Mesh (GPUC: Proxy Mesh), is a mesh of quads and triangles: each vertex is a particle, and its links come from the faces, as the game's own cloth is made. In Edit Mode you can move particles, subdivide, cut loops, extrude, delete or fill faces, and cut slits. Its skin is in one vertex group per bone, which you can paint. The changes are taken when you go back to Object Mode.

* Faces must have 3 or 4 corners, every particle must be on a face, and every particle needs a skin weight; otherwise the edit is undone, with the reason in the Part panel.
* New particles take their values and skin from their vertex groups, which Blender fills in as you edit. New links take their shape's overall stiffness.
* The Part deforms by its armature, so it follows the pose and Blender's Normalize and Auto Normalize change only the bone groups, never the value groups. "Normalize Skin" (GPUC: Particles & Constraints) gives each particle at most the game's number of bones (6, RE9 8), summing to 1, as the export writes them; locked groups keep their weights, and in Weight Paint with a selection mask only the selected particles change.
* Once a Part is edited, the export writes the whole file again from the Parts instead of patching the original. The driven joints stay where the file binds them, or at their bones' rest when the bones moved (also without an edit); a joint whose particles were removed, or whose bone now skins new particles, is driven by the particles skinned to its bone most.
* Each face holds its triangles' tangent flags as the attributes `gpuc_tangent_flags_a` (its first triangle) and `gpuc_tangent_flags_b` (a quad's second). Read them in the Spreadsheet and set them with Mesh > Set Attribute in Edit Mode, in an edit that changes no faces. Bits 0–2 flip the tangent at a corner and bit 3 takes no tangent from the UVs; they change how driven joints turn about the cloth's normal, not how the cloth moves. New triangles get bit 3 where their UVs span no area, else 0.
* The file's Parts cannot be removed, and Update Existing is refused, once a Part is edited.
* An imported cloth (RE4: imported with its Mesh Collection) also takes new Parts made from bones, as is or edited as a mesh. The export then writes the whole file again, the file's particles first. A new Part on bones the file already drives exports As Imported; one on other bones needs Joint Indices From Mesh, and those bones are driven as in a cloth made from bones.
* A file that holds interpolations and restrictions (Onimusha ch001_00_01) keeps its particles and faces, since writing it again from its Parts would lose them; its skin weights can be painted, and the export writes them into the file, adding any new skin bone to the file's list. A part whose links differ from the ones its faces give (links of its own, or ones it leaves out) is editable: those links stay as they are between their two particles until one is deleted. Its triangles pair into quads by their links, also where two quads fold over one diagonal (Onimusha's capes). An edge may have more than two faces, such as a flap on a sheet.
* Anchors: a cloth imported with a Mesh Collection remembers where each particle sits on the mesh (Fit to Mesh, Project onto Mesh, Use Mesh as Proxy and Anchor to Mesh remember it too). When the mesh later moves under the particles (sculpted, imported again with the same faces), Check and the export say how many and how far, and Refit to Mesh (GPUC: Proxy Mesh > Fit to Mesh) moves each particle by its mesh's move, an edit made to the particle kept. A particle edited by hand does not count as the mesh moving. When the mesh has other faces, Check says so; Anchor to Mesh then remembers the places anew, or Fit to Mesh moves the particles from a copy of the old mesh.
* Fit to Mesh (General Tools) moves the active cloth's particles from the mesh they sit on to another mesh: the same mesh sculpted, or converted for another character or game. Meshes pair by material name. Each particle keeps its place on the mesh and its distance from it, so the cloth fits the new shape as it fitted the old: on the same triangles when the two meshes have the same faces (RE Mesh Editor keeps them when it exports again), else at the same UV (both need a UV map). A particle whose mesh finds no pair goes as the paired meshes and the bones around it moved (a displacement field through them); particles more than 10 cm from the mesh go with their skin bones when the cloth changes armature, and otherwise stay where they are. The notice says how many went each way. Use Its Armature also puts the cloth on the target's armature (its Parts' skin, header and collisions), its bones found by name. Game sets the header's game to the target mesh's; the header's values stay as they are. A Part made from bones keeps following its bones. An imported cloth's driven joints whose bones moved off where its file binds them (over 1 mm) are bound again at their bones' rest on export, and the export says how many.
* Use Mesh as Proxy makes a Part of the active cloth from the active mesh, which is left as it is: its vertices become the particles at their rest place (its Armature modifiers are left out, its other modifiers applied), its faces give the links, its UV map the tangents, its weights to the armature's bones the skin (the heaviest up to the game's number of bones). Give it a UV map and a bone weight on every vertex first, for example with a Data Transfer modifier from the body mesh. Its Simulation weight starts from how much of each particle's skin is off the body's bones (spine, limbs, neck), by the Header's Drive at that moment: with Mesh Vertices, that share, so the cloth hangs freer the less the body holds it; with Joints, 0 for particles skinned to the body alone and 1 for the others, since the mesh's weights already blend the joints' move. Paint it further as needed.
* **Generate Proxy over Mesh** makes one low-poly Part from one or more meshes. In Edit Mode, select faces across the meshes. Only those faces contribute. If no faces are selected anywhere, all faces contribute. In Object Mode, selecting several meshes uses them in full. A single mesh keeps its last face selection.
  * **Fit Each Island** is off by default. Leave it off to fit one grid across several meshes, such as a skirt and its lining. Turn it on to fit a separate grid to each connected set of faces within the same Part. Faces that share a vertex stay together. Faces on different objects always count as separate islands. Auto chooses the shape for each island independently.
  * It lays a grid of quads, Edge apart (5 cm, as the game's proxies), on a cylinder round the vertical axis for skirts and coats, or round the arm for sleeves held out level (a ring unless the faces leave an opening), or on a plane for capes and panels (Shape: Auto picks by how flat the faces are). Axis sets the cylinder's direction by hand; Along Cloth suits sleeves in an A pose. Surface chooses where each particle sits: Outside on the outermost layer (a smooth outside over an uneven inside), Middle halfway between it and a lining within 3 cm (the default), or Inside on the innermost layer. Each takes the mesh's weights where it sits. Cells over an opening are left out, and the edges reach a little past the faces. The result is a Part like Use Mesh as Proxy's, Simulation weight included, which you can edit as a mesh.
* Driven Bones (GPUC: Settings > File) chooses which bones the cloth's particles drive, for the whole file: Skin Bones, every bone its Parts are skinned to but the body's (spine, limbs, neck and their helper bones), or only the Listed ones. A bone's joint is driven by every particle skinned to it, in any Part. Each listed bone shows its index on the armature (? when it names none). List the bones selected on the armature with +, or the bones Skin Bones drives at once to edit them. A listed bone that skins no particle is not driven, and the export says so. An imported cloth's own joints are listed below it and kept as they are. A scene saved when each Part had its own Driven Bones gives the cloth Skin Bones if every Part had it, else the bones they drove.
* A Part that does not follow a bone grid (imported, made from a mesh, or edited as a mesh) still follows its bones by its skin: when its skin bones' rest changes (the armature leaves Edit Mode), its particles move as the armature carries them. Check says when bones moved and the particles did not follow (for example in a file opened again), and Follow Bones (Part settings) moves them. Imported RE4 cloths have no armature to follow.
* Attach to Bones (Part panel of an editable imported Part, and the import option of that name) makes it follow its bones: found as a grid of bone chains, it is regenerated when they move and its density can change, while it stays its file's Part (its driven joints keep the file's binds). The grid is found from the Part's quads, whatever order its particles are stored in, with its slits and the faces it leaves out, and its bones are found by the particles on their heads, so many game files attach (for example RE9 skirts, dresses and coats, and many Wilds files). While the Part keeps its file's density it also keeps the file's skin and the way the file splits each quad. It is refused, the Part left as it is, when no such grid makes the same particles and links. Once attached, the export writes the whole file again.
* Shape (GPUC: Proxy Mesh, a Part that follows its bones, in Edit Mode): Cut Slit cuts the grid down the selected particles' column, from below the top one selected to the bottom, so each side moves on its own; the particles there are doubled, and a bend link holds the slit's top, as the game's files have. Remove Faces leaves the selected faces out, for a shape that is not a rectangle; particles no face uses go. Restore Shape closes every slit and brings every face back. The shape carries over a change of density.
* Edit as Mesh writes a Part made from bones as its export would: its faces, skin, links and tails, so it exports as before. It no longer follows its bones; its welds keep their pairs. Regenerate from Bones (GPUC: Proxy Mesh) lays it out from its bones again and loses the edits.

</details>

<details>
  <summary>Part Groups</summary>

A cloth is Header > Config > Part Group > Part. A Part Group is one part block of the .gpuc: it holds the block's settings (Config, Name, Root Joint, CLSP flags, friction, bounce, stickiness, surface area and the collision bits), and every Part in it is written into that block, so its Parts share them. They can be changed on the Group or on any of its Parts. Every Part is in a Part Group; a new Part gets one of its own.

* Move Parts into another Group with Move (Part panel, next to its Part Group), or by dragging them under it in the Outliner: they take its settings. A Part dragged under a Config gets a Group of its own.
* New Part Group (Part Group panel) adds an empty Group with the same settings. An empty Group is not written, so several Groups with other settings can be kept and Parts moved between them to compare.
* A game file's part made of several pieces of cloth (two sleeves, a kimono's sleeves and body) imports as one Part per piece in one Part Group; with Attach to Bones each piece attaches on its own. A part linked to another part (welded) stays one Part.
* An imported cloth exports as its file while each file part's Parts stay in a Group of their own; moving Parts between Groups writes the file again.
* RE4 writes each Part as a block of its own; the Parts of a Group share its settings.

</details>

<details>
  <summary>Link stiffness and editing links</summary>

Each link has a stiffness of its own, or takes its shape's overall stiffness (Vertical, Ring, Shear, Bend). The links of an imported file keep the file's stiffness as their own, so changing the overall stiffness leaves the file's values as they are.

* Overall Stiffness Settings (Part panel): each shape's overall stiffness, and how many of its links have their own. Apply to All gives every link of the shape the overall stiffness. A stiffness preset applies to the overall stiffness (Apply), or the Part's overall stiffness is saved as one (+).
* Links (GPUC: Particles & Constraints, a Part in Edit Mode): the links between the selected particles are the ones the tools change, of the shapes ticked there. They are drawn thicker; Selected Links Draw Through Objects (Display > Links) draws them in front of every mesh.
  * Set Stiffness gives them a stiffness of their own; Follow Overall makes them take the overall stiffness again; a stiffness preset gives each its shape's stiffness of the preset; + saves a preset from the first selected link of each shape.
  * Remove Links removes them; Add Link Between Two adds a link of a shape between two selected particles. The Part is then written again from the Parts on export. On a Part that follows its bone grid, links removed or added and the links' own stiffness last while its grid stays the same, also when its bones move; changing its density, shape, Other Diagonal, Diagonal Bend or Long Diagonal Bend gives the new grid's links again, and the Part panel says so. On a Part edited as a mesh, Diagonal Bend gives every quad diagonal its bend link or none, and Remove Links and Add Link change single diagonals; an imported Part keeps its file's bend links diagonal by diagonal. Long Diagonal Bend adds a bend link across two quads that meet at a corner, along their diagonals (two cells across), as RE4's files have; the import and Attach to Bones find it.
  * Undo and redo in Edit Mode take the link edits back and forth. After particles were added or removed, leave Edit Mode once before editing links.
* Stiffness presets hold all four shapes and are shared by every game; the built-in ones come from game files.

</details>

<details>
  <summary>Presets</summary>

The GPUC: Presets panel (Copy and Paste at its foot) saves Header, Config and Part values as JSON presets, and applies them to selected objects of the same kind (with undo).

* Presets are saved per game and apply only to objects of that game.
* A Part preset holds the physics values, not the link stiffness (see stiffness presets) or per-particle values.
* Object references, bone bindings, root joints, particle offsets, skinning and topology are not saved.
* "Open Preset Folder" opens the folder, so the JSON files can be shared directly.

</details>

<details>
  <summary>RE4</summary>

**New cloth.** Create a cloth with the game RE4 and make Parts from bones as for the other games. The export writes a whole RE4 file: the particles are skinned by the exported `.mesh`'s weighted bones, so a matching `.mesh` is needed (or Force Export, which takes the scene's weights). Drive Mesh Vertices drives LOD0's vertices, as RE4's own files do.

* Each Part's particle values (Simulation weight, Collision radius, Inverse mass, Max distance, Backstop radius), link settings, friction, bounce, stickiness and collision masks, the Configs' RE4 values and the Header's Max Velocity are written.
* The Config values, the Header's Collision Iterations and Solver Iterations and the Part's Long Range Attachment Stretchiness are named by what they may do; their effects are unknown. Simulation Strength or Blend Weight at 0 leaves the mesh unmoved. Fields RE4 does not have (CLSP flags, curves, OBB) are hidden.
* Capsules, spheres and planes are written as colliders, each joint by its bone's name. A plane (Collision From Bones with Plane) is endless, through its joint facing its Normal (+Y by default). The preview simulation only approximates the game's: it reads the six Config values by the names above.

**Imported files** need no Mesh Collection. Imported with the RE4 mesh's collection (from RE Mesh Editor), the skin names its bones and the Parts follow the armature; without it, the skin bones are places in the mesh's bone list (#0, #1, ...) and the shape cannot be posed.

* You can edit the same values as above, paint the skin and edit the particles and faces in Edit Mode. Unedited, the file is written back as it is; edited, it is written again from its Parts, keeping its names, Configs, colliders and driven joints.
* A file that drives mesh vertices is bound again from its `.mesh` (Mesh File, or the `.mesh` beside it); Vertex Selection As Imported keeps the vertices it drives.
* With its Mesh Collection, it takes new Parts (from bones, or Use Mesh as Proxy), written after the file's with the bones they skin driven; the skin goes by the `.mesh`'s weighted bones, as for a new cloth. Attach to Bones attaches the Parts that are grids of bones (with Long Diagonal Bend, as RE4 makes them); many of RE4's own are not: free-form meshes, or diagonals that mix bend links.
* With its Mesh Collection, its colliders import as objects (capsules, spheres, planes) to edit, add or remove. Part names, root joints and Configs (renamed, added, removed) can be changed with or without it; a change writes the file again from the Parts.
* Export with RE4 selected and Joint Indices set to As Imported.

</details>

### When something fails

A failed export, import or tool whose message needs more explanation names its problem in the report, for example `[NothingDriven]`, and shows a window that says what it means and how to fix it. A Part's problem in Check is shown in the Part panel with the first step of its fix.

## License and use

RE GPUC Editor is released under the [GPL-3.0-or-later](LICENSE). `data/skeletons.json` is generated from Monster Hunter Wilds `.fbxskel` files and holds only bone names, name hashes, parent links and rest poses, used to place colliders on body bones.

RE GPUC Editor is meant for modding and research in single-player games. It does not support cheating, interfering with anti-cheat or online services, or distributing copyrighted game files. You are responsible for following the law and each game's terms. None of this changes the rights the GPL grants.

RE GPUC Editor is an independent project and is not affiliated with or endorsed by Capcom. All trademarks are the property of their respective owners.

## Credits
- [NSACloud](https://github.com/NSACloud) - RE Mesh Editor and RE Chain Editor, whose layout and naming this addon follows
- [lxchhh3](https://github.com/lxchhh3) - GPUC format research and the dynamics model behind the preview simulation
- [XenonBaruku](https://github.com/XenonBaruku) - [MHWs-Research-Templates](https://github.com/XenonBaruku/MHWs-Research-Templates), the original GPUC reference
- [ShiyumeMeguri](https://github.com/ShiyumeMeguri) - [RuriClothPhysics](https://github.com/ShiyumeMeguri/RuriClothPhysics), the approach behind the preview simulation and the reference for its forces and colliders
