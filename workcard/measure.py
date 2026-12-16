"""Image measurements for art reviews, so a reviewer can cite numbers instead of adjectives.

Every function returns a plain, JSON-serialisable dict. Pillow is an optional dependency
(`pip install 'workcard[art]'`) and is imported only when a measurement runs.

Large images are downscaled to at most ``MAX_SIDE`` pixels on the longest side before
measuring (after any ``region`` crop); the factor used is reported as ``scale`` (1.0 means
the image was measured at full size). A ``region`` is ``"x,y,w,h"`` in pixels of the
original image, or None for the whole image.
"""

from __future__ import annotations

import math
from typing import Any

MAX_SIDE = 1024
_MAX_RGB_DIST = math.sqrt(3) * 255.0


def _pil():
    try:
        from PIL import Image, ImageChops, ImageStat
    except ImportError:
        raise SystemExit("image measurements need Pillow: pip install 'workcard[art]'") from None
    return Image, ImageChops, ImageStat


def parse_region(region: str | None) -> tuple[int, int, int, int] | None:
    """Parse "x,y,w,h" into a tuple of ints (None stays None)."""
    if region is None or region == "":
        return None
    if isinstance(region, (tuple, list)):
        parts = list(region)
    else:
        parts = [p.strip() for p in str(region).split(",")]
    try:
        x, y, w, h = (int(p) for p in parts)
    except ValueError:
        raise SystemExit(f"region must be x,y,w,h in whole pixels, got {region!r}") from None
    if x < 0 or y < 0 or w <= 0 or h <= 0:
        raise SystemExit(f"region must have x,y >= 0 and w,h > 0, got {region!r}")
    return x, y, w, h


def parse_colour(colour: str) -> tuple[int, int, int]:
    """Parse '#rrggbb' (the '#' is optional) into an RGB tuple."""
    text = str(colour).strip().lstrip("#")
    if len(text) != 6:
        raise SystemExit(f"colour must look like #rrggbb, got {colour!r}")
    try:
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError:
        raise SystemExit(f"colour must look like #rrggbb, got {colour!r}") from None


def _hex(rgb) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb[:3])


def _load(path, region=None):
    """Open ``path`` as RGB, crop to ``region`` and downscale. Returns (image, info)."""
    Image, _, _ = _pil()
    try:
        im = Image.open(path)
        im.load()
    except FileNotFoundError:
        raise SystemExit(f"no such image: {path}") from None
    except OSError as e:
        raise SystemExit(f"cannot read image {path}: {e}") from None
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        # Transparent pixels are measured as they would sit on black, consistently for every metric.
        bg = Image.new("RGBA", im.size, (0, 0, 0, 255))
        im = Image.alpha_composite(bg, im)
    im = im.convert("RGB")
    width, height = im.size
    box = parse_region(region)
    if box:
        x, y, w, h = box
        if x + w > width or y + h > height:
            raise SystemExit(f"region {x},{y},{w},{h} lies outside the {width}x{height} image")
        im = im.crop((x, y, x + w, y + h))
    scale = 1.0
    longest = max(im.size)
    if longest > MAX_SIDE:
        scale = MAX_SIDE / longest
        size = (max(1, round(im.size[0] * scale)), max(1, round(im.size[1] * scale)))
        im = im.resize(size, Image.Resampling.LANCZOS)
    info = {"image": str(path), "size": [width, height],
            "region": list(box) if box else None, "measured_size": list(im.size), "scale": round(scale, 6)}
    return im, info


def _percentile(hist: list[int], p: float) -> int:
    """The smallest value v such that at least fraction p of the samples are <= v."""
    total = sum(hist)
    target = p * total
    acc = 0
    for v, n in enumerate(hist):
        acc += n
        if acc >= target and acc > 0:
            return v
    return len(hist) - 1


def _mean(hist: list[int]) -> float:
    total = sum(hist)
    return sum(v * n for v, n in enumerate(hist)) / total if total else 0.0


def _r(x: float) -> float:
    return round(float(x), 4)


