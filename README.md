# ScienceMate

**Agent for Science · Personal edition** &nbsp; · &nbsp; [简体中文](README.zh-CN.md) &nbsp; · &nbsp; [Release notes](https://github.com/IdeaHorizon/sciencemate/releases/latest) &nbsp; · &nbsp; [Run from source](DEVELOPMENT.md)

ScienceMate is a desktop research agent that searches the literature, runs experiments and drafts manuscripts. Start with a question, a dataset or an existing paper. Inspect the files behind an answer, redirect work in progress or test a different method in a separate branch.

**[Download for macOS](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-0.7.0-arm64.dmg)** (Apple Silicon) &nbsp; · &nbsp; **[Download for Windows](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-Setup.exe)** (x64) &nbsp; · &nbsp; [Installation and checksums](#installation)

## Check a result in a research branch

Switching from 8 to 16 threads cuts the median runtime by **2 seconds**. Why does the full batch take **20 seconds longer**? Open the raw CSV, try a different metric in a new branch and compare both answers.

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/walkthrough/en/workspace.png">
  <img src="docs/walkthrough/en/compare.webp" alt="In ScienceMate, open runs.csv beside the chart, create an independent research branch, compare mean runtimes and return to the original median analysis.">
</picture>

[**Download the walkthrough**](https://github.com/IdeaHorizon/sciencemate/raw/refs/heads/main/docs/walkthrough/en/compare.mp4) (30 s MP4 with close-ups) · [Full-resolution screenshot](docs/walkthrough/en/workspace.png) · [Sample CSV](docs/walkthrough/runs.csv)

*Recorded in the v0.7.0 Personal interface with synthetic timings, prepared files and scripted model replies. The video skips waiting time.*

## Try it with the same data

1. **Connect a model** during setup or in **Settings → Models & keys**. Enter the endpoint, model name and an API key if your provider requires one.
2. Choose **Projects → New project**, give it a name and select **Create and open**. ScienceMate opens the first session on this computer by default.
3. Download [`runs.csv`](https://raw.githubusercontent.com/IdeaHorizon/sciencemate/main/docs/walkthrough/runs.csv), choose **Add a file** and send the request below with the attachment.

> Plot the median runtime for each thread count in runs.csv. How much time do we save by going from 8 to 16 threads? Keep all five trials.

![The CSV attached to the request, with the approval mode and model beside the composer](docs/walkthrough/en/attach.png)

4. Open **Research workspace** (the branch icon in the session header) → **Create independent research branch**. In the new session, ask a different question about the same measurements.

> Use the mean and keep the 46 s run. Which finishes the batch sooner, 8 or 16 threads?

| Threads | Five runtimes (s) | Median | Mean | Batch total |
| ---: | --- | ---: | ---: | ---: |
| 8 | 20, 21, 20, 19, 20 | 20 s | 20 s | **100 s** |
| 16 | 17, 18, 16, 46, 23 | **18 s** | 24 s | 120 s |

Select the original session in the sidebar to check the first answer. The sample shows why the choice of metric matters. It does not explain the slow trial or predict performance on your hardware.

## Keep working on a study

A **project** is a Git repository on the machine you choose. It can hold several **studies**, each with its own plans, experiments and manuscripts. A **session** is a conversation about the work. Several sessions can continue the same study.

| What you want to do | Where to start |
| --- | --- |
| Pick up a draft in a fresh conversation | Open **Research workspace**, select the study and choose **Continue in a new session**. |
| Test another method while keeping the baseline | Choose **Create independent research branch**. The new branch starts from the selected study. |
| Start a separate question | Say “Start a new study” and attach its inputs in the same message. Name any material you want to reuse from another study. |
| Check a claim | Open a linked file beside the conversation. Use **Run details** to inspect the steps, **Files** for project materials and **Outputs** for deliverables. |
| Change the goal | State the new goal in chat. Delivery checks compare the files with the revised request. |

### Take the question further

- **Literature.** Follow fields, journals and authors in **Feed**. Ask which papers report total runtime and which only report the fastest trial. Request the source for each number.
- **Experiments.** Give ScienceMate your benchmark code and a time budget. Ask it to alternate 8- and 16-thread runs, save the raw logs and report evidence both for and against the apparent speedup.
- **Manuscript.** Ask for a figure and a Results paragraph that distinguish typical runtime from batch time. An independent editor can check figures against the text on the same proof. Request the PDF and matching source archive together.

### Choose how often to be consulted

The approval mode beside the message box applies to **all sessions in the project**.

| Mode | What happens |
| --- | --- |
| **Assisted** | You confirm key research decisions and new permissions. Routine work continues. |
| **Autonomous** (default) | Routine decisions get an independent check. ScienceMate asks about ambiguous choices or extra permissions. |
| **Unattended** | ScienceMate tries alternatives within existing permissions and reports what blocked it if it cannot continue. |
| **Continuous research** | ScienceMate keeps testing and improving results after delivery. It continues to use model and compute quotas until stopped, without granting extra permissions. |

### Choose where work runs

- **This computer** is the default. The desktop app bundles Python, Git, a shell and the TeX engine. The first PDF build needs internet access for TeX packages and fonts.
- **Your Linux server** can keep working after you close Desktop. In **Settings → Compute & runtimes**, connect over SSH and configure the server's model. Choose that server and a root folder when creating a project. Reconnect to check progress and retrieve results.
- **Model access** is a separate choice. Saved API keys are encrypted on the selected machine. Requests to a hosted model can include prompts, file excerpts and tool output even when the project runs locally. Choose an endpoint suitable for your research data.

This repository contains the Personal edition. Shared organization servers, accounts and invitations belong to the Professional edition.

## Installation

| Platform | [v0.7.0 Personal](https://github.com/IdeaHorizon/sciencemate/releases/tag/v0.7.0) | Publisher information |
| --- | --- | --- |
| macOS 13+, Apple Silicon | Open the [DMG](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-0.7.0-arm64.dmg) and drag ScienceMate to Applications. | Ad hoc signed, without Apple notarization. |
| Windows 10 or 11, x64 | Run [ScienceMate-Setup.exe](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-Setup.exe). The default installation is per user. | No Authenticode publisher signature. |

Your OS may warn on first launch. Check the installer against [SHA256SUMS](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/SHA256SUMS) before opening it. The app verifies updates using a signed manifest.

<details>
<summary>Install from a terminal</summary>

Download and review the script before running it. Both scripts check the installer against the release checksums.

**macOS** (Apple Silicon)

```sh
curl -fsSL https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/install.sh -o install.sh
less install.sh
sh install.sh
```

**Windows** (PowerShell)

```powershell
Invoke-WebRequest https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/install.ps1 -OutFile install.ps1
notepad .\install.ps1
.\install.ps1
```

For a dry run, set `AFS_DRY_RUN=1`. On Windows, `AFS_SILENT=1` installs without launching the app. Use `AFS_INSTALL_DIR` to choose an installation directory.

</details>

## Updates and troubleshooting

Check **Settings → About & updates** when active tasks have finished. Some updates require a new installer. Update personal remote runtimes separately when their jobs are idle.

- **A session failed** — open its menu and choose **Diagnostics summary** for version, IDs and event headers. If the export fails, select **Download quick diagnostics** before refreshing. **Diagnostics with chat** can include research content, paths and tool results.
- **The app won't start** — unzip the [offline diagnostics tool](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-Offline.zip) and open `ScienceMate-Diagnostics.html` in a browser. Select the relevant logs and review the report locally.
- **[Report an issue](https://github.com/IdeaHorizon/sciencemate/issues/new)** with your OS, version, reproduction steps and redacted error codes. Keep credentials, logs, diagnostic archives and private research out of public issues.

<details>
<summary>Local data and self-check commands</summary>

The default data root is `~/.harness-framework/` on macOS and `%LOCALAPPDATA%\afs\` on Windows. It contains `db.sqlite`, `logs/backend.log` and the default project storage. Check your chosen project folder or remote server if you changed the location.

**macOS**

```sh
"/Applications/ScienceMate.app/Contents/Resources/python/bin/python3" -m app.launcher doctor
```

**Windows** (default installation)

```powershell
Set-Location "$env:LOCALAPPDATA\Programs\ScienceMate"
& ".\Resources\python\python.exe" -B -m app.launcher doctor
```

</details>

---

[Development and tests](DEVELOPMENT.md) · [All releases](https://github.com/IdeaHorizon/sciencemate/releases) · [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0) · Third-party notices for bundled components are in preparation.
