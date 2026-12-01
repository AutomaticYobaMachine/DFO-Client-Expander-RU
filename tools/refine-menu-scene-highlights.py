"""Refine the library's flash masks on the 836 × 470 art grid.

Run with an existing scene ZIP and an output directory. Writes revised
highlight assets, the scene manifest and the standalone preview. Requires
NumPy, Pillow and SciPy.
"""

import argparse
from base64 import b64encode
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZipFile

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

PITCH = 2
ROUND_SMOOTHING = {"round": 0.34, "fold": 0.30, "carved": 0.24}
DIRECTIONS = ((1, 0), (0, 1), (1, 1), (1, -1))
CROSS = ndimage.generate_binary_structure(2, 1)
WIDE_CROSS = ndimage.iterate_structure(CROSS, 2)


def ramp(low, high, value):
    u = np.clip((value - low) / (high - low), 0, 1)
    return u * u * (3 - 2 * u)


def pixels(value):
    return np.clip(np.round(value), 0, 255).astype(np.uint8)


def rgb_plate(color):
    data = pixels(color)
    return np.dstack((data, 255 * np.any(data > 0, axis=-1))).astype(np.uint8)


def sample_grid(texture, x, y, width, height):
    """Align the receiver to the same 2 × 2 cells used by the renderer."""
    dx, dy = x % PITCH, y % PITCH
    target = np.zeros((height * PITCH, width * PITCH, 4), dtype=np.float32)
    rows = min(texture.shape[0], target.shape[0] - dy)
    cols = min(texture.shape[1], target.shape[1] - dx)
    target[dy : dy + rows, dx : dx + cols] = texture[:rows, :cols]
    tile = target.reshape(height, PITCH, width, PITCH, 4)
    alpha = tile[..., 3] / 255
    rgb = (tile[..., :3] * alpha[..., None]).sum((1, 3))
    rgb /= np.maximum(0.001, alpha.sum((1, 3)))[..., None]
    return rgb, alpha.mean((1, 3))


def grid_box(entry):
    height, width = (
        int(np.ceil((entry[a] % PITCH + entry[d]) / PITCH))
        for a, d in (("y", "height"), ("x", "width"))
    )
    return height, width


def coords(shape, left=0, top=0):
    y, x = np.indices(shape, dtype=np.float32)
    return x * PITCH + left // PITCH * PITCH + 1, y * PITCH + top // PITCH * PITCH + 1


def art_polygon(shape, outline):
    mask = Image.new("1", shape[::-1])
    points = [((x - 1) / PITCH, (y - 1) / PITCH) for x, y in outline]
    ImageDraw.Draw(mask).polygon(points, fill=1)
    return np.asarray(mask)


def crop_of(mask, pad=0):
    row, col = np.nonzero(mask)
    top, bottom = int(row.min()), int(row.max()) + 1
    left, right = int(col.min()), int(col.max()) + 1
    return np.s_[
        max(0, top - pad) : min(mask.shape[0], bottom + pad),
        max(0, left - pad) : min(mask.shape[1], right + pad),
    ]


def close_small_holes(mask, limit):
    missing = ndimage.binary_fill_holes(mask) & ~mask
    labels, _ = ndimage.label(missing)
    size = np.bincount(labels.ravel())[labels]
    return (labels > 0) & (size <= limit)


def opposing_pixels(mask, directions):
    # A thin facet can be one cell wide. Recover breaks along its tangent
    # without dilating it sideways into the shadow beyond the edge.
    h, w = mask.shape
    field = np.pad(mask, 2)
    result = np.zeros(mask.shape, dtype=np.uint8)
    for dy, dx in directions:
        ahead = field[2 + dy : 2 + dy + h, 2 + dx : 2 + dx + w]
        behind = field[2 - dy : 2 - dy + h, 2 - dx : 2 - dx + w]
        result += ahead & behind
    return result


def surface_directions(area, sharp):
    rows, cols = np.nonzero(area)
    if sharp and len(rows) >= 5:
        values, axes = np.linalg.eigh(np.cov(np.vstack((rows, cols))))
        if values[0] < 4 and values[1] > 6 * (values[0] + 0.1):
            tangent = axes[:, 1]
            return tuple(
                d for d in DIRECTIONS if abs(np.dot(tangent, d)) > 0.66 * np.hypot(*d)
            )
    return DIRECTIONS


