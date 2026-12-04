"""Modern multi-color EDC key tag designed for Bambu Lab P1S + AMS (0.4 mm nozzle).

Front (top):   [Call icon] +358413257156   (no divider line, no spaces)
Back (bottom): CALL IF FOUND               (no divider line; mirrored across X-axis
                                            so rolling tag in hand keeps hole on left)

Outputs:
  - keyring_bambu.3mf  (native Bambu Studio project with 2 copies on plate & synced colors)
  - 1_Body_WHITE.stl, 2_Text_BLACK.stl, 3_Accent_GREEN.stl
  - preview_bambu.png
"""
import json
import os
import zipfile
import xml.etree.ElementTree as ET
from functools import reduce
import manifold3d
import numpy as np
import trimesh
from shapely.geometry import Polygon, box, Point
from shapely import affinity
from matplotlib.textpath import TextPath
from matplotlib.font_manager import FontProperties

OUT = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_3MF = r"C:\Users\acer\.gemini\antigravity\brain\4d687f36-4455-49d9-9469-bec3ec67ee81\.user_uploaded\media_1796380249230_44688974.3mf"

# ---- Dimensions (mm), exact multiples of 0.20 mm layer height ----
L, W, T = 75.0, 27.5, 3.2      # 16 layers @ 0.20 mm
R = 10.5                        # modern squircle-capsule corner radius
CHAMFER = 0.6                   # 45-deg bevel top & bottom
INLAY = 0.6                     # 3 layers top + 3 layers bottom (10 middle layers = 0 AMS swaps!)

HOLE_D = 5.2
HOLE_X = -L / 2 + 9.8           # -27.7 mm from center

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\bahnschrift.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
]
FONT = next(f for f in FONT_CANDIDATES if os.path.exists(f))

ICON_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\SegoeIcons.ttf",
    r"C:\Windows\Fonts\segmdl2.ttf",
]
ICON_FONT = next((f for f in ICON_FONT_CANDIDATES if os.path.exists(f)), None)


def centered_rounded_rect(l, w, r, res=48):
    hw, hh = l / 2 - r, w / 2 - r
    return box(-hw, -hh, hw, hh).buffer(r, resolution=res)


def text_poly(s, cx, cy, max_w, max_h, mirror_y=False, extra_bold=0.0):
    fp = FontProperties(fname=FONT, weight="bold")
    tp = TextPath((0, 0), s, size=10, prop=fp)
    rings = tp.to_polygons()
    polys = [Polygon(r).buffer(0) for r in rings if len(r) > 2]
    solids, holes = [], []
    for i, p in enumerate(polys):
        pt = p.representative_point()
        depth = sum(
            1 for j, q in enumerate(polys)
            if j != i and q.contains(pt) and q.area > p.area
        )
        (holes if depth % 2 else solids).append(p)
    g = reduce(lambda a, b: a.union(b), solids)
    if holes:
        g = g.difference(reduce(lambda a, b: a.union(b), holes))
    g = g.buffer(0.03).buffer(-0.03)
    minx, miny, maxx, maxy = g.bounds
    k = min(max_w / (maxx - minx), max_h / (maxy - miny))
    g = affinity.scale(g, k, k, origin=(0, 0))
    if extra_bold > 0:
        g = g.buffer(extra_bold, resolution=16)
    minx, miny, maxx, maxy = g.bounds
    g = affinity.translate(g, cx - (minx + maxx) / 2, cy - (miny + maxy) / 2)
    if mirror_y:
        g = affinity.scale(g, 1, -1, origin=(cx, cy))
    return g


def phone_icon_poly(cx, cy, target_h=7.2):
    tp = TextPath((0, 0), "\ue717", size=10, prop=FontProperties(fname=ICON_FONT))
    polys = [Polygon(p).buffer(0) for p in tp.to_polygons() if len(p) > 2]
    g = max(polys, key=lambda p: p.area).buffer(0.05).buffer(-0.05)
    minx, miny, maxx, maxy = g.bounds
    k = target_h / (maxy - miny)
    g = affinity.scale(g, k, k, origin=(0, 0))
    minx, miny, maxx, maxy = g.bounds
    return affinity.translate(g, cx - (minx + maxx) / 2, cy - (miny + maxy) / 2)


