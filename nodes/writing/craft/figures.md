# Scientific figures

Choose a display because it reveals the comparison, structure, uncertainty or counterexample needed by the argument. Existing valid figures may be reused. A mathematical result need not have a decorative figure, and one research question need not map to one image.

Preserve the scientific information when editing a supplied figure. A cleaner range or
average cannot replace condition-level observations if the removed variation tests the
paper's interpretation. If exact plotted values are unavailable, reuse the qualified
original display or state the narrower information in a schematic; do not silently erase
contrary trends or reconstruct unreported measurements.
Inspect the actual asset before accepting a briefing's claim that it is raster-only or
unusable. A supplied PDF can contain editable vector paths and text as well as images.
When useful, extract or crop its original figure with ordinary document tools, preserving
its observations and translating labels as needed, rather than assuming a complete
redraw is necessary. A vector plot is still not a recovered numerical data table.

Ordinary quantitative plots may be generated directly with execute_python from the actual source data. Save the reproducible script and checked quantities under paper/analysis/ and matching PDF/PNG outputs from the same plot under manuscript/figures/. Use distinct filenames for new author plots. The dossier lists these as files, not as proof of scientific validity or a completed mechanical/visual audit. Keep units, filtering, denominators and display dimensions explicit. Do not fabricate a figure record. Specialist design and complex diagrams may use the figure service; make a full draft while optional figure work is pending.

For new or defective displays, request_figures passes the original source or a concrete structural specification, the intended comparison, the supported claim and what the reader should learn. Read the returned files and check captions against their actual contents. The service can revise a supplied figure when that is the justified task; do not redraw every asset by default.

A structural request can use this shape, filled from actual study information:

```json
{"intent": "Explain the measured signal path", "asset_kind": "schematic",
 "spec": {"nodes": [{"id": "sample", "label": "Sample"}, {"id": "sensor", "label": "Sensor"}],
          "edges": [{"source": "sample", "target": "sensor", "label": "Measured signal"}]}}
```

Use the target article's print dimensions and language. Axes, units, legends, sampling units and uncertainty should be interpretable at that size. Split panels when necessary for understanding, without treating a fixed panel count or aspect ratio as a scientific rule. Do not state an explanatory mechanism solely because a diagram depicts it.

Captions should explain the data and design, not internal service records. Quantitative assertions must be checked against the actual data and comparison set. Extracted labels and a file path are not a visual review. Report visual inspection as unverified when no actual image input was available; preserve consequential uncertainty rather than certify a picture unseen.