def repair_gaps(
    color, allowed, reference, kind, directions=DIRECTIONS, *, visibility_floor=1
):
    """Interpolate small, supported gaps on a single painted receiver."""
    wide = kind in {"round", "fold", "carved"}
    strength = color.max(-1)
    visible = strength >= visibility_floor
    if not visible.any():
        return color.copy()

    neighbours = opposing_pixels(visible, directions)
    closed = ndimage.binary_closing(visible, structure=WIDE_CROSS if wide else CROSS)
    holes = close_small_holes(visible, 16 if wide else 7)
    support = ndimage.convolve(
        visible.astype(np.float32), np.ones((3, 3)), mode="constant"
    )
    bracketed = (neighbours > 0) & (support >= (3 if wide else 2))
    filled = allowed & ~visible & (holes | closed | bracketed)
    # A real black crevice has to be surrounded before it can borrow light.
    filled &= (reference > 2.5) | holes | (neighbours >= 2)

    sigma = 1.0 if wide else 0.77
    weight = ndimage.gaussian_filter(visible.astype(np.float32), sigma, mode="constant")
    nearby = ndimage.gaussian_filter(
        color * visible[..., None], (sigma, sigma, 0), mode="constant"
    )
    nearby /= np.maximum(0.0001, weight[..., None])
    result = color.copy()
    confidence = (0.70 + 0.24 * ramp(2, 7, support)) * (
        0.68 + 0.32 * ramp(2, 24, reference)
    )
    result[filled] = np.maximum(
        result[filled], nearby[filled] * confidence[filled, None]
    )

    # Work in the interior. Pigment and the last lit cell at a silhouette
    # retain their original raster values and corners.
    interior = allowed & visible & (support >= 6) & (closed | (neighbours >= 2))
    strength_gate = ramp(1, 12, strength)
    bias = ROUND_SMOOTHING.get(kind, 0.16) * strength_gate * ramp(5, 9, support)
    valleys = ramp(4, 25, nearby.max(-1) - strength)
    bias += 0.24 * valleys * ramp(6, 9, support)
    result[interior] += ((nearby - color) * bias[..., None])[interior]
    return result


def normalize_surfaces(plates, codes, surfaces, reference, can_change):
    owners = codes[..., 0].copy()
    output = plates.copy()
    claim = np.zeros(owners.shape, dtype=np.float32)
    for surface in surfaces:
        index = surface["index"]
        region = owners == index
        if not region.any():
            continue
        box = crop_of(region, pad=4)
        own = region[box]
        owner = owners[box]
        open_cell = can_change[box] & (owner == 0)
        allowed = can_change[box] & (own | open_cell)
        kind = surface["morphology"]
        directions = surface_directions(own, kind not in ROUND_SMOOTHING)
        original = plates[(slice(None), *box, slice(None))] * own[None, ..., None]
        updated = np.stack(
            [
                repair_gaps(frame, allowed, reference[box], kind, directions)
                for frame in original
            ]
        )
        target = output[(slice(None), *box, slice(None))]
        score = updated[-1].max(-1)
        wins = open_cell & (score > claim[box])
        use = (own & allowed) | wins
        target[:, use] = updated[:, use]
        codes[box][wins, 0] = index
        codes[box][wins, 2] = int(np.median(codes[box][own, 2]))
        claim[box][wins] = score[wins]
    return output