def saturation(path, region=None) -> dict[str, Any]:
    """HSV saturation (0..1): mean, median, p90 and the fraction of pixels above 0.5."""
    im, info = _load(path, region)
    hist = im.convert("HSV").getchannel("S").histogram()
    total = sum(hist)
    above = sum(hist[128:])  # S > 0.5 on the 0..255 scale (128/255 = 0.502)
    return {"metric": "saturation", **info,
            "mean": _r(_mean(hist) / 255), "median": _r(_percentile(hist, 0.5) / 255),
            "p90": _r(_percentile(hist, 0.9) / 255), "frac_above_0_5": _r(above / total)}


def pixel_count(path, colour, tol: float = 16, region=None) -> dict[str, Any]:
    """Pixels within Euclidean RGB distance ``tol`` (0..441) of ``colour`` ('#rrggbb')."""
    im, info = _load(path, region)
    cr, cg, cb = parse_colour(colour)
    tol2 = float(tol) ** 2
    count = 0
    total = 0
    for n, (r, g, b) in im.getcolors(maxcolors=im.size[0] * im.size[1]):
        total += n
        if (r - cr) ** 2 + (g - cg) ** 2 + (b - cb) ** 2 <= tol2:
            count += n
    result = {"metric": "pixel_count", **info, "colour": _hex((cr, cg, cb)), "tol": tol,
              "count": count, "total": total, "fraction": _r(count / total if total else 0.0)}
    if info["scale"] != 1.0:
        result["count_full_res_estimate"] = round(count / (info["scale"] ** 2))
    return result


def luma(path, region=None) -> dict[str, Any]:
    """Rec. 601 luma (0..1): mean, p5, p95 and a 16-bin histogram of pixel fractions."""
    im, info = _load(path, region)
    hist = im.convert("L").histogram()
    total = sum(hist)
    bins = [_r(sum(hist[i:i + 16]) / total) for i in range(0, 256, 16)]
    return {"metric": "luma", **info, "mean": _r(_mean(hist) / 255),
            "p5": _r(_percentile(hist, 0.05) / 255), "p95": _r(_percentile(hist, 0.95) / 255),
            "histogram": bins, "histogram_bin_width": _r(16 / 256)}


def _palette(im, k: int) -> list[dict[str, Any]]:
    Image, _, _ = _pil()
    if k < 1:
        raise SystemExit("k must be at least 1")
    q = im.quantize(colors=min(int(k), 256), method=Image.Quantize.MEDIANCUT)
    pal = q.getpalette() or []
    counts = q.getcolors(maxcolors=256) or []
    total = sum(n for n, _ in counts)
    out = []
    for n, idx in sorted(counts, key=lambda c: -c[0]):
        rgb = tuple(pal[idx * 3: idx * 3 + 3])
        out.append({"colour": _hex(rgb), "rgb": list(rgb), "share": _r(n / total)})
    return out


def palette(path, k: int = 6) -> dict[str, Any]:
    """The ``k`` dominant colours (Pillow median-cut ``quantize``) and the share of pixels each covers."""
    im, info = _load(path)
    return {"metric": "palette", **info, "k": k, "colours": _palette(im, k)}


def _chamfer(a, b) -> float:
    """Share-weighted mean distance from each colour of ``a`` to its nearest colour in ``b``."""
    total = 0.0
    for ca in a:
        nearest = min(math.dist(ca["rgb"], cb["rgb"]) for cb in b)
        total += ca["share"] * nearest
    weight = sum(c["share"] for c in a)
    return total / weight if weight else 0.0


