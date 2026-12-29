# ScienceMate

**Agent for Science · Personal edition**　[简体中文](README.zh-CN.md) · [Download](https://github.com/IdeaHorizon/sciencemate/releases/latest) · [Quick start](#quick-start) · [Watch the demos](#watch-the-demos) · [Run from source](DEVELOPMENT.md)

**ScienceMate is a desktop research agent.** Start with an open question, a dataset, an existing codebase or a half-written paper. ScienceMate can search the literature, design a comparison, write and run code, analyze the results and deliver figures, a report or a manuscript with its source files.

You work with one lead agent. It reads the materials you already have, handles straightforward requests directly and calls in specialist agents when needed. You can ask it to check a single citation or follow a study over many sessions, revisiting the plan as new evidence comes in.

![ScienceMate shows a simulation plot, its interpretation and source files beside the sequence of analysis, experiment, review and writing steps.](docs/guide/en/overview.png)

*In this example, the agent returns to analysis after checking the simulation and finds that the data cannot establish a precise critical temperature. The conversation and execution history are scripted.*

## What can you ask ScienceMate to do?

| Research task and example request | What the agent can deliver |
| --- | --- |
| **Literature review**<br>Why do these papers disagree about the same method? | Original sources, differences in study design, counterevidence and gaps in coverage. |
| **Research design**<br>What two mechanisms could explain this anomaly? Design one test that distinguishes them. | Testable hypotheses, controls, predicted outcomes and decision criteria set in advance. |
| **Data preparation and observation**<br>Combine records from three stations. Check the units, gaps and conflicting readings. | Cleaned data, source locations, exclusions and unresolved discrepancies. |
| **Experiments and replication**<br>Reproduce the baseline, then disable one component at a time. Keep the failed runs. | Runnable code, parameters, raw measurements, logs and deviations from the plan. |
| **Theory and proofs**<br>Where does this proof use independence? Find a counterexample without it. | A derivation, its assumptions, counterexamples or the remaining gap in the proof. |
| **Analysis and visualization**<br>Recalculate the effect by batch. Plot uncertainty and label the sample sizes. | A summary table, editable figures, plotting code and limits on the interpretation. |
| **Independent review**<br>Check this draft against the raw results. Which claim is most vulnerable? | Specific objections, evidence locations, the scope of the review and suggested tests. |
| **Writing and editing**<br>Apply the journal template and check that the numbers agree across figures and text. | A revised paper, figures, references and a PDF with its matching LaTeX source archive. |

## Quick start

1. **Install the desktop app.** Download the `-arm64.dmg` for macOS 13+ on Apple Silicon or `ScienceMate-Setup.exe` for Windows 10 or 11 on x64 from [Releases](https://github.com/IdeaHorizon/sciencemate/releases/latest). Check the [signing and checksum notes](docs/guide/install.md) before opening it.
2. **Connect a model.** During setup or in **Settings → Models & keys**, choose a provider and enter the model name and any required API key. For a local or self-hosted model, supply its OpenAI-compatible endpoint ending in `/v1`.
3. **Create a project.** Select **+** beside **Projects**, enter a name and choose **Create and open**. The first session opens on your computer by default.
4. **Give the agent a task.** Ask a question directly or use **Add a file** to attach your materials. Describe the output you need, the compute budget and any steps you want to approve first.

To try it without your own files, attach this [sample CSV](https://raw.githubusercontent.com/IdeaHorizon/sciencemate/main/docs/guide/ising/magnetization.csv) and send the following request.

> These are simulations of a 32 × 32 lattice, with four runs per temperature. Average mean_abs_m at each temperature and plot the curve. Keep the raw data. What does the curve show? Can these data alone establish the critical temperature? Do not run new simulations.

## Watch the demos

Expand any clip to watch it here. The recordings use the app built from this repository and [locally simulated data](docs/guide/ising/). The files, model replies and execution history were prepared for the demo. Waiting time is trimmed. Actual steps and results depend on the model, inputs and permissions.

### 1. Set the task and permissions

Choose **Assisted** beside the message box to review key decisions. Attach the measurements and send them with your question. Once the agent responds, open the linked files to check the numbers.

<details>
<summary>▶ Choose an approval mode, attach a CSV and see the result (21 s)</summary>

![Select Assisted in a new session, attach the measurements, ask a question and inspect the chart and its limitations.](docs/guide/en/start.webp)

[Download the MP4 with close-ups](https://github.com/IdeaHorizon/sciencemate/raw/refs/heads/main/docs/guide/en/start.mp4)

</details>

### 2. See why the plan changed

**Run details** shows each specialist's task, tools and results. Open **Decisions & pivots** to see the options and the choice made. When the study covers just one lattice size, for example, you can request additional sizes or ask for a report that states the limitation.

<details>
<summary>▶ Follow the handoff between agents and inspect a decision (16 s)</summary>

![Open the node flow and trace a decision from analysis to experiment and back to analysis.](docs/guide/en/trace.webp)

[Download the MP4 with close-ups](https://github.com/IdeaHorizon/sciencemate/raw/refs/heads/main/docs/guide/en/trace.mp4)

</details>

### 3. Check the revisions against the review

An independent reviewer checks a specific version for gaps in the evidence. The writer and academic editor can then revise the manuscript. Open the files linked in chat and switch between drafts to see which results stayed and which claims changed.

![The review lists the disputed claim, data checks and figure caption beside the revised research note.](docs/guide/en/manuscript.png)

<details>
<summary>▶ Compare the first draft, review and revised report (15 s)</summary>

![Open the original draft from the review, then check the figure and conclusion in the revised report.](docs/guide/en/review.webp)

[Download the MP4 with close-ups](https://github.com/IdeaHorizon/sciencemate/raw/refs/heads/main/docs/guide/en/review.mp4)

</details>

## Choose how much to delegate

The approval mode applies to **all sessions in a project**. Ask “Status?” during a run or say “Next turn, plot the residuals” to queue a follow-up. You can also add constraints, redirect the study or stop work. **Settings → Usage** shows token consumption and known costs.

| Mode | When you get involved |
| --- | --- |
| **Assisted** | You confirm key research decisions and new permissions. Routine work continues. |
| **Autonomous** (default) | Routine decisions get an independent check. The agent asks about ambiguous choices or extra permissions. |
| **Unattended** | The agent tries alternatives within existing permissions and reports blockers without waiting for a reply. |
| **Continuous research** | The agent explores other directions when blocked and keeps testing results after delivery. It uses model and compute quotas until stopped, within existing permissions. |

## Continue a study across sessions

- **Projects and versions.** Each project is a Git repository on the machine you choose. It can hold multiple studies. Check inputs in **Files**, inspect edits in **Changes** and retrieve deliverables in **Outputs**. To try a new method while preserving the baseline, open **Research workspace** in the session header and create an independent research branch.
- **Progress and memory.** Use **Progress** to check tasks and **Memory** to revisit project knowledge. Background curation in **Settings → Knowledge base** can index selected evidence and flag disagreements. To pick up a study, select it in **Research workspace** and choose **Continue in a new session**.
- **Personal and project instructions.** Set language, citation style and evidence standards in **Settings → Instructions** for new sessions. Use **Project settings** for instructions that apply only to that project.

<details>
<summary>See an example asking the agent to retain failed controls and reproduction commands</summary>

![Personal instructions with language, citation style, evidence standards and standing instructions.](docs/guide/en/personal.png)

</details>

### Teach specialists a reusable method

If you compare baselines, metrics, sample sources and conflicting evidence in every literature review, save that procedure as a skill. Open the sample [SKILL.md](docs/guide/en/evidence-table/SKILL.md) and choose **Download raw file**. In **Project settings → Project skills**, click **Import skill**, choose the file, select **Literature review** and **Analysis**, then save. The skill becomes available the next time those nodes run.

<details>
<summary>See how to assign the evidence table skill to two specialists</summary>

![The evidence-table skill is enabled for the Analysis and Literature review nodes in Project skills.](docs/guide/en/skills.png)

</details>

## Models, compute and data

- **Model choice.** Connect DeepSeek, Kimi, OpenAI, a compatible endpoint or a local model server. Use the model picker beside the message box to change the session model or set the project default.
- **On your computer.** The desktop app bundles Python, Git, a shell and a TeX engine. The first PDF build needs internet access to download TeX packages and fonts. Open **Compute** to see available CPUs, memory, storage and GPUs.
- **On a remote machine.** For long runs, connect a personal Linux server over SSH in **Settings → Compute & runtimes** and configure the model on that server. Choose the server and root folder when creating a project. Remote work can continue after you close the desktop app. Reconnect to check progress and retrieve results.
- **What leaves the machine.** Saved API keys are encrypted on the selected machine. Even for a local project, requests to an external model can include prompts, file excerpts and tool output. Choose a model service appropriate for your data.

This repository contains the Personal edition and the research agent source. Developers can also [run the agent from the command line](DEVELOPMENT.md#use-the-harness-on-its-own).

[Installation, updates and troubleshooting](docs/guide/install.md) · [Development and tests](DEVELOPMENT.md) · [Report an issue](https://github.com/IdeaHorizon/sciencemate/issues/new) · [All releases](https://github.com/IdeaHorizon/sciencemate/releases) · [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)

Third-party notices for bundled components are in preparation. Please remove credentials, logs and unpublished research from public issue reports.