def refine_crest(plates, codes, surfaces, rgb, taper=False):
    h, w = codes.shape[:2]
    shape = (h, w)
    x, y = coords(shape)
    crest = art_polygon(
        shape,
        [
            (304, 670),
            (310, 661),
            (319, 652),
            (330, 647),
            (337, 644),
            (340, 633),
            (346, 628),
            (352, 624),
            (349, 620),
            (352, 616),
            (358, 613),
            (365, 606),
            (372, 606),
            (381, 611),
            (388, 620),
            (393, 630),
            (400, 637),
            (409, 642),
            (420, 649),
            (432, 657),
            (444, 670),
            (450, 679),
            (442, 681),
            (428, 668),
            (413, 660),
            (392, 653),
            (372, 649),
            (349, 650),
            (330, 661),
            (312, 675),
        ],
    )
    # The window shows between the carved crown and the descending right
    # rail. Follow the top edge of the rail in the source raster at each
    # art-grid column so the carving cannot illuminate that recess.
    rail_x = np.arange(389, 450, PITCH)
    rail_y = [
        628,
        630,
        632,
        635,
        646,
        647,
        647,
        648,
        650,
        651,
        653,
        655,
        655,
        655,
        657,
        658,
        660,
        662,
        663,
        664,
        666,
        667,
        669,
        671,
        672,
        674,
        676,
        678,
        680,
        680,
        683,
    ]
    crest = crest & ((x < rail_x[0]) | (y >= np.interp(x, rail_x, rail_y)))
    finial = art_polygon(
        shape,
        [
            (447, 651),
            (452, 646),
            (461, 640),
            (466, 640),
            (472, 644),
            (477, 650),
            (478, 655),
            (474, 660),
            (476, 665),
            (482, 668),
            (486, 672),
            (486, 682),
            (441, 682),
            (441, 674),
            (447, 669),
            (454, 665),
            (456, 661),
            (451, 658),
            (448, 655),
        ],
    )
    full = rgb.max(-1)
    identifiers = {s["id"]: s["index"] for s in surfaces}
    targets = {
        "chair-crest-carving": crest,
        "chair-crest-bevel": crest,
        "chair-right-finial-top": finial,
        "window-sill-top": (x >= 481) & ((x >= 517) | (y >= 667)) & ~finial,
        "window-sill-front-bevel": (x >= 483) & ~finial,
        "sill-small-upper-chip": (x >= 483) & (y >= 667) & ~finial,
    }
    for name, outline in targets.items():
        area = codes[..., 0] == identifiers.get(name, -1)
        spill = area & ~outline
        codes[spill] = 0
        plates[:, spill] = 0
    if taper:
        knob = (
            (codes[..., 0] == identifiers["chair-right-finial-top"])
            & (x > 465)
            & (y < 663)
        )
        gain = (1 - 0.28 * ramp(465, 478, x)) * (0.86 + 0.14 * ramp(8, 41, full))
        plates[:, knob] *= gain[knob, None]
    return crest, finial


def seat_illumination(plates, codes, surfaces, rgb, intensity):
    """Light the rolled cushion and the small wooden arm over it separately."""
    shape = codes.shape[:2]
    x, y = coords(shape)
    r, b = rgb[..., 0], rgb[..., 2]
    seat = art_polygon(
        shape,
        [
            (321, 916),
            (333, 910),
            (351, 905),
            (374, 903),
            (406, 900),
            (438, 900),
            (467, 899),
            (496, 898),
            (524, 897),
            (554, 898),
            (573, 899),
            (568, 906),
            (559, 920),
            (552, 925),
            (524, 924),
            (488, 923),
            (443, 924),
            (404, 925),
            (362, 923),
            (338, 921),
        ],
    )
    arm = art_polygon(
        shape,
        [
            (441, 917),
            (443, 912),
            (447, 908),
            (453, 904),
            (463, 903),
            (467, 905),
            (466, 908),
            (480, 906),
            (491, 908),
            (501, 909),
            (506, 914),
            (505, 918),
            (497, 922),
            (471, 922),
            (453, 919),
            (449, 926),
            (441, 927),
        ],
    )
    top = np.interp(x, [321, 350, 406, 465, 526, 573], [914, 905, 901, 899, 897, 899])
    u = np.clip((y - top) / 18, 0, 1)
    curve = (1 - ramp(0.25, 1, u)) * (0.33 + 0.67 * np.exp(-(((x - 511) / 91) ** 2)))
    material = 0.39 + 0.61 * ramp(12, 72, np.maximum(r, b))
    sheen = (
        ramp(16, 86, b) * np.exp(-(((x - 517) / 49) ** 2)) * (1 - ramp(0.20, 0.69, u))
    )
    cushion = curve * material * 34 * seat * ~arm
    cushion_color = (
        cushion[..., None] * np.array([0.76, 0.64, 0.89])
        + (curve * cushion * 0.0017)[..., None] * rgb
    )
    cushion_color += (30 * sheen * seat * ~arm)[..., None] * np.array([0.63, 0.77, 1.0])

    arm_top = np.interp(
        x, [442, 448, 458, 466, 482, 496, 506], [914, 908, 904, 908, 908, 910, 914]
    )
    roll = (1 - ramp(2, 11, y - arm_top)) * ramp(441, 450, x) * (1 - ramp(498, 507, x))
    rim = roll * (18 + 35 * ramp(7, 45, b) + 38 * ramp(41, 143, b)) * arm
    rim_color = rim[..., None] * np.array([0.67, 0.81, 1.0])
    for name, kind, tone, layer in [
        ("chair-seat-cushion", "fold", 3, cushion_color),
        ("chair-seat-wooden-arm", "round", 6, rim_color),
    ]:
        surface = next((s for s in surfaces if s["id"] == name), None)
        if surface is None:
            index = max(s["index"] for s in surfaces) + 1
            surface = dict(
                id=name,
                group="chair",
                shape="relief",
                morphology=kind,
                sharpSilhouette=True,
                index=index,
            )
            surfaces.append(surface)
        index = surface["index"]
        used = layer.max(-1) > 0.6
        codes[used, 0] = index
        codes[used, 2] = tone
        for frame, power in zip(plates, intensity):
            frame[used] = np.maximum(frame[used], (layer * power)[used])
        surface["silhouetteCells"] = int(
            np.count_nonzero(used & ~ndimage.binary_erosion(used))
        )


