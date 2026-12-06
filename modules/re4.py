"""Read RE4 .gpuc.221108868 files at fixed offsets after validating them, and patch fixed-size values in place.

Maintenance constraints:
- Disk Config fields are named by offset: the GPU's ConfigInfo is a different structure, so its names do not apply.
- Export never relocates sections or reinterprets unknown bytes; ``patch`` and ``File.build`` keep every offset.
"""
import collections
import math
import struct

import numpy as np

EXT = ".221108868"
PARTICLE = 100
COUNTS = {4: "particles", 8: "triangles", 12: "links", 16: "edges",
          20: "triangle_groups", 24: "link_groups", 28: "edge_groups",
          32: "parts", 36: "batch_infos", 40: "configs", 44: "outputs"}
PARTICLE_VALUES = {"sim_weight": 0, "radius": 4, "inverse_mass": 8,
                   "max_distance": 12, "backstop_radius": 16}
CONFIG = {**{f"re4_value_{o:02x}": (o, "f") for o in range(0x24, 0x3C, 4)},
          "re4_flags_20": (0x20, "i"), "re4_flags_3c": (0x3C, "i")}
PART = {"clsp_flags_a": (0x10, "i"), "clsp_flags_b": (0x14, "i"),
        "friction": (0x24, "f"), "bounce": (0x28, "f"), "stickiness": (0x2C, "f"),
        "re4_value_30": (0x30, "f"),
        "plane_bits": (0x34, "i"), "sphere_bits": (0x38, "i"), "capsule_bits": (0x3C, "i")}


def matches(raw):
    if len(raw) < 0x124 or raw[:4] != b"GCLO":
        return False
    return (struct.unpack_from("<I", raw, 0x30)[0] == 0x120
            and all(not o or 0x120 <= o < len(raw) for o in struct.unpack_from("<18Q", raw, 0x90)))


