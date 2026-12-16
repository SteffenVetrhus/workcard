import json
import math

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from workcard import measure  # noqa: E402


def _save(im, tmp_path, name):
    p = tmp_path / name
    im.save(p)
    return p


def test_grey_image_has_no_saturation(tmp_path):
    p = _save(Image.new("RGB", (40, 30), (128, 128, 128)), tmp_path, "grey.png")
    r = measure.saturation(p)
    assert r["mean"] < 0.01 and r["median"] < 0.01 and r["p90"] < 0.01
    assert r["frac_above_0_5"] == 0
    assert r["scale"] == 1.0
    json.dumps(r)


def test_red_square_is_counted(tmp_path):
    im = Image.new("RGB", (50, 40), (255, 255, 255))
    im.paste((250, 5, 5), (10, 10, 20, 20))  # a 10x10 square, within tol of pure red
    p = _save(im, tmp_path, "red.png")
    r = measure.pixel_count(p, "#ff0000", tol=16)
    assert r["count"] == 100
    assert r["total"] == 2000
    assert r["fraction"] == pytest.approx(0.05)
    assert measure.pixel_count(p, "#ff0000", tol=2)["count"] == 0
    inside = measure.pixel_count(p, "#ff0000", region="10,10,10,10")
    assert inside["fraction"] == 1.0


def test_luma_and_palette_shapes(tmp_path):
    im = Image.new("RGB", (20, 20), (0, 0, 0))
    im.paste((255, 255, 255), (0, 0, 10, 20))
    p = _save(im, tmp_path, "bw.png")
    lu = measure.luma(p)
    assert lu["mean"] == pytest.approx(0.5, abs=0.01)
    assert len(lu["histogram"]) == 16 and sum(lu["histogram"]) == pytest.approx(1.0, abs=1e-3)
    pal = measure.palette(p, k=2)
    assert {c["colour"] for c in pal["colours"]} == {"#000000", "#ffffff"}


def test_large_images_are_downscaled(tmp_path):
    p = _save(Image.new("RGB", (2048, 512), (10, 200, 30)), tmp_path, "big.png")
    r = measure.saturation(p)
    assert r["scale"] == 0.5 and r["measured_size"] == [1024, 256]


def test_seam_tileable_vs_gradient(tmp_path):
    w, h = 64, 16
    tile = Image.new("RGB", (w, h))
    grad = Image.new("RGB", (w, h))
    for x in range(w):
        v = int(128 + 100 * math.sin(2 * math.pi * x / w))  # one full period: wraps smoothly
        g = int(255 * x / (w - 1))  # a ramp: the right edge never meets the left
        for y in range(h):
            tile.putpixel((x, y), (v, v, v))
            grad.putpixel((x, y), (g, g, g))
    t = measure.seam(_save(tile, tmp_path, "tile.png"), axis="x")
    g = measure.seam(_save(grad, tmp_path, "grad.png"), axis="x")
    assert t["seam"] < 0.05 and t["ratio"] < 2
    assert g["seam"] > 0.9 and g["ratio"] > 2
    assert g["verdict"] == "visible seam likely"
    # the vertical axis of a horizontal ramp is perfectly tileable
    assert measure.seam(_save(grad, tmp_path, "grad2.png"), axis="y")["seam"] == 0


def test_palette_distance_to_self_is_zero(tmp_path):
    im = Image.new("RGB", (32, 32), (200, 40, 40))
    im.paste((30, 60, 200), (0, 0, 16, 32))
    p = _save(im, tmp_path, "a.png")
    assert measure.palette_distance(p, p)["distance"] < 0.01
    other = _save(Image.new("RGB", (32, 32), (255, 255, 255)), tmp_path, "b.png")
    assert measure.palette_distance(p, other)["distance"] > 0.3


def test_bad_inputs_exit_cleanly(tmp_path):
    p = _save(Image.new("RGB", (10, 10)), tmp_path, "s.png")
    with pytest.raises(SystemExit):
        measure.pixel_count(p, "red")
    with pytest.raises(SystemExit):
        measure.luma(p, region="5,5,10,10")
    with pytest.raises(SystemExit):
        measure.luma(tmp_path / "missing.png")


def test_cli_prints_json(tmp_path, capsys):
    from workcard.cli import main
    im = Image.new("RGB", (20, 20), (255, 255, 255))
    im.paste((255, 0, 0), (0, 0, 5, 5))
    p = _save(im, tmp_path, "cli.png")
    main(["measure", "pixel_count", str(p), "--colour", "#ff0000", "--tol", "8"])
    out = json.loads(capsys.readouterr().out)
    assert out["metric"] == "pixel_count" and out["count"] == 25
    main(["measure", "seam", str(p), "--axis", "y"])
    assert json.loads(capsys.readouterr().out)["axis"] == "y"
