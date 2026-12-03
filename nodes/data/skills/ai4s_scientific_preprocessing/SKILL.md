---
name: ai4s_scientific_preprocessing
description: Prepare scientific inputs from actual sources, perform justified transformations, and deliver files with provenance and honest quality findings.
node_type: data
status: validated
tools_used: [read_file, execute_preprocessing_python, data_web_search, data_web_download, prepare_scientific_mesh, deliver_data]
---

# Scientific data preparation

Understand the caller's actual task, known parameters, inputs and intended use. Read the source files. A plan, review score or manifest is not permission to begin work. Use the ordinary tool loop and choose the smallest useful next action.

Preserve units, coordinates, independent units, variable definitions, parameter sources and input identity. Unknown information remains unknown. Do not invent measurements or scientific settings, alter research scope, or rewrite preregistration to fit an output. Important ambiguity can justify a specific question; a failed internal planning or JSON call cannot.

Use real parsers and computations for inspections and transformations. execute_preprocessing_python performs bounded scoped execution and can bind the caller's supplied runtime. Domain adapters remain useful when their actual inputs are available; they are not mandatory stages. Public search and download can fill a concrete evidence gap without an approved planning document. Keep source URLs, hashes and transformations identifiable.

Check the properties relevant to the intended use, preserving both failed and unperformed checks. Do not require every data type to supply a mesh contract or force a simple conversion through analyst/designer/critic stages. A scientific assertion needs evidence, not an empty all-pass checklist.

A query, inspection, comparison or read-only check may finish with a direct answer citing existing source paths and unresolved findings. If no new files or dataset records are requested, do not call deliver_data just to return existing inputs or finish; no registration is required.

Use deliver_data only for a requested persistent file or report delivery. It writes: supplied files are copied into Data's delivery directory, a manifest is written, and a dataset record (or preprocessing_document record without materialized files) is created. Passing original sources therefore creates persistent outputs; it is not a link-only return. For that requested delivery, explain unresolved findings and use partial/failed where appropriate. Byte identity is not scientific certification. If an adapter cannot run, retain original material and report the specific missing capability rather than discarding the whole handoff.