def palette_distance(path, reference_path, k: int = 6) -> dict[str, Any]:
    """A 0..1 distance between the palettes of two images.

    Method: each image is reduced to ``k`` colours with Pillow's median-cut ``quantize``,
    giving colours with pixel shares. For every colour of image A we take the Euclidean RGB
    distance to the nearest colour of image B and average these, weighted by A's shares; we
    do the same from B to A, and take the mean of the two directions (a symmetric,
    share-weighted Chamfer distance). The result is divided by the largest possible RGB
    distance (sqrt(3) * 255), so 0 means identical palettes and 1 means black versus white.
    It ignores where colours sit in the image and is lenient about shares when two images
    use the same colours in different amounts; compare ``palette`` output for that.
    """
    im_a, info_a = _load(path)
    im_b, info_b = _load(reference_path)
    pa, pb = _palette(im_a, k), _palette(im_b, k)
    d_ab, d_ba = _chamfer(pa, pb), _chamfer(pb, pa)
    dist = (d_ab + d_ba) / 2 / _MAX_RGB_DIST
    return {"metric": "palette_distance", **info_a,
            "reference": {"image": info_b["image"], "size": info_b["size"], "scale": info_b["scale"]},
            "k": k, "distance": _r(dist), "image_to_reference": _r(d_ab / _MAX_RGB_DIST),
            "reference_to_image": _r(d_ba / _MAX_RGB_DIST),
            "palette": pa, "reference_palette": pb, "method": "symmetric share-weighted nearest-colour RGB distance"}


def seam(path, axis: str = "x") -> dict[str, Any]:
    """Tiling-joint score along ``axis``.

    ``axis='x'`` compares the left column with the right column (the joint when the image is
    tiled horizontally); ``axis='y'`` compares the top row with the bottom row. ``seam`` is the
    mean absolute RGB difference across that joint, normalised 0..1. ``neighbour`` is the mean
    absolute difference between adjacent pixels along the same axis inside the image, and
    ``ratio`` = seam / neighbour: around 1 the joint looks like any other pixel step, above
    about 2 it is likely a visible seam.
    """
    _, ImageChops, ImageStat = _pil()
    if axis not in ("x", "y"):
        raise SystemExit("axis must be x or y")
    im, info = _load(path)
    w, h = im.size
    if (axis == "x" and w < 2) or (axis == "y" and h < 2):
        raise SystemExit(f"image is too small to measure a seam along {axis}")
    if axis == "x":
        a, b = im.crop((0, 0, 1, h)), im.crop((w - 1, 0, w, h))
        n1, n2 = im.crop((0, 0, w - 1, h)), im.crop((1, 0, w, h))
    else:
        a, b = im.crop((0, 0, w, 1)), im.crop((0, h - 1, w, h))
        n1, n2 = im.crop((0, 0, w, h - 1)), im.crop((0, 1, w, h))
    seam_v = sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3 / 255
    neigh_v = sum(ImageStat.Stat(ImageChops.difference(n1, n2)).mean) / 3 / 255
    if neigh_v > 0:
        ratio = seam_v / neigh_v
    else:
        ratio = 1.0 if seam_v == 0 else None  # a flat image: any seam at all is visible
    verdict = "visible seam likely" if (ratio is None or ratio > 2) else "joint blends"
    return {"metric": "seam", **info, "axis": axis, "seam": _r(seam_v), "neighbour": _r(neigh_v),
            "ratio": None if ratio is None else _r(ratio), "verdict": verdict}


METRICS = ("saturation", "pixel_count", "luma", "palette", "palette_distance", "seam")


def run(metric: str, image, *, region=None, colour=None, tol: float = 16, ref=None, axis: str = "x",
        k: int = 6) -> dict[str, Any]:
    """Dispatch for the CLI: run ``metric`` with the options that apply to it."""
    metric = metric.replace("-", "_")
    if region and metric not in ("saturation", "pixel_count", "luma"):
        raise SystemExit(f"--region applies to saturation, pixel_count and luma, not {metric}")
    if metric == "saturation":
        return saturation(image, region=region)
    if metric == "pixel_count":
        if not colour:
            raise SystemExit("pixel_count needs --colour #rrggbb")
        return pixel_count(image, colour, tol=tol, region=region)
    if metric == "luma":
        return luma(image, region=region)
    if metric == "palette":
        return palette(image, k=k)
    if metric == "palette_distance":
        if not ref:
            raise SystemExit("palette_distance needs --ref other.png")
        return palette_distance(image, ref, k=k)
    if metric == "seam":
        return seam(image, axis=axis)
    raise SystemExit(f"unknown metric {metric!r}; choose one of: {', '.join(METRICS)}")
