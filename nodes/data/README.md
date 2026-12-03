# Data node

Data prepares the scientific inputs and files requested by its caller. It uses
the ordinary framework loop. Plans, specialist generation adapters and review
methods are optional tools, not permission to read, compute, save or deliver.
Caller quantities, units, scope and unknowns remain authoritative.

## Computation and handoff

Read original project files and upstream artifacts. `execute_preprocessing_python`
runs bounded real code; public acquisition uses `data_web_search` and
`data_web_download`. Domain adapters can be used when their capabilities match
the requested files. A failed adapter must leave existing useful evidence
available; it does not authorize a new research scope or invented inputs.

`deliver_data` publishes actual file bytes and hashes. Its `data_file_delivery`
record has schema version 1, an inventory of available files, their original
source paths and disclosed findings. A report without materialized files is a
document rather than a dataset. Dataset publication is not scientific
certification: failed and unperformed checks stay visible, and quality remains
unverified. Ending without explicit registration records an observation rather
than automatically changing a successful task outcome into failure.

Experiment consumes the real inventory and rechecks hashes. Original source
names map to delivered paths through `file_bindings`; a content-hash prefix is
not a missing scientific asset. Missing or changed bytes remain factual errors.
No legacy review receipt, synthetic lineage or approval package is required for
this ordinary delivery format.

## Work files and runtime controls

Data computations, generated writers, meshes, downloaded inputs, package
staging and review scratch use one per-run business directory:

`<working_directory>/.data_node_work/<run_id>/`

The shared helper is `nodes.data.workspace.work_root`. A project-bound run uses
its Data workspace; a standalone run uses the framework's normal output
workspace. Separate run namespaces prevent concurrent Data calls from sharing
a staging directory. Model code writes only this normal workspace or explicit
scratch, with the same OS boundary as other scientific tools.

The runtime owns approval, checkpoint, ledger and execution control records.
They stay under runtime control and are not Data computation working directories.
An explicitly supplied Python environment is bound by the runtime for reading;
Data code does not install packages or alter that environment.

Old `<state.root>/.data_node_work` inputs remain readable through explicit source
paths and download lookup fallback. New generation and review work never rewrites
or cleans up that legacy directory. Existing source files can be consumed or
copied into the new work area without widening write authority.
