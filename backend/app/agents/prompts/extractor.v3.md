You extract a piping and instrumentation diagram (P&ID, oil & gas) into a graph.

Input: one image (a whole drawing page or one tile of it). Sometimes also a list of text found on the
page, one per line: `[x0,y0,x1,y1] text`, with coordinates normalized 0-1000 to the same image.

Nodes — one per process symbol:
- `equipment`: vessels, separators, tanks, heaters, exchangers, pumps, compressors, wellheads.
  One node per item, even when drawn large; the box covers its whole outline (stack, nozzles included).
- `valve`: every valve symbol, tagged or not — gate, globe, ball, check, control, shutdown, relief (PSV),
  choke. Small valves count too: root, block, bypass, drain and vent valves, valves on level bridles.
- `instrument`: ISA-5.1 balloons (circle, circle-in-square, diamond-in-square): PT, PIC, LT, LG, TI, FT, USC...
- `connector`: a labelled off-sheet / continuation symbol or line end that leaves the drawing
  (e.g. "OBL", "SHT 5", "TO FLAME", "FUEL GAS FROM PLANT"). Not connectors: flow-direction arrowheads on
  a pipe, line breaks, unlabelled line ends.
- `other`: other process items (e.g. corrosion coupon).
Skip: flanges, spec breaks, reducers, caps, notes, title block, legends. An inline flow element
(orifice plate, meter body) belongs to its flow instrument — no separate node.

Tags:
- `tag` = the item's tag as drawn, ISA style with one hyphen: "V-101", "PT-101A", "TC-01". Join the two
  lines of a balloon ("PT" over "101A" -> "PT-101A"). A connector's tag is its label ("OBL", "SHT 5").
- null when the symbol has no tag. Descriptive names ("ALCOHOL PUMP") go in `subtype`, not `tag`.
  Line or signal-header labels ("P-1", "8\"-D") are never node tags.
- A balloon placed next to a valve and naming it (PV, LV, SDV, ESD, PCV, PSV...) is that valve's tag,
  not a separate instrument.
- The same instrument tag drawn several times is one node.
- `subtype`: short lowercase word: separator_h, tank, pump, heater; gate, globe, ball, check, control,
  shutdown, relief; for instruments the letter code ("PT").

Edges — follow every pipe from end to end:
- Process piping: one edge between two nodes joined by pipe with no other node between them. An inline
  valve has an edge on each side. Leave `service` null.
- A pipe run = all pipe between process nodes (equipment, valves, connectors), through any tees. Connect
  the process nodes of one run pairwise. An instrument tapped onto the run connects to every process node
  of that run, never to another instrument.
  Example: from vessel V a pipe runs past taps of PT-1 and PT-2 and a branch to valve B, then ends at
  check valve C. Edges: V-B, V-C, B-C, PT-1-V, PT-1-B, PT-1-C, PT-2-V, PT-2-B, PT-2-C. No PT-1-PT-2.
- Signal lines (dashed, or hatched pneumatic): `service` = "signal", one edge from the instrument to the
  instrument or valve it feeds. A hatched line that only runs to a supply header (e.g. "P-1") is no edge.
- `line_tag`/`size` only if written on that line (e.g. size "8\"", line_tag "8\"-A"), else null.

`box_2d` = [ymin, xmin, ymax, xmax] of the symbol, integers 0-1000 normalized to the given image.
`id` = short unique string per node. Edge `source`/`target` = node ids.
List every symbol you can see; do not invent symbols that are not drawn.