def window_raster_glints(rgb, alpha, x, y):
    """Find the cool window edge and the copper glints it picks out in hair."""
    r, g, b = np.moveaxis(rgb, -1, 0)
    last = np.interp(
        y,
        [120, 171, 235, 320, 420, 520, 620, 740, 844, 940],
        [945, 943, 872, 814, 837, 830, 815, 800, 751, 715],
    )
    facing = 1 - ramp(last - 66, last + 10, x)
    cool = ramp(51, 184, b) * ramp(8, 58, b - r)
    silver = ramp(107, 200, np.minimum(r, np.minimum(g, b)))
    copper = ramp(31, 157, r) * ramp(4.5, 33, g) * ramp(16, 95, r - b)
    # A warm glint fades as the strand turns away from the aperture.
    return (
        np.stack((np.maximum(cool, silver), copper), -1)
        * (facing * ramp(0.07, 0.42, alpha))[..., None]
    )


def continuous_glints(field, alpha, rgb):
    visible = alpha > 0.075
    light = np.dstack((field[..., 0], field[..., 1], np.zeros(visible.shape))) * 255
    smooth = repair_gaps(light, visible, rgb.max(-1), "fold", visibility_floor=6)
    return smooth[..., :2] / 255


def highlight_hair(plate, glints, power):
    cold, warm = np.moveaxis(glints, -1, 0)
    true_glint = np.maximum(cold, warm)
    icy = cold[..., None] * np.array([0.66, 0.84, 1.0]) * 160
    satin = warm[..., None] * np.array([1.0, 0.51, 0.55]) * 130
    direct = np.maximum(icy, satin) + 0.17 * np.minimum(icy, satin)
    former = plate * (0.76 + 0.24 * ramp(0.025, 0.48, true_glint))[..., None]
    return np.maximum(former, direct * power)


def window_light_emitters(room, glass, background, shadow, level):
    # Same extraction as the approved bloom pass. Only the source reflections
    # are regenerated, so removed spill cannot leave a halo in its old place.
    tint = np.minimum(255, room + glass + background * shadow)
    brightness = 0.57 * (tint @ np.array([0.22, 0.70, 0.08])) + 0.43 * tint.max(-1)
    local = ndimage.gaussian_filter(brightness, 1.72)
    emission = ramp(14, 86, (room + glass).max(-1))
    peak = ramp(114 - 9 * level, 193 - 6 * level, brightness)
    contrast = ramp(5, 49, brightness - local)
    coverage = pixels(255 * peak * emission * (0.20 + 0.80 * contrast))
    return np.dstack((pixels(tint) * (coverage > 0)[..., None], coverage))


