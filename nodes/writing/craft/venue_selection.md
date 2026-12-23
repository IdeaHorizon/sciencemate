# Choose the real format and target

First distinguish a new paper, focused edit, read-only assessment and venue
conversion. Keep an existing native project for ordinary editing. For an explicit
conversion preserve the original, create the target working version and transfer
the complete argument/assets; an empty target template is not a converted paper.

Use list_manuscript_formats and prepare_manuscript_format for new supported TeX
projects. The latter installs actual versioned class/style/bibliography resources
and selects one real entry shared by reading, compilation, review and export.
Write to the returned section_paths, even for a partial paper. Pass columns
for the requested body layout and journal_option for the class variant.
For elsarticle use 5p or 3p with columns=2 for double columns. Preprint and
review are single-column. Resolve needs_selection before building. For existing
sources use configure_manuscript_project. A standalone .tex import copies only
that file; use the full directory or ZIP for a paper with dependencies.

A named venue/URL needs the exact journal or conference, article type, applicable
year/track, stage and anonymity. Read official instructions with web_fetch;
web_search locates the official page when necessary. Follow the links relevant to
this task, not every journal in the catalog. Nature-level quality alone is not a
request to submit to Nature. With no target use a neutral working manuscript.

Distinguish requirements, recommendations and unknowns, retaining source URL and
scope. A current initial-submission exemption can differ from a general format
page. Do not silently merge conflicting rules or apply accepted-paper rules to
initial review. User templates are the format input; the target's actual rules
are the compliance basis. Point out a consequential conflict and continue work
unaffected by it. Ask only when the user's choice is actually necessary.

Use complete resources rather than retyping style files from web text.
fetch_manuscript_resource downloads actual public HTTPS assets into a new
paper-local path without execution. Import a source ZIP with
configure_manuscript_project and inspect ambiguous entries.
record_manuscript_target retains applicable sourced rules without replacing an
existing project. A published PDF is a visual reference, not the current author
template. Match the bibliography and citation commands to the class. In
natbib author–year mode, use \citet{key} as the subject or \citep{key} for a
parenthetical citation. Check the rendered sentence for a repeated author name.
Inspect current target rules before formal delivery; keep one resource version
within a run. A fetched template or clean compilation is not certification.
Sample authors, affiliations, references, results and declarations are examples,
never facts about this study. Read the original user request for how to handle
missing metadata. When identities were not supplied, leave author and affiliation
fields unset and explain what is missing in delivery notes. Use the venue's own
anonymized mode when applicable. Insert fill-in fields only for a user-requested
fillable template. Check the rendered title block, not just the starter source.

Word templates need native DOCX editing, fields/equations/style preservation and
actual page inspection. A reference DOCX conversion alone does not support an
arbitrary Word template. Use only available verified capabilities, disclose exact
unsupported combinations, and preserve the user's original file.
