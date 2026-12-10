# frontend/media

Static media served at `/media/`.

| File | What |
|---|---|
| `hero.webm` | Home page hero loop, 1280×720, 30 fps, 8 s, VP9, no audio |
| `hero.mp4` | Same loop, H.264 fallback |
| `hero-poster.jpg` | Poster frame (finished model, 5.5 s into the loop) |

## How they were made

Rendered once by the dev tool, no LLM calls:

```
cd backend
.venv/Scripts/python.exe -m tools.render_hero --job <built job id>
```

The tool reads the job's `scene.json`, `page_1.png` and latest graph (for each item's drawing
bbox), runs the fixed script `backend/blender/hero_anim.py` in headless Blender (EEVEE) and writes
the three files here. Blender's own FFmpeg encodes the videos; no extra dependency.
Look check without a full render: add `--stills 1,45,120,166 --out <folder>`.

Source: sample sheet 01 (`pids/01_HP_Separator_Kenexis.png`, Kenexis HP separator), reviewed job.

## Licence note

Sheet 01 is training / blog material. These files show that drawing, so they are for the internal
demo only. Do not publish them; re-render from a drawing you own before any public use.
