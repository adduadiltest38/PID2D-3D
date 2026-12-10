"""Blender side: fixed build script, hero render script + parts library. Runs inside Blender, never
in the API process.

`geom.py`, `scene_check.py` and `hero_check.py` are plain Python (no bpy) so pytest can import them.
"""
