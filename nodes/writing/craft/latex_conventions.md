# LaTeX source conventions

First inspect the selected real project and entry. A native project owns its class,
preamble, bibliography and include paths; edit those actual files. An outline does
not create native files or change what the entry includes. Only the legacy generic
scaffold assembles manuscript/sections once. Its abstract fragment has no section
heading; later customization of main.tex is preserved. A new prepared native format
also returns real initial fragment paths; update the actual entry when reordering.

Use ordinary LaTeX sectioning, math, figure/table environments, labels, references and citation commands. Check available packages before relying on an extension. Escape text underscores and percent signs. Use math mode for variables and formulae; avoid unsupported Unicode mathematical glyphs.

Give meaningful labels and use references instead of manually typing section/figure numbers. Citation keys must match the actual bibliography. Figure paths must point to actual supplied or generated assets; reuse is allowed. Tables should fit the printable width with readable text and units; restructure or split a dense table rather than shrink it into illegibility.

A change of result may require edits in many fragments. Read and revise the complete manuscript, not only the last section. The author is the normal agent; no tool secretly drafts a chapter. Compilation is a check of the actual source, not verification of scientific statements.
