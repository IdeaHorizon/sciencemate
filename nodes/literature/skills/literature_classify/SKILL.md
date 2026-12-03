---
name: literature_classify
description: Optionally organize retrieved papers into useful themes while preserving source identity and the distinction between abstract-level grouping and inspected evidence.
applies_when:
  - Retrieved papers need thematic organization for the actual task
  - A field overview would benefit from identifying related methods or findings
tools_used:
  - classify_papers
  - archive_papers
  - save_artifact
expected_outcome: Useful thematic organization with actual sources and explicit coverage limitations
status: draft
---
# Organizing literature

Use the actual retrieved papers and retain stable external identifiers, original
metadata, retrieval provenance and full-text availability. Do not invent papers
or authors or replace the user's scientific distinctions with model clusters.

Group by the dimension that helps answer the question, such as mechanism,
method, population, measurement or disagreement. Use classify_papers when useful,
or organize a small or heterogeneous collection directly. There is no minimum
paper count, cluster count or number of papers per theme. A singleton or an
unclassified paper may contain the decisive contrary evidence.

Inspect grouping errors and distinguish independent studies from multiple
publications using one dataset. Abstract-level similarity is a navigation aid;
it does not establish that the paper supports a scientific claim. Read the
relevant original passage for claims that matter to the answer.

Save a useful focused evidence package or an actual broad survey/index as the
task needs. archive_papers is a convenient index serializer, not an admission
step. Author/concept networks and KB ingestion are optional downstream uses.
Missing authors or inaccessible text stay unknown. Do not run repeated
classification, author wiring or artifact-signoff cycles to permit completion.
