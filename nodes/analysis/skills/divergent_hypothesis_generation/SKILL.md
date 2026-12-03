---
name: divergent_hypothesis_generation
description: Compare plausible explanations and research directions when the scientific question benefits from alternatives. This is an optional reasoning method, not a pipeline or approval requirement.
applies_when:
  - Existing interpretations overlook a plausible competing mechanism
  - A new research direction needs comparison against the closest prior work
  - The user asks for alternative explanations or hypotheses
tools_used:
  - read_artifact
  - read_reference_paper
  - search_kb
  - get_kb_record
  - get_research_goal
  - cluster_hypothesis_candidates
  - evolve_hypothesis
  - write_scratchpad
  - audit_hypothesis_vs_conclusions
expected_outcome: A scientifically justified direction or a clear account of unresolved alternatives, at the scope requested
status: draft
relevant_concepts: []
---
# Exploring scientific alternatives

Read the actual question, relevant original evidence and explicit constraints.
Separate what previous studies established from what remains uncertain. Literature
classifications and model suggestions do not replace the user's definitions.

Generate alternatives only where they could change the scientific conclusion or
next experiment. Useful routes include competing mechanisms, boundary conditions,
a disagreement between independent findings, an alternative measurement model,
or a prediction that distinguishes plausible explanations. The number of
candidates follows the problem; exploration may produce no hypothesis at all.

For each useful alternative explain the evidence, assumptions, predicted outcome,
closest prior work and a discriminating observation. Preserve adverse evidence,
replication value and genuinely unknown feasibility. Do not manufacture different
sources, thresholds or mechanisms to fill a quota. If the evidence cannot yet
distinguish alternatives, state that uncertainty and propose the most informative
next action.

Use clustering to remove real duplication or evolution to address a specific
weakness when useful. These tools need not run in sequence or in repeated rounds.
Choose on scientific merit and the requested constraints, not an innovation score.
A conclusion audit can reveal a restated finding; its observations are evidence
for revision, not permission to save, preregister or finish.

Save the useful reasoning in a normal plan or analysis artifact. Record genuine
prospective commitments when confirmatory work calls for them, preserving the
history of amendments. Update research state only when something meaningful
changed. No score, minimum candidate count, mandatory audit bundle, copied
credential, version increase or passed=true report is needed to deliver the work.
