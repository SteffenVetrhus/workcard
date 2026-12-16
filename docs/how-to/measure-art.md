# Measure art in reviews

After this page you can back an art review with numbers from `work measure`, such as "saturation p90
0.71, up from 0.52", where a review would otherwise say "too saturated".

## Before you start

`work measure` needs Pillow, which comes with Workcard's `art` extra (Pillow 10 or newer). Without it the
command prints:

```text
image measurements need Pillow: pip install 'workcard[art]'
```

Add the extra to the package spec you install Workcard from, for example
`workcard[art] @ git+https://github.com/SteffenVetrhus/workcard`, and use the same spec in `[update] source` in
`team.toml`, because `work update` installs that spec ([Update Workcard](update-workcard.md)).

## 1. Pick the measurement

The syntax is `work measure <metric> <image> [flags]`. The command prints one JSON object.

| Metric | Measures | Flags | Fields it adds |
|---|---|---|---|
| `saturation` | HSV saturation, 0 to 1 | `--region` | `mean`, `median`, `p90`, `frac_above_0_5` (share of pixels above 0.5) |
| `luma` | Rec. 601 brightness, 0 to 1 | `--region` | `mean`, `p5`, `p95`, `histogram` (16 bins of pixel shares), `histogram_bin_width` |
| `pixel_count` | Pixels close to one colour | `--colour` (required), `--tol`, `--region` | `colour`, `tol`, `count`, `total`, `fraction`, and `count_full_res_estimate` when the image was downscaled |
| `palette` | The dominant colours | `--k` | `k`, `colours`: each with `colour`, `rgb` and `share` |
| `palette_distance` | How far two images' palettes are apart | `--ref` (required), `--k` | `distance` (0: the same palette, 1: black against white), `image_to_reference`, `reference_to_image`, `palette`, `reference_palette`, `reference`, `k`, `method` |
| `seam` | Whether a texture shows a joint when tiled | `--axis` | `axis`, `seam`, `neighbour`, `ratio`, `verdict` |

| Flag | Default | Meaning |
|---|---|---|
| `--region x,y,w,h` | the whole image | A rectangle in pixels of the original image |
| `--colour '#rrggbb'` (or `--color`) | none | The target colour of `pixel_count` |
| `--tol <n>` | `16` | How far a pixel may be from the colour: distance in RGB, 0 to 441 |
| `--ref <image>` | none | The reference image of `palette_distance` |
| `--k <n>` | `6` | Number of colours |
| `--axis x` or `y` | `x` | `x` compares the left and right edges, `y` the top and bottom |

## 2. Run it

```bash
work measure saturation shot.png --region 0,0,512,256
work measure luma shot.png
work measure pixel_count hud.png --colour '#ff3b30' --tol 24
work measure palette concept.png --k 6
work measure palette_distance new.png --ref concept.png --k 6
work measure seam rock_albedo.png --axis x
```

## 3. Read the result

Every result starts with the same fields:

| Field | Meaning |
|---|---|
| `metric` | The metric name |
| `image` | The path you gave |
| `size` | Width and height of the original |
| `region` | The region you gave, or `null` |
| `measured_size` | Width and height of what was measured |
| `scale` | `1.0` when measured at full size, smaller when downscaled |

Things that change the numbers:

- A region is cut out first. If the longest side of what remains is over 1,024 pixels, it is
  downscaled to 1,024 and `scale` says by how much.
- Transparent pixels are measured as they would look on black.
- `palette_distance` ignores where the colours sit in the image, and is lenient when two images use
  the same colours in different amounts. Compare the two `palette` results for that.
- For `seam`, `ratio` is the difference across the joint divided by the usual difference between
  neighbouring pixels. Near 1 the joint looks like any other pixel step. Above 2 the `verdict` is
  `visible seam likely`; otherwise it is `joint blends`.

Quote the number, the image and the region in the review finding, so that the correction has a
target to meet.

## See also

- [Review and accept work](review-and-accept.md)
- [Reviews and corrections](../explanation/reviews-and-corrections.md)
- [CLI reference](../reference/cli.md)