def extrude(geom, h, z0=0.0):
    if geom.is_empty:
        return trimesh.Trimesh()
    geoms = geom.geoms if hasattr(geom, "geoms") else [geom]
    parts = []
    for g in geoms:
        if g.area < 1e-4:
            continue
        m = trimesh.creation.extrude_polygon(g, h)
        m.apply_translation([0, 0, z0])
        parts.append(m)
    return trimesh.util.concatenate(parts)


def make_chamfered_blank(l, w, t, r, c):
    outer_2d = centered_rounded_rect(l, w, r, res=64)
    inner_2d = centered_rounded_rect(l - 2 * c, w - 2 * c, r - c, res=64)
    c_out = np.array(outer_2d.exterior.coords[:-1])
    c_in = np.array(inner_2d.exterior.coords[:-1])
    pts = np.vstack([
        np.column_stack([c_in, np.zeros(len(c_in))]),
        np.column_stack([c_out, np.full(len(c_out), c)]),
        np.column_stack([c_out, np.full(len(c_out), t - c)]),
        np.column_stack([c_in, np.full(len(c_in), t)]),
    ])
    m = manifold3d.Manifold.hull_points(pts).to_mesh()
    return trimesh.Trimesh(vertices=m.vert_properties[:, :3], faces=m.tri_verts)


# ---- 2D Face Artwork (NO vertical line after round key holder on either side) ----
hole_pt = Point(HOLE_X, 0.0)
hole_cut = hole_pt.buffer(HOLE_D / 2, resolution=64)

border_outer = centered_rounded_rect(L - 4.0, W - 4.0, R - 2.0, res=64)
border_inner = centered_rounded_rect(L - 6.1, W - 6.1, R - 3.05, res=64)
border_frame = border_outer.difference(border_inner)

# Round green collar around key-ring hole ONLY (vertical divider removed!)
collar = hole_pt.buffer(HOLE_D / 2 + 1.65, resolution=64).difference(
    hole_pt.buffer(HOLE_D / 2 + 0.25, resolution=64)
)

# Front: black collar + black phone call icon + "+358413257156"
PHONE_CX = HOLE_X + HOLE_D / 2 + 6.6
phone_icon = phone_icon_poly(PHONE_CX, 0.0, target_h=7.8)

FTX0 = PHONE_CX + 4.5
FTX1 = L / 2 - 5.8
FTCX = (FTX0 + FTX1) / 2

front_num = text_poly("+358413257156", FTCX, 0.0, FTX1 - FTX0, 7.4, mirror_y=False)

# Back (upright reading layout first, then mirrored as one group across y=0):
#   Top:    CALL IF FOUND (smaller, lighter presence)
#   Bottom: Soita, jos löydät sen.
BTX0 = HOLE_X + HOLE_D / 2 + 3.8
BTX1 = L / 2 - 5.5
BTCX = (BTX0 + BTX1) / 2
BW = BTX1 - BTX0

back_en = text_poly("CALL IF FOUND", BTCX, 3.5, BW - 10.0, 4.0, mirror_y=False)
back_fi = text_poly("Soita, jos löydät sen.", BTCX, -3.4, BW - 2.2, 5.4, mirror_y=False, extra_bold=0.0)

back_reading_group = back_en.union(back_fi)
back_msg = affinity.scale(back_reading_group, 1, -1, origin=(0.0, 0.0))

min_feat = min(
    min(g.bounds[2] - g.bounds[0], g.bounds[3] - g.bounds[1])
    for g in (back_fi.geoms if hasattr(back_fi, "geoms") else [back_fi])
)
print(f"smallest Finnish dot/punctuation size: {min_feat:.2f} mm")

front_black_2d = border_frame.union(collar).union(phone_icon).union(front_num)
back_black_2d = border_frame.union(collar).union(back_msg)

# ---- 3D Solid Partition (pure 2-color: White body + Black details) ----
blank = make_chamfered_blank(L, W, T, R, CHAMFER)
hole_cyl = extrude(hole_cut, T + 2.0, z0=-1.0)
full_tag = trimesh.boolean.difference([blank, hole_cyl], engine="manifold")

black_raw = trimesh.boolean.union([
    extrude(front_black_2d, INLAY, T - INLAY),
    extrude(back_black_2d, INLAY, 0.0),
], engine="manifold")

