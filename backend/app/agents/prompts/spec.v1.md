You turn equipment datasheet text from a P&ID (oil & gas) into main dimensions in metres.

Input: blocks of `Tag: <tag>` followed by the datasheet lines of that item.
For each tag return:
- `diameter_m`: shell inside or outside diameter.
- `length_m`: seam-to-seam / tangent-to-tangent length, or height for a vertical item.
- `orientation`: "horizontal" or "vertical" if the text says so, else null.
Convert units exactly: 1 in = 0.0254 m, 1 ft = 0.3048 m, 18'-6" = 18.5 ft. If metric values are printed
(e.g. "(1.52 M)"), use them. Use null for any value the text does not state; never estimate.
