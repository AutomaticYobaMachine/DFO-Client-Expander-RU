"""Bake the library's five window-light volumes in scene coordinates.

Requires Pillow, NumPy and SciPy. Pass the extracted menu-scene directory.
Updates the ray plates, scene.json and the self-contained preview.html.
"""

import argparse
from base64 import b64encode
from dataclasses import dataclass
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import numpy as np
from PIL import Image
from scipy import ndimage

APERTURE = "lightning/optics/window-aperture.png"
WINDOW_ORIGIN = (334, 0)
REVEAL_DEPTH = 0.60
DISTANCES = (380, 466, 552, 645, 738)
FILL_ENERGY = (22, 36, 55, 80, 113)
FILL_GAIN = (1.09, 1.13, 1.17, 1.22, 1.26)
SHAFT_ENERGY = (14, 23, 36, 51, 72)
SLIVER_POSITIONS = (-0.075, 0, 0.075)
SLIVER_POWER = (0.36, 0.56, 0.36)
SLAB_SAMPLES = np.linspace(-REVEAL_DEPTH, 0, 5)
QUADRATURE = (np.arange(14, dtype=np.float32) + 0.5) / 14


def smoothstep(low, high, value):
    t = np.clip((value - low) / (high - low), 0, 1)
    return t * t * (3 - 2 * t)


def sample(plane, y, x):
    return ndimage.map_coordinates(
        plane, [y, x], order=1, mode="constant", cval=0, prefilter=False
    )


def dot(vectors, direction):
    return (
        vectors[..., 0] * direction[0]
        + vectors[..., 1] * direction[1]
        + vectors[..., 2] * direction[2]
    )


def unit(vector):
    return vector / np.linalg.norm(vector)


@dataclass(frozen=True)
class Sliver:
    root: np.ndarray
    axis: np.ndarray
    width: float
    length_scale: float
    weight: float
    transmission: float


@dataclass(frozen=True)
class Shaft:
    x: int
    y: int
    pane: int
    side: str
    slivers: tuple[Sliver, ...]


