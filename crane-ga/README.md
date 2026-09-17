# EOT Crane — GA Drawing Generator

Parametric General Arrangement drawing for a **top-running double girder
E.O.T. crane**, output as a fully dimensioned A1 DXF (plots at 1:50 / 1:30 / 1:20).

## Files
| File | What it is |
|---|---|
| `eot_crane_ga.py` | The generator (needs `ezdxf`) — builds either girder type |
| `EOT_CRANE_GA_SG.dxf` / `.pdf` | **Single girder + underslung wire rope hoist — the current crane** |
| `EOT_CRANE_GA_DG.dxf` / `.pdf` | Double girder variant (superseded, kept for comparison) |
| `preview_sg.png` | Quick raster look |
| `preview.py`, `crop.py`, `qa.py` | Render / crop / collision-check helpers |

## Regenerate
```
python3 eot_crane_ga.py --type single --capacity 5 --span 13200 --lift 6000
```
`--type double` builds the double-girder variant instead (crab on top, walkway,
hook above R.T.L.). Everything else is shared.

Useful flags: `--hook-approach --girder-cc --girder-depth --girder-width
--wheel-base --hoist-speed --ct-speed --lt-speed --duty --cls
--client --project --drg-no --rev --date --drawn --checked --approved --out`

Girder depth/width, end-carriage size, weights, wheel loads, motor kW,
camber and deflection limits are all **derived** from capacity/span/lift, so
changing `--span` or `--capacity` re-solves the whole sheet.

## QA
```
python3 qa.py EOT_CRANE_GA.dxf
```
Reports anything outside the frame and any overlapping text. Should show only
the 3 intentional items in the trim margin, and 0 text overlaps.

## Views
- **Front Elevation 1:50** — full span, end carriages, hoist, panel, DSL, festoon/pendant
- **Plan 1:50** — girder, end carriages + wheels, hoist trolley
- **Section A-A 1:30** — end view at mid span: girder section, hoist trolley on the
  bottom flange, hook at highest and (dashed) lowest position, lift, runway,
  floor, building clearances
- **Section B-B 1:20** — main girder box section, plate sizes and hoist track

Tables: technical particulars, wheel loads for runway design, clearances,
scope of supply, legend, revisions, 20 general notes, title block.