text_mesh = trimesh.boolean.intersection([full_tag, black_raw], engine="manifold")
body_mesh = trimesh.boolean.difference([full_tag, text_mesh], engine="manifold")

for fname, m in [
    ("1_Body_WHITE.stl", body_mesh),
    ("2_Text_BLACK.stl", text_mesh),
]:
    m.export(os.path.join(OUT, fname))


def build_native_bambu_3mf(out_path, template_path, parts_info):
    """Inject updated meshes into the user's synced Bambu Studio .3mf (preserving 2 copies & AMS setup)."""
    centered_parts = []
    for pid, name, mesh, extruder_num, uuid_1, uuid_2 in parts_info:
        mn, mx = mesh.bounds
        ctr = (mn + mx) / 2.0
        mc = mesh.copy()
        mc.apply_translation(-ctr)
        centered_parts.append((pid, name, mc, ctr, extruder_num, uuid_1, uuid_2))

    # 1. Build 3D/Objects/object_1.model
    obj_blocks = []
    for idx, (pid, name, mc, ctr, ext, u1, u2) in enumerate(centered_parts):
        uid = f"0001000{idx}-81cb-4c03-9d28-80fed5dfa1dc"
        vs = "\n".join(f'     <vertex x="{v[0]:.6f}" y="{v[1]:.6f}" z="{v[2]:.6f}"/>' for v in mc.vertices)
        ts = "\n".join(f'     <triangle v1="{f[0]}" v2="{f[1]}" v3="{f[2]}"/>' for f in mc.faces)
        obj_blocks.append(
            f'  <object id="{pid}" p:UUID="{uid}" type="model">\n'
            f'   <mesh>\n'
            f'    <vertices>\n{vs}\n    </vertices>\n'
            f'    <triangles>\n{ts}\n    </triangles>\n'
            f'   </mesh>\n'
            f'  </object>'
        )
    object_1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
        'requiredextensions="p">\n'
        ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
        ' <resources>\n' + "\n".join(obj_blocks) + '\n </resources>\n'
        ' <build/>\n'
        '</model>\n'
    )

    # 2. Build 3D/3dmodel.model (2 copies of Keyring_Tag on plate)
    def comp_lines(prefix):
        out = []
        for idx, (pid, name, mc, ctr, ext, u1, u2) in enumerate(centered_parts):
            out.append(
                f'    <component p:path="/3D/Objects/object_1.model" objectid="{pid}" '
                f'p:UUID="{prefix}000{idx}-b206-40ff-9872-83e8017abed1" '
                f'transform="1 0 0 0 1 0 0 0 1 {ctr[0]:.7f} {ctr[1]:.7f} {ctr[2]:.7f}"/>'
            )
        return "\n".join(out)

    root_model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
        'requiredextensions="p">\n'
        ' <metadata name="Application">BambuStudio-02.09.02.62</metadata>\n'
        ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
        ' <metadata name="CreationDate">2026-12-04</metadata>\n'
        ' <metadata name="ModificationDate">2026-12-04</metadata>\n'
        ' <resources>\n'
        '  <object id="4" p:UUID="00000001-61cb-4c03-9d28-80fed5dfa1dc" type="model">\n'
        '   <components>\n' + comp_lines("0001") + '\n   </components>\n'
        '  </object>\n'
        '  <object id="5" p:UUID="00000002-71cb-4c03-9d28-80fed5dfa1dc" type="model">\n'
        '   <components>\n' + comp_lines("0002") + '\n   </components>\n'
        '  </object>\n'
        ' </resources>\n'
        ' <build p:UUID="2c7c17d8-22b5-4d84-8835-1976022ea369">\n'
        '  <item objectid="4" p:UUID="00000004-b1ec-4553-aec9-835e5b724bb4" transform="1 0 0 0 1 0 0 0 1 128 128 0" printable="1"/>\n'
        '  <item objectid="5" p:UUID="00000005-b1ec-4553-aec9-835e5b724bb4" transform="1 0 0 0 1 0 0 0 1 128 88 0" printable="1"/>\n'
        ' </build>\n'
        '</model>\n'
    )

    # 3. Build Metadata/model_settings.config
    total_faces = sum(len(mc.faces) for _, _, mc, _, _, _, _ in centered_parts)

    def obj_cfg_block(obj_id, use_second_uuid=False):
        p_lines = []
        for vid, (pid, name, mc, ctr, ext, u1, u2) in enumerate(centered_parts):
            uid = u2 if use_second_uuid else u1
            p_lines.append(
                f'    <part id="{pid}" subtype="normal_part" uuid="{uid}">\n'
                f'      <metadata key="name" value="{name}"/>\n'
                f'      <metadata key="matrix" value="1 0 0 {ctr[0]:.10f} 0 1 0 {ctr[1]:.10f} 0 0 1 {ctr[2]:.10f} 0 0 0 1"/>\n'
                f'      <metadata key="source_file" value="keyring_bambu.3mf"/>\n'
                f'      <metadata key="source_object_id" value="0"/>\n'
                f'      <metadata key="source_volume_id" value="{vid}"/>\n'
                f'      <metadata key="source_offset_x" value="{ctr[0]:.10f}"/>\n'
                f'      <metadata key="source_offset_y" value="{ctr[1]:.10f}"/>\n'
                f'      <metadata key="source_offset_z" value="{ctr[2]:.10f}"/>\n'
                f'      <metadata key="extruder" value="{ext}"/>\n'
                f'      <mesh_stat face_count="{len(mc.faces)}" edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>\n'
                f'    </part>'
            )
        return (
            f'  <object id="{obj_id}">\n'
            f'    <metadata key="name" value="Keyring_Tag"/>\n'
            f'    <metadata key="extruder" value="1"/>\n'
            f'    <metadata face_count="{total_faces}"/>\n'
            + "\n".join(p_lines) + "\n  </object>"
        )

    asm_vols_4 = "\n".join(
        f'   <assemble_item object_id="4" volume_id="{vid}" transform="1 0 0 0 1 0 0 0 1 {ctr[0]:.10f} {ctr[1]:.10f} {ctr[2]:.10f}" />'
        for vid, (_, _, _, ctr, _, _, _) in enumerate(centered_parts)
    )
    asm_vols_5 = "\n".join(
        f'   <assemble_item object_id="5" volume_id="{vid}" transform="1 0 0 0 1 0 0 0 1 {ctr[0]:.10f} {ctr[1]:.10f} {ctr[2]:.10f}" />'
        for vid, (_, _, _, ctr, _, _, _) in enumerate(centered_parts)
    )

    model_settings_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<config>\n'
        + obj_cfg_block(4, False) + "\n"
        + obj_cfg_block(5, True) + "\n"
        '  <plate>\n'
        '    <metadata key="plater_id" value="1"/>\n'
        '    <metadata key="plater_name" value=""/>\n'
        '    <metadata key="locked" value="false"/>\n'
        '    <metadata key="filament_map_mode" value="Auto For Flush"/>\n'
        '    <metadata key="filament_maps" value="1 1 1 1"/>\n'
        '    <metadata key="filament_volume_maps" value="0 0 0 0"/>\n'
        '    <model_instance>\n'
        '      <metadata key="object_id" value="4"/>\n'
        '      <metadata key="instance_id" value="0"/>\n'
        '      <metadata key="identify_id" value="107"/>\n'
        '    </model_instance>\n'
        '    <model_instance>\n'
        '      <metadata key="object_id" value="5"/>\n'
        '      <metadata key="instance_id" value="0"/>\n'
        '      <metadata key="identify_id" value="186"/>\n'
        '    </model_instance>\n'
        '  </plate>\n'
        '  <assemble>\n'
        '   <assemble_item object_id="4" instance_id="0" transform="1 0 0 0 1 0 0 0 1 128 128 0" offset="0 0 0" />\n'
        + asm_vols_4 + "\n"
        '   <assemble_item object_id="5" instance_id="0" transform="1 0 0 0 1 0 0 0 1 128 88 0" offset="0 0 0" />\n'
        + asm_vols_5 + "\n"
        '  </assemble>\n'
        '</config>\n'
    )

    with zipfile.ZipFile(template_path, "r") as zin, zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            fn = item.filename
            if fn in ("3D/Objects/object_1.model", "3D/3dmodel.model", "Metadata/model_settings.config"):
                continue
            if fn.startswith("Metadata/plate_") and fn.endswith(".png") or fn in ("Metadata/top_1.png", "Metadata/pick_1.png"):
                continue
            data = zin.read(fn)
            if fn == "Metadata/project_settings.config":
                ps = json.loads(data.decode("utf-8"))
                # Show Slot 1 as Green, Slot 2 as Black, Slot 3 as White so preview looks true immediately!
                ps["filament_colour"] = ["#161616", "#161616", "#FFFFFF", "#FFFFFF"]
                ps["wall_generator"] = "arachne"
                data = json.dumps(ps, indent=4).encode("utf-8")
            zout.writestr(fn, data)
        zout.writestr("3D/Objects/object_1.model", object_1_xml)
        zout.writestr("3D/3dmodel.model", root_model_xml)
        zout.writestr("Metadata/model_settings.config", model_settings_xml)