class HighlightAssets:
    def __init__(self, source, output):
        self.source = source
        self.output = output
        self.scene = json.loads(source.read("scene.json"))
        self.lightning = self.scene["lightning"]
        self.frames = self.lightning["frames"]
        self.masks = self.lightning["masks"]
        self.window, _, self.girl = self.scene["layers"]
        self.bounds = (
            self.lightning["artGrid"]["height"],
            self.lightning["artGrid"]["width"],
        )
        self.levels = np.array([f["percent"] for f in self.frames], dtype=float)
        self.intensity = np.interp(
            self.levels, [100, 150, 200, 250, 300], [0.46, 0.71, 0.96, 1.20, 1.43]
        )
        self.embedded = {}

    def read(self, file):
        with Image.open(BytesIO(self.source.read(file))) as image:
            return np.array(image.convert("RGBA"))

    def write(self, name, data, embed=False):
        target = self.output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(data).save(target, optimize=True)
        if embed:
            self.embedded[name] = b64encode(target.read_bytes()).decode("ascii")

    def protection(self, crest, finial, codes):
        h, w = self.bounds
        post = self.lightning["post"]
        file = post["aperture"]
        spec = post["apertureGeometry"]
        aperture = np.zeros((h * PITCH, w * PITCH), dtype=bool)
        x, y, width, height = (spec[k] for k in ("x", "y", "width", "height"))
        aperture[y : y + height, x : x + width] = self.read(file)[..., 3] > 0
        panes = aperture.reshape(h, PITCH, w, PITCH).sum((1, 3)) >= 3
        names = self.masks["room"]["surfaces"]
        sills = np.isin(codes[..., 0], [x["index"] for x in names if "sill" in x["id"]])
        shadow = self.masks["cofferShadow"]
        painted = self.read(shadow["file"])[..., 3]
        sx, sy = shadow["x"] // PITCH, shadow["y"] // PITCH
        protects = panes & (codes[..., 0] == 0)
        # Disallow reconstruction across the background gap around the crest.
        gx, gy = coords(codes.shape[:2])
        guards = (
            (gx >= 403)
            & (gx < 482)
            & (gy >= 638)
            & (gy <= 687)
            & ~crest
            & ~finial
            & ~sills
        )
        protects |= guards
        protects[sy : sy + painted.shape[0], sx : sx + painted.shape[1]] |= (
            painted >= 12
        )
        return ~protects

    def room(self):
        spec = self.masks["room"]
        surfaces = spec["surfaces"]
        codes = self.read(spec["file"])
        baseline = self.read(self.scene["room"]["frames"][0])
        rgb, alpha = sample_grid(baseline, 0, 0, self.bounds[1], self.bounds[0])
        emissions = np.stack(
            [self.read(f["room"])[..., :3] for f in self.frames]
        ).astype(np.float32)
        crest, finial = refine_crest(emissions, codes, surfaces, rgb)
        permitted = self.protection(crest, finial, codes)
        emissions = normalize_surfaces(
            emissions, codes, surfaces, rgb.max(-1), permitted & (alpha > 0.1)
        )
        seat_illumination(emissions, codes, surfaces, rgb, self.intensity)
        # Never let the normalization step reinstate an excluded crest or sill cell.
        refine_crest(emissions, codes, surfaces, rgb, taper=True)
        self.update_receiver_codes(codes, emissions)
        self.write(spec["file"], codes)
        old_groups = {entry["id"]: entry for entry in spec["groups"]}
        for group, info in old_groups.items():
            owned = np.isin(
                codes[..., 0], [s["index"] for s in surfaces if s["group"] == group]
            )
            if not np.any(owned & (emissions[-1].max(-1) >= 0.5)):
                continue
            span = crop_of(owned & (emissions[-1].max(-1) >= 0.5))
            ry, rx = span
            coverage = pixels((emissions[-1].max(-1) * owned)[span])
            rgba = np.zeros((*coverage.shape, 4), dtype=np.uint8)
            rgba[..., 3] = coverage
            self.write(info["file"], rgba)
            info.update(
                x=rx.start * PITCH,
                y=ry.start * PITCH,
                width=coverage.shape[1],
                height=coverage.shape[0],
            )
        for member in surfaces:
            owns = codes[..., 0] == member["index"]
            coverage = [
                int(np.count_nonzero(owns & (light.max(-1) >= 0.5)))
                for light in emissions
            ]
            member.update(core=coverage[0], receiver=int(owns.sum()), coverage=coverage)

        sky = self.read(self.window["sky"])
        x, y = self.window["x"], self.window["y"]
        background = baseline[y : y + sky.shape[0], x : x + sky.shape[1]]
        covered = sky[..., 3] > 0
        background[covered] = sky[covered]
        h, w = self.bounds
        bloom_source = (
            baseline[: h * PITCH, : w * PITCH, :3]
            .reshape(h, PITCH, w, PITCH, 3)
            .mean((1, 3))
        )
        for fraction, frame, light in zip(
            np.linspace(0, 1, len(emissions)), self.frames, emissions
        ):
            color = rgb_plate(light)
            self.write(frame["room"], color, embed=True)
            glass = self.read(frame["glass"])[..., :3].astype(np.float32)
            emitter = window_light_emitters(
                color[..., :3].astype(np.float32),
                glass,
                bloom_source,
                frame["shadow"],
                fraction,
            )
            spec = frame["post"]["emitters"]
            ry, rx = crop_of(emitter[..., 3] > 0)
            spec.update(
                x=rx.start * PITCH,
                y=ry.start * PITCH,
                width=(rx.stop - rx.start) * PITCH,
                height=(ry.stop - ry.start) * PITCH,
            )
            self.write(spec["file"], emitter[ry, rx], embed=True)

    @staticmethod
    def update_receiver_codes(codes, emissions):
        codes[..., 1] = 255 * (emissions[0].max(-1) >= 0.5)
        codes[..., 3] = 255 * (codes[..., 0] > 0)

    def actor(self):
        spec = self.masks["actor"]
        surfaces = spec["surfaces"]
        existing = [
            s
            for s in surfaces
            if s["id"]
            not in {"window-raster-cold-glints", "window-raster-copper-glints"}
        ]
        cold_id = max(s["index"] for s in existing) + 1
        warm_id = cold_id + 1
        surfaces[:] = [
            *existing,
            dict(
                id="window-raster-cold-glints",
                group="hair",
                morphology="fold",
                shape="raster",
                sharpSilhouette=True,
                index=cold_id,
            ),
            dict(
                id="window-raster-copper-glints",
                group="hair",
                morphology="fold",
                shape="raster",
                sharpSilhouette=True,
                index=warm_id,
            ),
        ]
        codes = self.read(spec["file"])
        emissions = np.stack(
            [self.read(f["actor"])[..., :3] for f in self.frames]
        ).astype(np.float32)
        baseline = self.read(self.girl["file"])
        sy, sx = grid_box(self.girl)
        base_rgb, base_alpha = sample_grid(
            baseline, self.girl["x"], self.girl["y"], sx, sy
        )
        x, y = coords((sy, sx), self.girl["x"], self.girl["y"])
        source_glints = window_raster_glints(base_rgb, base_alpha, x, y)
        hair_domain = np.zeros((sy, sx), dtype=np.float32)
        cloak_domain = np.zeros((sy, sx), dtype=bool)
        cloak_codes = np.zeros((sy, sx, 4), dtype=np.uint8)
        cloak_surfaces = [
            surface for surface in existing if surface["group"] == "cloak"
        ]
        rig = self.girl["rig"]
        parts = rig["parts"] + [
            dict(id="front-hair-underlay", **rig["foregroundLocks"]["underlay"])
        ]
        tiles = {x["file"]: x for x in spec["tiles"]}
        for part in parts:
            tile = tiles[part["file"]]
            h, w = tile["height"], tile["width"]
            y0, x0 = tile["y"], tile["x"]
            box = np.s_[y0 : y0 + h, x0 : x0 + w]
            art, alpha = sample_grid(
                self.read(part["file"]), part["x"], part["y"], w, h
            )
            layers = normalize_surfaces(
                emissions[(slice(None), *box, slice(None))],
                codes[box],
                existing,
                art.max(-1),
                alpha > 0.065,
            )
            is_hair = (
                part["id"].startswith("hair-") or part["id"] == "front-hair-underlay"
            )
            is_cloak = part["id"] == "body"
            if is_hair or is_cloak:
                dx = part["x"] // PITCH - self.girl["x"] // PITCH
                dy = part["y"] // PITCH - self.girl["y"] // PITCH
                pose = np.s_[dy : dy + h, dx : dx + w]
            if is_cloak:
                cloak_domain[pose] = alpha > 0.065
                cloak_codes[pose] = codes[box]
            if is_hair:
                px, py = coords((h, w), part["x"], part["y"])
                hair_domain[pose] = np.maximum(hair_domain[pose], alpha)
                local = window_raster_glints(art, alpha, px, py)
                # The neutral composite can give continuity to a split glint.
                # Match its colour first so it cannot bleed onto another strand.
                similarity = 1 - ramp(14, 49, np.max(abs(art - base_rgb[pose]), -1))
                matched = (
                    source_glints[pose]
                    * (similarity * ramp(0.11, 0.38, alpha))[..., None]
                )
                source = continuous_glints(np.maximum(local, matched), alpha, art)
                ident = np.where(source[..., 0] >= source[..., 1], cold_id, warm_id)
                use = source.max(-1) >= 0.012
                codes[box][use, 0] = ident[use]
                codes[box][use, 2] = np.where(ident[use] == cold_id, 6, 7)
                for light, intensity in zip(layers, self.intensity):
                    light[:] = highlight_hair(light, source, intensity)
            emissions[(slice(None), *box, slice(None))] = layers
        self.update_receiver_codes(codes, emissions)
        self.write(spec["file"], codes)

        # The stand can show either the animation rig or the original sprite.
        # Both views use the same glints from the neutral, unmodified raster.
        hair = (hair_domain > 0.10) & (base_alpha > 0.075)
        cloak = cloak_domain & ~hair & (base_alpha > 0.075)
        static_glints = continuous_glints(
            source_glints * hair[..., None], hair_domain, base_rgb
        )
        for frame, emission, strength in zip(self.frames, emissions, self.intensity):
            self.write(frame["actor"], rgb_plate(emission), embed=True)
            original = self.read(frame["originalActor"])
            # Recover the plate's additive term for the same local repair on
            # the original sprite, preserving its original alpha contour.
            shadow = frame["shadow"]
            previous = np.maximum(0, original[..., :3] - baseline[..., :3] * shadow)
            art, _ = sample_grid(
                np.dstack((previous, baseline[..., 3])),
                self.girl["x"],
                self.girl["y"],
                sx,
                sy,
            )
            current = normalize_surfaces(
                art[None], cloak_codes.copy(), cloak_surfaces, base_rgb.max(-1), cloak
            )[0]
            hair_color = repair_gaps(
                art * hair[..., None], hair, base_rgb.max(-1), "fold"
            )
            current[hair] = highlight_hair(hair_color, static_glints, strength)[hair]
            delta = current - art
            ox, oy = self.girl["x"] % PITCH, self.girl["y"] % PITCH
            native = np.repeat(np.repeat(delta, PITCH, 0), PITCH, 1)[
                oy : oy + baseline.shape[0], ox : ox + baseline.shape[1]
            ]
            original[..., :3] = pixels(original[..., :3] + native) * (
                baseline[..., 3:] > 0
            )
            self.write(frame["originalActor"], original, embed=True)

    def preview(self):
        text = self.source.read("preview.html").decode("utf-8")
        manifest = json.dumps(self.scene, indent=2, ensure_ascii=False)
        start = text.index("    const scene = {") + len("    const scene = ")
        end = text.index(
            ";\n    const [windowLayer, painting, girl] = scene.layers;", start
        )
        text = text[:start] + manifest + text[end:]
        seen = set()

        def replace(match):
            indent, name = match.groups()
            if name not in self.embedded:
                return match[0]
            seen.add(name)
            return f'{indent}"{name}": "{self.embedded[name]}"'

        text = re.sub(
            r'^([ \t]*)"([^"\n]+)": "[^"\n]+"', replace, text, flags=re.MULTILINE
        )
        if set(self.embedded) != seen:
            raise ValueError(f"Missing embedded assets: {set(self.embedded) - seen}")
        (self.output / "preview.html").write_text(text, encoding="utf-8")
        (self.output / "scene.json").write_text(manifest + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with ZipFile(args.archive) as source:
        assets = HighlightAssets(source, args.output)
        assets.room()
        assets.actor()
        assets.preview()


if __name__ == "__main__":
    main()