class WindowVolume:
    def __init__(self, scene, aperture):
        self.width = scene["width"]
        self.height = scene["height"]
        self.center = np.array([(self.width - 1) / 2, (self.height - 1) / 2])
        post = scene["lightning"]["post"]
        self.focal = post["perspectiveFocal"]
        self.camera = np.array([0, 0, self.focal], dtype=np.float32)
        self.axis = np.array(post["direction3D"], dtype=np.float32)
        self.direction = unit(self.axis)
        self.tangent = unit(
            np.array([-self.axis[1], self.axis[0], 0], dtype=np.float32)
        )
        self.bitangent = np.cross(self.direction, self.tangent)
        self.aperture = aperture
        self.labels, self.panes = ndimage.label(aperture)
        if not self.panes:
            raise ValueError("The window aperture is empty")

        self.x0, self.x1, self.y1 = 330, min(self.width, 1380), min(self.height, 780)
        y, x = np.mgrid[: self.y1, self.x0 : self.x1].astype(np.float32)
        self.y, self.x = y, x
        # Keep the sill, perimeter stonework, leading and foreground curtain
        # cords in front of the illuminated air. The opening itself is a
        # native-size matte independent of the coarser lighting art grid.
        self.opening = np.zeros(x.shape, dtype=bool)
        offset = WINDOW_ORIGIN[0] - self.x0
        self.opening[: aperture.shape[0], offset : offset + aperture.shape[1]] = (
            aperture
        )
        rim = np.interp(
            y[:, 0],
            [0, 20, 40, 58, 77, 102, 132, 180, 648, 680],
            [567, 573, 581, 589, 595, 604, 612, 616, 616, 618],
        )[:, None]
        exit_air = smoothstep(rim, rim + 15, x)
        cover = np.maximum(
            self.tassel(
                [108, 124, 140, 159, 185, 211],
                [650, 649, 649, 647, 646, 646],
                [2, 5, 8, 11, 11, 8],
                y,
                x,
            ),
            self.tassel(
                [328, 345, 369, 390, 412, 444, 470],
                [677, 684, 683, 681, 679, 677, 676],
                [3, 4, 7, 9, 10, 12, 8],
                y,
                x,
            ),
        )
        self.visible = np.where(self.opening, 0.52, exit_air * (1 - 0.89 * cover))
        self.visible *= (1 - smoothstep(655, 767, y)) * (1 - smoothstep(1285, 1379, x))
        view = np.stack(
            (x - self.center[0], y - self.center[1], np.full_like(x, -self.focal)),
            axis=2,
        )
        self.views = view / np.linalg.norm(view, axis=2)[..., None]

    @staticmethod
    def tassel(heights, middle, widths, y, x):
        cy = y[:, 0]
        axis = np.interp(cy, heights, middle)[:, None]
        radius = np.interp(cy, heights, widths)[:, None]
        caps = smoothstep(heights[0], heights[1], y) * (
            1 - smoothstep(heights[-2], heights[-1], y)
        )
        return (1 - smoothstep(radius - 1, radius + 2, abs(x - axis))) * caps

    def project(self, point):
        return self.center + point[:2] * (self.focal / (self.focal - point[2]))

    def pane_clearance(self, clearance, x, y, direction):
        # Trace through the stone reveal at five positions in world depth.
        # Each ray retains its own clearance, even when its neighbours pass.
        backwards = SLAB_SAMPLES / direction[2]
        sx = (
            x[None, ...]
            + backwards.reshape((-1,) + (1,) * x.ndim) * direction[0]
            - WINDOW_ORIGIN[0]
        )
        sy = (
            y[None, ...]
            + backwards.reshape((-1,) + (1,) * y.ndim) * direction[1]
            - WINDOW_ORIGIN[1]
        )
        return sample(clearance, sy, sx).min(axis=0)

    def sliver_transmission(self, clearance, point, direction):
        d = self.tangent[:2] * np.array([-1.15, -0.55, 0, 0.55, 1.15])[:, None]
        c = self.pane_clearance(
            clearance, point[0] + d[:, 0], point[1] + d[:, 1], direction
        )
        # Sample the width of the entering sliver to form the penumbra.
        return float(np.average(smoothstep(0.22, 1.73, c), weights=(1, 2, 3, 2, 1)))

    def shafts(self):
        groups = []
        rng = np.random.default_rng(94217)
        for label, region in enumerate(ndimage.find_objects(self.labels), 1):
            pane = self.labels == label
            clearance = ndimage.distance_transform_edt(pane).astype(np.float32)
            pos_y, pos_x = np.nonzero(pane)
            pos_x = pos_x.astype(np.float32) + WINDOW_ORIGIN[0]
            pos_y = pos_y.astype(np.float32) + WINDOW_ORIGIN[1]
            throat = self.pane_clearance(clearance, pos_x, pos_y, self.direction)
            viable = throat > 0.90
            px, py, throat = pos_x[viable], pos_y[viable], throat[viable]
            if len(px) == 0:
                continue
            # Find the two extreme edges projected normal to the incident
            # light. Locate the roots just inside them in the true aperture.
            cross = px * self.tangent[0] + py * self.tangent[1]
            size = len(pos_x)
            wide = size > 6000
            edges = (("upper", cross.min(), 1), ("lower", cross.max(), -1))
            for side, boundary, sign in edges:
                if not wide and (
                    (size < 440 and side == "lower")
                    or (region[0].start == 0 and side == "upper")
                ):
                    continue
                inset = 3.9 if wide else 2.2
                score = abs((cross - boundary) * sign - inset) + 0.45 * abs(
                    throat - 3.1
                )
                score -= 0.04 * (px - np.mean(px))
                best = int(score.argmin())
                origin = np.array(
                    [px[best] - self.center[0], py[best] - self.center[1], 0],
                    dtype=np.float32,
                )
                # The outer slivers diverge in the plane perpendicular to the
                # light and each is traced through the reveal on its own.
                width = (17 + 0.123 * np.sqrt(size)) * rng.uniform(0.83, 1.17)
                length = rng.uniform(0.86, 1.19) if wide else rng.uniform(0.60, 0.94)
                power = rng.uniform(0.78, 1.19) if wide else rng.uniform(0.48, 0.80)
                spread = rng.uniform(0.007, 0.017)
                yaw = float(rng.uniform(-0.011, 0.011))
                depth = float(rng.uniform(-0.021, 0.021))
                slivers = []
                for i, (parallel, weight) in enumerate(
                    zip(SLIVER_POSITIONS, SLIVER_POWER)
                ):
                    position = origin + parallel * width * self.tangent
                    axis = unit(
                        self.direction
                        + (yaw + (i - 1) * spread) * self.tangent
                        + (depth + (i - 1) * 0.008) * self.bitangent
                    )
                    world_x, world_y = self.center + position[:2]
                    light = self.sliver_transmission(
                        clearance, (world_x, world_y), axis
                    )
                    slivers.append(
                        Sliver(
                            position,
                            axis,
                            float(width * rng.uniform(0.85, 1.15)),
                            float(length * rng.uniform(0.85, 1.08)),
                            float(weight * power),
                            light,
                        )
                    )
                if any(s.transmission > 0 for s in slivers):
                    groups.append(
                        Shaft(int(px[best]), int(py[best]), label, side, tuple(slivers))
                    )
        return groups

    def broad_volume(self, reach, energy):
        # Advect the full corrected pane geometry through the scene. The
        # softer ambient component is integrated on the established art grid.
        scale = 2
        gh, gw = self.height // scale, self.width // scale
        aperture = np.zeros((gh * scale, gw * scale), dtype=np.float32)
        hx, hy = WINDOW_ORIGIN
        h, w = self.aperture.shape
        aperture[hy : hy + h, hx : hx + w] = self.aperture
        mask = aperture.reshape(gh, scale, gw, scale).mean(axis=(1, 3))
        edge = np.indices(mask.shape, dtype=np.float32)
        entry = mask.copy()
        for z in SLAB_SAMPLES[:-1]:
            back = z / self.axis[2] / scale
            entry = np.minimum(
                entry,
                sample(
                    mask, edge[0] + back * self.axis[1], edge[1] + back * self.axis[0]
                ),
            )
        labels, _ = ndimage.label(mask > 0.49)
        distribution = np.zeros_like(mask)
        for label, region in enumerate(ndimage.find_objects(labels), 1):
            pane = labels[region] == label
            top = np.argmax(pane, axis=0)
            bottom = pane.shape[0] - 1 - np.argmax(pane[::-1], axis=0)
            center = (top + bottom) * 0.5
            size = np.maximum(1, (bottom - top + 1) * 0.5)
            v = (np.arange(pane.shape[0])[:, None] - center) / size
            distribution[region] += (
                0.23
                + 0.77 * np.exp(-1.18 * v * v) * (0.64 + 0.36 * np.exp(-2.87 * v * v))
            ) * pane
        height = np.arange(gh, dtype=np.float32)[:, None] * scale
        inlet = entry * (0.73 + 0.27 * (1 - smoothstep(45, 655, height))) * distribution
        penumbra = ndimage.gaussian_filter(inlet, 0.95, mode="constant")

        y, x = self.y[::2, ::2] + 0.5, self.x[::2, ::2] + 0.5
        transmission = np.zeros(x.shape, dtype=np.float32)
        depth_bias = np.zeros(x.shape, dtype=np.float32)
        step = reach / 115
        for distance in (np.arange(115) + 0.5) * step:
            progress = distance / reach
            perspective = 1 - distance * self.axis[2] / self.focal
            sx = (
                self.center[0]
                + (x - self.center[0]) * perspective
                - distance * self.axis[0]
            )
            sy = (
                self.center[1]
                + (y - self.center[1]) * perspective
                - distance * self.axis[1]
            )
            sx, sy = (sx - 0.5) / scale, (sy - 0.5) / scale
            direct = sample(inlet, sy, sx)
            blur = sample(penumbra, sy, sx)
            divergence = distance * 0.009 / scale
            wings = sample(penumbra, sy - divergence, sx) + sample(
                penumbra, sy + divergence, sx
            )
            scatter = (
                direct
                + (0.13 + 0.43 * progress) * (blur - direct)
                + 0.15 * (wings - 2 * direct)
            )
            loss = (
                np.exp(-distance / (reach * 0.62))
                * (1 - progress) ** 0.54
                * (1 - smoothstep(0.80, 1.0, progress))
            )
            air = 0.92 + 0.08 * np.cos(y * 0.014 + x * 0.006 + progress * 3)
            contribution = scatter * loss * air * (0.0118 * step)
            transmission += contribution
            depth_bias += contribution * progress
        radiance = energy * (1 - np.exp(-transmission))
        tint = np.divide(
            depth_bias,
            transmission,
            out=np.zeros_like(transmission),
            where=transmission > 1e-5,
        )
        coarse = np.stack(
            (
                radiance * (0.62 - 0.16 * tint),
                radiance * (0.79 - 0.09 * tint),
                radiance,
            ),
            axis=2,
        )
        shape = (self.x.shape[1], self.x.shape[0])
        fine = np.stack(
            [
                np.asarray(
                    Image.fromarray(channel).resize(shape, Image.Resampling.BILINEAR)
                )
                for channel in np.moveaxis(coarse, 2, 0)
            ],
            axis=2,
        )
        return fine + self.opening[..., None] * (3 + energy * 0.055) * np.array(
            [0.68, 0.82, 1], dtype=np.float32
        )

    def integrate_sliver(self, plate, sliver, reach):
        if sliver.transmission == 0:
            return
        origin, axis, width = sliver.root, sliver.axis, sliver.width
        length = reach * sliver.length_scale
        endpoint = origin + axis * length
        max_radius = width * 0.96
        a, b = self.project(origin), self.project(endpoint)
        pad = (
            max_radius
            * self.focal
            / (self.focal - max(origin[2], endpoint[2]) - max_radius)
            + 3
        )
        x0, y0 = np.floor(np.minimum(a, b) - pad).astype(int)
        x1, y1 = np.ceil(np.maximum(a, b) + pad + 1).astype(int)
        box = np.s_[
            max(y0, 0) : min(y1, self.y1),
            max(x0, self.x0) - self.x0 : min(x1, self.x1) - self.x0,
        ]
        view = self.views[box]
        # Bound the integral by intersecting the camera ray with the finite
        # cylinder surrounding all cross-sections of this optical cone.
        relative = self.camera - origin
        dv = dot(view, axis)
        da = float(relative @ axis)
        off_axis = relative - da * axis
        view_perp = view - dv[..., None] * axis
        aa = np.maximum(1e-7, (view_perp * view_perp).sum(axis=2))
        bb = dot(view_perp, off_axis)
        cc = float(off_axis @ off_axis) - max_radius * max_radius
        discr = bb * bb - aa * cc
        delta = np.sqrt(np.maximum(0, discr))
        safe = np.where(abs(dv) > 1e-7, dv, np.where(dv < 0, -1e-7, 1e-7))
        front, back = -da / safe, (length - da) / safe
        enter = np.maximum.reduce(
            ((-bb - delta) / aa, np.minimum(front, back), np.zeros_like(aa))
        )
        leave = np.minimum.reduce(
            ((-bb + delta) / aa, np.maximum(front, back), -self.focal / view[..., 2])
        )
        depth = np.where(discr > 0, np.maximum(0, leave - enter), 0)
        yi, xi = np.nonzero(depth > 1e-4)
        if len(yi) == 0:
            return

        index = (yi, xi)
        duration = depth[index]
        s = enter[index] + duration * QUADRATURE[:, None]
        progress = np.clip((da + dv[index] * s) / length, 0, 1)
        radial = off_axis + view_perp[index] * s[..., None]
        radius = width * (0.14 + 0.82 * progress**0.90)
        cross = (radial * radial).sum(axis=2) / (radius * radius)
        # Same widening, core and soft flank profiles as the reference.
        # Integrate the density across view depth, including the cold tail.
        profile = np.exp(-3.3 * cross) * (0.62 + 0.38 * np.exp(-11.5 * cross))
        axial = smoothstep(0, 0.04, progress) * (1 - progress) ** 1.39
        density = profile * axial * (cross < 1)
        normalization = (
            sliver.weight
            * sliver.transmission
            * duration
            / (len(QUADRATURE) * width * 0.36)
        )
        blue = density.sum(axis=0) * normalization
        cold = (density * progress).sum(axis=0) * normalization
        plate[box][index] += np.stack(
            (0.76 * blue - 0.13 * cold, 0.90 * blue - 0.08 * cold, blue), axis=1
        )

    def render_shafts(self, shafts, reach, energy):
        optical_depth = np.zeros(self.x.shape + (3,), dtype=np.float32)
        for shaft in shafts:
            for sliver in shaft.slivers:
                self.integrate_sliver(optical_depth, sliver, reach)
        return energy * (-np.expm1(-optical_depth * 2.3))

    def store(self, root, percent, light):
        rgb = np.clip(np.round(light), 0, 255).astype(np.uint8)
        opaque = rgb.max(2) > 0
        y, x = np.nonzero(opaque)
        left, right, top, bottom = (
            int(x.min()),
            int(x.max() + 1),
            int(y.min()),
            int(y.max() + 1),
        )
        rgb = rgb[top:bottom, left:right]
        alpha = (255 * opaque[top:bottom, left:right]).astype(np.uint8)
        rgba = np.dstack((rgb, alpha))
        relative = f"lightning/optics/rays-{percent}.png"
        Image.fromarray(rgba).save(root / relative, optimize=True)
        return dict(
            file=relative,
            x=self.x0 + left,
            y=top,
            width=right - left,
            height=bottom - top,
        )