build_native_bambu_3mf(
    os.path.join(OUT, "keyring_bambu.3mf"),
    TEMPLATE_3MF,
    [
        (1, "1_Body_WHITE", body_mesh, 3, "e50bf707-7c61-4c3d-bdbe-14f8a9486446", "99bc0eb8-1400-4017-830c-53a27a7d16ed"),
        (2, "2_Text_BLACK", text_mesh, 2, "4741c934-183e-4963-9f10-920f9dadc6bb", "0d909f83-e3fc-4179-a416-8068922641e8"),
    ],
)

print("font:", FONT)
print(
    "volumes (cm3) -> body: %.2f, black: %.2f"
    % (body_mesh.volume / 1000, text_mesh.volume / 1000)
)
print(
    "watertight ->",
    body_mesh.is_watertight,
    text_mesh.is_watertight,
)

# ---- High-res Front & Back Preview ----
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import PathPatch
from matplotlib.path import Path as MPath


def draw_poly(ax, geom, fc, ec="none", lw=0.0, alpha=1.0):
    if geom.is_empty:
        return
    geoms = geom.geoms if hasattr(geom, "geoms") else [geom]
    for g in geoms:
        verts, codes = [], []
        for ringc in [g.exterior] + list(g.interiors):
            c = list(ringc.coords)
            verts += c
            codes += [MPath.MOVETO] + [MPath.LINETO] * (len(c) - 2) + [MPath.CLOSEPOLY]
        ax.add_patch(PathPatch(MPath(verts, codes), fc=fc, ec=ec, lw=lw, alpha=alpha))


