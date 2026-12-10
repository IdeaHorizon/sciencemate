---
name: computational_workflow_design
description: Design an executable computational study with traceable methods, assumptions, uncertainty and resource use. Representations and diagnostics are optional aids.
applies_when:
  - A computational or simulation study needs an executable plan
  - A consequential modeling choice or dependency is unclear
  - Results from different computational steps need a justified comparison
tools_used:
  - stage_analysis_draft
  - validate_analysis_outputs
  - save_artifact
  - write_scratchpad
  - read_reference_paper
  - search_kb
expected_outcome: A feasible, scientifically justified plan with actual dependencies and limitations
status: draft
relevant_concepts: []
---
# Designing a computational study

Start with the observable, scientific question and relevant error sources.
Choose a sufficient model and explain the consequential domain, resolution,
boundary, method and approximation choices from evidence or an explicit pilot.
Do not copy example parameters or invent threshold precision for a template.

Describe the work at a level that another researcher can execute: input identity,
actual dependencies, method and important settings, outputs, uncertainty and the
comparison or interpretation each step supports. Use prose, a table, a dependency
graph or their combination as useful; none is a required output shape.

When stages change representation, scale or boundary conditions, explain the
transformation and its scientific implications. Comparisons need compatible
quantities, independent units or a justified pairing, denominators and handling
of missing or failed cases. If those are unresolved, retain the uncertainty
instead of producing a superficially comparable number.

Check that compute, data, software and human work are actually available within
the requested budget. Propose a concrete alternative when they are not. Collect
resource use at the level required by the scientific question; avoid accounting
proxies that double-count parent and child usage or confuse cumulative counters
with actual cost.

For a targeted workflow check, stage the draft and pass the returned path to
`validate_analysis_outputs(workflow_source={"draft_path": staged_file})`. It returns the
digest of the bytes inspected. Publish the selected version explicitly using `save_artifact`.

Optional code audits can identify inconsistencies. Repair consequential issues
where possible, or save the current plan with specific limitations and next
steps. Audit success, named headings, a particular table, a diagram or a
passed=true validation is not permission to save or finish.