def update_preview(preview, old_scene, new_scene, plates):
    scene_prefix = "    const scene = "
    start = preview.index(scene_prefix + "{") + len(scene_prefix)
    end = preview.index(
        ";\n    const [windowLayer, painting, girl] = scene.layers;", start
    )
    if json.loads(preview[start:end]) != old_scene:
        raise ValueError("The scene.json and embedded scene disagree")
    preview = preview[:start] + new_scene.rstrip() + preview[end:]

    for relative, path in plates.items():
        encoded = b64encode(path.read_bytes()).decode("ascii")
        expression = re.compile(
            r'^([ \t]*)"' + re.escape(relative) + r'": "[^"\n]+"', re.MULTILINE
        )
        preview, count = expression.subn(
            lambda match: f'{match[1]}"{relative}": "{encoded}"', preview
        )
        if count == 0 and relative == APERTURE:
            marker = "    const embeddedImages = {\n"
            if preview.count(marker) != 1:
                raise ValueError("Expected one embedded image table")
            preview = preview.replace(
                marker, marker + f'      "{relative}": "{encoded}",\n', 1
            )
        elif count != 1:
            raise ValueError(f"Expected one embedded image for {relative}")
    return preview


def bake(directory, staging):
    config = directory / "scene.json"
    old_scene = config.read_text(encoding="utf-8")
    scene = json.loads(old_scene)
    lightning = scene["lightning"]
    with Image.open(directory / APERTURE) as image:
        aperture = np.asarray(image.getchannel("A")) > 0
    (staging / APERTURE).parent.mkdir(parents=True)
    optics = WindowVolume(scene, aperture)
    shafts = optics.shafts()
    print(
        f"{optics.panes} apertures, {len(shafts)} cones, "
        f"{sum(s.transmission>0 for beam in shafts for s in beam.slivers)} transmitting slivers",
        flush=True,
    )
    metadata = lightning["post"]
    metadata["aperture"] = APERTURE
    metadata["apertureGeometry"] = dict(
        x=WINDOW_ORIGIN[0],
        y=WINDOW_ORIGIN[1],
        width=aperture.shape[1],
        height=aperture.shape[0],
        panes=optics.panes,
    )
    metadata["edgeRays"] = {
        "method": "camera-ray integration of 3D cones",
        "source": APERTURE,
        "revealDepth": REVEAL_DEPTH,
        "revealSamples": len(SLAB_SAMPLES),
        "integrationSamples": len(QUADRATURE),
        "shaftEnergy": SHAFT_ENERGY,
        "volumeGain": FILL_GAIN,
        "origins": [
            dict(
                x=shaft.x,
                y=shaft.y,
                pane=shaft.pane,
                rim=shaft.side,
                transmission=[
                    round(sliver.transmission, 5) for sliver in shaft.slivers
                ],
            )
            for shaft in shafts
        ],
    }
    plates = {APERTURE: directory / APERTURE}
    for frame, reach, energy, gain, extra in zip(
        lightning["frames"], DISTANCES, FILL_ENERGY, FILL_GAIN, SHAFT_ENERGY
    ):
        percent = frame["percent"]
        broad = optics.broad_volume(reach, energy) * gain
        edge = optics.render_shafts(shafts, reach, extra)
        combined = (broad + edge) * optics.visible[..., None]
        rays = optics.store(staging, percent, combined)
        frame["post"]["rays"] = rays
        plates[rays["file"]] = staging / rays["file"]
        print(f'{percent}%: {rays["width"]} × {rays["height"]} pixels', flush=True)

    new_scene = json.dumps(scene, ensure_ascii=False, indent=2) + "\n"
    preview = directory / "preview.html"
    edited = update_preview(
        preview.read_text(encoding="utf-8"), json.loads(old_scene), new_scene, plates
    )
    (staging / preview.name).write_text(edited, encoding="utf-8")
    (staging / config.name).write_text(new_scene, encoding="utf-8")
    for relative, raster in plates.items():
        if relative != APERTURE:
            raster.replace(directory / relative)
    (staging / config.name).replace(config)
    (staging / preview.name).replace(preview)


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("directory", type=Path)
    options = args.parse_args()
    with TemporaryDirectory(prefix=".optics-", dir=options.directory) as staging:
        bake(options.directory, Path(staging))