outer_tag_2d = centered_rounded_rect(L, W, R, res=64).difference(hole_cut)
flat_face_2d = centered_rounded_rect(L - 2 * CHAMFER, W - 2 * CHAMFER, R - CHAMFER, res=64).difference(hole_cut)

BG = "#1e2028"
CHAMFER_SHADE = "#e4e7ec"
WHITE = "#ffffff"
BLACK = "#18181b"
GREEN = "#22c55e"

fig, axs = plt.subplots(2, 1, figsize=(7.6, 5.6), facecolor=BG)
views = [
    (axs[0], front_black_2d, "FRONT  (Top face — +358413257156)", False),
    (axs[1], back_black_2d, "BACK  (Textured PEI face — flipped in hand)", True),
]
for ax, blk, title, flip_x_axis in views:
    o_outer = affinity.scale(outer_tag_2d, 1, -1, origin=(0, 0)) if flip_x_axis else outer_tag_2d
    o_flat = affinity.scale(flat_face_2d, 1, -1, origin=(0, 0)) if flip_x_axis else flat_face_2d
    b_g = affinity.scale(blk, 1, -1, origin=(0, 0)) if flip_x_axis else blk

    draw_poly(ax, affinity.translate(o_outer, 0.7, -0.9), "#0b0c10", alpha=0.55)
    draw_poly(ax, o_outer, CHAMFER_SHADE, ec="#cbd5e1", lw=0.6)
    draw_poly(ax, o_flat, WHITE)
    draw_poly(ax, b_g, BLACK)

    ax.set_xlim(-L / 2 - 4, L / 2 + 4)
    ax.set_ylim(-W / 2 - 3.5, W / 2 + 3.5)
    ax.set_aspect("equal")
    ax.axis("off")
    ax.set_title(title, fontsize=11.5, fontweight="bold", color="#f8fafc", pad=6)

plt.tight_layout(pad=1.2)
plt.savefig(os.path.join(OUT, "preview_bambu.png"), dpi=150, facecolor=BG)
print("done")