class File:
    def __init__(self, raw):
        if not matches(raw):
            raise ValueError("not a supported RE4 GPUC layout")
        self.raw = bytes(raw)
        self.header = bytearray(raw[:0x90])
        self.offsets = struct.unpack_from("<18Q", raw, 0x90)
        self.c = {n: struct.unpack_from("<I", raw, o)[0] for o, n in COUNTS.items()}
        for slot, count, stride in [(0, "particles", 100), (1, "triangles", 8),
                                    (2, "links", 16), (3, "edges", 4),
                                    (4, "triangle_groups", 4), (5, "link_groups", 4),
                                    (6, "edge_groups", 4), (7, "parts", 64),
                                    (8, "batch_infos", 80), (9, "configs", 64), (15, "links", 4)]:
            self.span(self.offsets[slot], self.c[count] * stride)
        if not self.c["parts"] or not self.c["configs"]:
            raise ValueError("RE4 file has no Parts or Configs")
        for slot, key in ((7, "parts"), (9, "configs")):
            for i in range(self.c[key]):
                self.name_at(self.offsets[slot] + 64 * i)
        self.flags = struct.unpack_from("<I", raw, 0x6C)[0]
        if self.flags not in (0, 4):
            raise ValueError(f"unsupported RE4 output layout flags 0x{self.flags:X}")
        self.span(self.offsets[10], self.c["outputs"] * (452 if self.flags & 4 else 328))
        for slot, key, total in ((4, "triangle_groups", "triangles"),
                                 (5, "link_groups", "links"), (6, "edge_groups", "edges")):
            if sum(struct.unpack_from(f"<{self.c[key]}I", raw, self.offsets[slot])) != self.c[total]:
                raise ValueError(f"RE4 {key} do not sum to {total}")

    def span(self, at, size):
        if at < 0x120 or size < 0 or at + size > len(self.raw):
            raise ValueError(f"RE4 span {at:#x}+{size:#x} outside file")

    def name_at(self, at):
        ptr = struct.unpack_from("<Q", self.raw, at)[0]
        if not ptr:
            return ""
        self.span(ptr, 2)
        end = ptr
        while end + 2 <= len(self.raw) and self.raw[end:end + 2] != b"\0\0":
            end += 2
        if end + 2 > len(self.raw):
            raise ValueError("unterminated RE4 name")
        return self.raw[ptr:end].decode("utf-16-le")

    def get(self, at, fmt="f"):
        return struct.unpack_from("<" + fmt, self.raw, at)[0]

    def build(self):
        return bytes(self.header) + self.raw[0x90:]

    def parameters(self):
        from . import gpuc_params as gp
        f = self.geometry()
        configs = [{k: self.get(self.offsets[9] + i * 64 + o, fmt) for k, (o, fmt) in CONFIG.items()}
                   for i in range(self.c["configs"])]
        parts = []
        for i in range(self.c["parts"]):
            at = self.offsets[7] + i * 64
            p = {k: self.get(at + o, fmt) for k, (o, fmt) in PART.items()}
            p.update(part_name=self.name_at(at), config=self.get(at + 12, "I"),
                     use_root_joint=bool(self.get(at + 24, "Q")), root_hash=self.get(at + 32, "I"),
                     root_name=self.name_at(at + 24))
            if p["config"] >= len(configs):
                raise ValueError("RE4 Part Config index outside Config table")
            parts.append(p)
        tails = []
        for i in range(len(parts)):
            seen = collections.defaultdict(collections.Counter)
            for a, b, typ, tail in f["links"]:
                if f["part_of"][a] != i or f["part_of"][b] != i:
                    continue
                shape = {1: "shear", 2: "bend"}.get(typ)
                if typ == 0:
                    from .gpuc_build import direction
                    shape = {"vert": "vertical", "horiz": "ring"}.get(direction(f["pos"][a], f["pos"][b]))
                if shape:
                    seen[shape][tail] += 1
            tails.append({s: gp.tail_values(c.most_common(1)[0][0]) for s, c in seen.items()})
        return {"ext": EXT, "header": {"max_velocity": self.get(0x54)}, "configs": configs,
                "parts": parts, "tails": tails,
                "values": [{k: float(np.median(v[f["part_of"] == i])) if (f["part_of"] == i).any() else None
                            for k, v in f["values"].items()} for i in range(len(parts))]}

    def geometry(self):
        n, nt, nl = (self.c[k] for k in ("particles", "triangles", "links"))
        p = np.frombuffer(self.raw, np.uint8, n * 100, self.offsets[0]).reshape(n, 100)
        def column(at, kind="<f4"):
            return p[:, at:at + 4].copy().view(kind).ravel()
        pos = p[:, 64:76].copy().view("<f4")
        part = column(32, "<u4").astype(np.int64)
        if not np.isfinite(pos).all() or (part >= self.c["parts"]).any():
            raise ValueError("invalid RE4 particle positions or Part indices")
        tri = np.frombuffer(self.raw, "<u2", nt * 4, self.offsets[1]).reshape(nt, 4)[:, :3].astype(np.int64)
        types = np.frombuffer(self.raw, "<u4", nl, self.offsets[15])
        links = []
        for k in range(nl):
            at = self.offsets[2] + k * 16
            a, b = struct.unpack_from("<HH", self.raw, at)
            links.append((a, b, int(types[k]), self.raw[at + 8:at + 16]))
        if (tri >= n).any() or any(max(a, b) >= n or t > 2 for a, b, t, _ in links):
            raise ValueError("invalid RE4 topology indices or link types")
        q = column(76, "<u4")
        normal = np.column_stack([(q >> s & 1023) / 1023 * 2 - 1 for s in (0, 10, 20)])
        # skin indices are places in the mesh's boneRemapList, as are the driven joints
        skin_w = p[:, 0x5C:0x64].astype(np.int64)
        skin = np.where(skin_w > 0, p[:, 0x54:0x5C].astype(np.int64), -1)
        joints, vertex = [], None
        O = self.c["outputs"]
        if self.flags & 4:
            rec = np.frombuffer(self.raw, np.uint8, O * 452, self.offsets[10]).reshape(O, 452)
            for r in rec:
                slots = [struct.unpack_from("<If", r, 4 + 56 * k) for k in range(8)]
                joints.append({"palette": int(struct.unpack_from("<I", r, 0)[0]),
                               "drivers": [(int(cp), float(w)) for cp, w in slots if cp != 0xFFFFFFFF]})
        elif O:
            rec = np.frombuffer(self.raw, np.uint8, O * 328, self.offsets[10]).reshape(O, 328)
            index = rec[:, 0:4].copy().view("<u4")[:, 0].astype(np.int64)
            used = rec[:, 8:].copy().view("<u4").reshape(O, 16, 5)[:, :, 0] != 0xFFFFFFFF
            vertex = (index, int(used.sum(1).max(initial=1)))   # driven LOD0 vertices, slots used
        values = {k: column(o) for k, o in PARTICLE_VALUES.items()}
        values.update({k: np.zeros(n, np.float32) for k in ("space_limit_lower", "space_limit_upper", "backstop_offset")})
        # the file has no UVs: each Part gets its own selection grid
        uv = np.zeros((n, 2), float)
        for i in range(self.c["parts"]):
            sel = np.flatnonzero(part == i)
            width = max(2, int(math.ceil(math.sqrt(len(sel)))))
            seq = np.arange(len(sel))
            uv[sel, 0] = (seq % width) / (width - 1)
            uv[sel, 1] = (seq // width) / max(1, int(math.ceil(len(sel) / width)) - 1)
        return {"game": EXT, "count": n, "pos": pos.astype(float), "part_of": part,
                "normal": normal, "skin": skin, "skin_w": skin_w.astype(float), "tris": tri,
                "tri_uv": uv[tri], "tri_flags": np.zeros(nt, np.int64),
                "links": links, "joints": joints, "caps": [], "frames": None,
                "flags": self.flags, "vertex": vertex, "values": values}

    def records(self):
        """What a file written again from its Parts keeps of this one: each Part's and Config's name, root and
        64-byte record, the colliders (joint A, joint B or None, payload), the header's unnamed values and each
        particle's section 14 row."""
        def table(slot, key):
            return [(self.name_at(self.offsets[slot] + 64 * i), self.raw[self.offsets[slot] + 64 * i:
                                                                         self.offsets[slot] + 64 * (i + 1)])
                    for i in range(self.c[key])]
        def name_or_none(at):
            return self.name_at(at) if struct.unpack_from("<Q", self.raw, at)[0] else None
        parts = [{"name": name, "root": name_or_none(self.offsets[7] + 64 * i + 0x18), "record": rec}
                 for i, (name, rec) in enumerate(table(7, "parts"))]
        configs = [{"name": name, "record": rec} for name, rec in table(9, "configs")]
        n_pl, n_sp = self.get(0x3C, "H"), self.get(0x3E, "H")
        colliders = {}
        for slot, count, size in ((11, n_pl, 48), (12, n_sp, 48), (13, self.get(0x40, "I"), 64)):
            at = self.offsets[slot]
            colliders[slot] = [(name_or_none(at + size * k), name_or_none(at + size * k + 8),
                                self.raw[at + size * k + 0x20:at + size * (k + 1)]) for k in range(count)]
        P = self.c["particles"]
        s14 = self.raw[self.offsets[14]:self.offsets[14] + 24 * P] if self.offsets[14] else b""
        header = {"h34": self.get(0x34, "I"), "h38": self.get(0x38, "I"), "h44": self.get(0x44, "I"),
                  "h58_hi": self.get(0x5A, "H"), "h60": self.get(0x60, "I"), "remap_len": self.get(0x58, "H")}
        return {"parts": parts, "configs": configs, "colliders": colliders, "header": header,
                "s14": [s14[24 * i:24 * (i + 1)] for i in range(P)] if len(s14) == 24 * P else None}


def patch(raw, header=None, configs=None, parts=None, particles=None, link_tails=None, skins=None):
    """Return raw with the given fixed-size values, link tails and particle skins (8 remap places, 8 weights in
    255ths) rewritten; ValueError for anything else."""
    f = File(raw)
    out = bytearray(raw)
    def write(at, fmt, value):
        if fmt == "f" and not math.isfinite(float(value)):
            raise ValueError("RE4 edited values must be finite")
        struct.pack_into("<" + fmt, out, at, value)
    for name, value in (header or {}).items():
        if name != "max_velocity":
            raise ValueError(f"RE4 header field is not editable: {name}")
        write(0x54, "f", value)
    for records, fields, slot, key in ((configs, CONFIG, 9, "configs"), (parts, PART, 7, "parts")):
        if records is None:
            continue
        if len(records) != f.c[key]:
            raise ValueError(f"RE4 cannot change {key} count")
        for i, values in enumerate(records):
            for name, value in values.items():
                if name not in fields:
                    raise ValueError(f"RE4 field is not editable: {name}")
                off, fmt = fields[name]
                write(f.offsets[slot] + i * 64 + off, fmt, value)
    for i, values in (particles or {}).items():
        if not 0 <= i < f.c["particles"]:
            raise ValueError("RE4 particle index outside file")
        for name, value in values.items():
            if name not in PARTICLE_VALUES:
                raise ValueError(f"RE4 particle field is not present: {name}")
            write(f.offsets[0] + i * 100 + PARTICLE_VALUES[name], "f", value)
    for i, tail in (link_tails or {}).items():
        if not 0 <= i < f.c["links"] or len(tail) != 8:
            raise ValueError("invalid RE4 link edit")
        at = f.offsets[2] + i * 16 + 8
        out[at:at + 8] = tail
    for i, (idx, w) in (skins or {}).items():
        if not 0 <= i < f.c["particles"] or len(idx) != 8 or len(w) != 8 or sum(w) != 255 or not all(
                0 <= x < 256 for x in (*idx, *w)):
            raise ValueError("invalid RE4 skin edit")
        at = f.offsets[0] + i * 100
        out[at + 0x54:at + 0x64] = bytes(idx) + bytes(w)
    return bytes(out)
