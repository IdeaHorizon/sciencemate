# Scientific Visualization node

`postprocess` is the compatible name of the scientific visualization service.
It reads research material and produces real figure files with their sources,
rendering code and observations. It does not decide publication eligibility.

## Rendering and feedback

Choose authored Python (`render_figure` with `code` or `script_path`), a structured
compiler plan (`declare_figure_contract` then `render_figure`), or SVG
(`render_illustration`). Contracts, DOM markers and trial rendering are optional
planning and comparison aids. They are not universal prerequisites for drawing.

Typography, palette, panel count, exact legend wording, language, print-size
estimates and author assertions produce findings. Their discrepancies remain
attached to the saved figure and do not prevent saving, delivering or ending
work. There is no four-panel cap, three-render eligibility budget, local
error-string termination hook, or environment-error circuit breaker.

The runtime owns work limits. The scientist chooses whether another revision is
worthwhile. A failed, absent or unverified check is never reported as passed.
Rendering never calls a visual model merely because a role is configured.
Use `inspect_figure` when a visual question is useful; its observations cannot
certify scientific correctness. Missing or unrequested inspection is recorded
without being presented as reviewed or blocking the actual deliverable.
Authored code keeps its own style, font and DPI settings; a contract compares
observed results and does not inject rendering defaults into that code.

Actual scripts, PNGs and SVGs may be delivered without a figure record or freeze.
A valid recorded overwrite can leave an older record stale while a current
record certifies the new bytes. Keep both identities and the old hash; never
repair history or require another rendering merely to clear that observation.

## One operation, one preparation

Core's existing invocation and approval record own pause, decision, execution
claim and resume. The renderer persists an immutable owner preparation beneath
the same run, keyed by the Core invocation. Preparation includes:

- effective execution code, including the audit prefix;
- output paths, rendering parameters, contract and compiled geometry;
- declared Python requirements and source artifact content identities.

A permission pause is returned unchanged at the top level. It is not a render
failure or a consumed execution attempt. Core resumes the original call; the
model does not reproduce its parameters. Resume reads the same prepared bytes
instead of recompiling layout or rereading the author script. A reopened State
uses the same owner preparation. Repeated approval answers replay Core's receipt
and do not start a second render.

This preparation freezes **declared** dependencies. It does not trace or snapshot
arbitrary files read dynamically by unrestricted Python, pin all transitive
package versions, or promise reproducibility of remote resources. Such inputs
must be declared and retained by the research execution owner. An interrupted
execution without a confirmed receipt remains unknown under Core's recovery
rules; the renderer does not introduce an automatic execution retry.

## Actual outputs and identity

A real execution receipt, fresh output files and content hashes establish what
was produced. `executed=False` cannot be promoted to a rendered Python figure.
Pre-existing untouched outputs and corrupt image bytes cannot stand in for a
new readable render. Blank or poorly designed but readable figures are saved
with their findings. Source, code and file hashes remain checked independently
of editorial preferences. New figure hashes also bind the execution receipt;
legacy figure hashes remain compatible.

SVG source is a real vector deliverable. If rasterization is unavailable, the
source is retained and registered with explicit rasterization and execution
facts. It is not described as a verified raster or a completed visual review.

Data preparation, fitting, aggregation and inference belong to the research
analysis owner. Display transforms and annotations must remain traceable to
scientific inputs. Figure metadata cannot silently substitute different source
values or synthesize scientific evidence.

## Optional external image generation

`enhance_figure` is an optional non-evidence image upgrade. Its external-cost
limits remain two calls per request, up to three variants per call and a bounded
call timeout. An exhausted budget returns `budget_exhausted`, the budget facts,
`available_figure_id` and `available_files`. The original figure remains
available. Missing configuration does not consume an external generation call.
The limit is a resource control and never a quality failure of the original.
