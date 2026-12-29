# ScienceMate · Installation and troubleshooting

[Back to ScienceMate](../../README.md) · [简体中文](install.zh-CN.md)

## Installation

| Platform | [Download Personal](https://github.com/IdeaHorizon/sciencemate/releases/latest) | Publisher information |
| --- | --- | --- |
| macOS 13+, Apple Silicon | Download the file ending in `-arm64.dmg` from the [release page](https://github.com/IdeaHorizon/sciencemate/releases/latest), open it and drag ScienceMate to Applications. | Ad hoc signed, without Apple notarization. |
| Windows 10 or 11, x64 | Run [ScienceMate-Setup.exe](https://github.com/IdeaHorizon/sciencemate/releases/latest/download/ScienceMate-Setup.exe). The default installation is per user. | No Authenticode publisher signature. |

Your OS may warn on first launch. Check the installer against [SHA256SUMS](https://github.com/IdeaHorizon/sciencemate/releases/latest/download/SHA256SUMS) before opening it. The app verifies updates using a signed manifest.

<details>
<summary>Install from a terminal</summary>

Download and review the script before running it. Both scripts check the installer against the release checksums.

**macOS** (Apple Silicon)

```sh
curl -fsSL https://github.com/IdeaHorizon/sciencemate/releases/latest/download/install.sh -o install.sh
less install.sh
sh install.sh
```

**Windows** (PowerShell)

```powershell
Invoke-WebRequest https://github.com/IdeaHorizon/sciencemate/releases/latest/download/install.ps1 -OutFile install.ps1
notepad .\install.ps1
.\install.ps1
```

For a dry run, set `AFS_DRY_RUN=1`. On Windows, `AFS_SILENT=1` installs without launching the app. Use `AFS_INSTALL_DIR` to choose an installation directory.

</details>

## Updates and troubleshooting

Check **Settings → About & updates** when active tasks have finished. Some updates require a new installer. Update personal remote runtimes separately when their jobs are idle.

- **A session failed** — open its menu and choose **Diagnostics summary** for version, IDs and event headers. If the export fails, select **Download quick diagnostics** before refreshing. **Diagnostics with chat** can include research content, paths and tool results.
- **The app won't start** — unzip the [offline diagnostics tool](https://github.com/IdeaHorizon/sciencemate/releases/latest/download/ScienceMate-Offline.zip) and open `ScienceMate-Diagnostics.html` in a browser. Select the relevant logs and review the report locally.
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
