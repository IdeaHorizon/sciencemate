# ScienceMate · 安装与排查

[返回首页](../../README.zh-CN.md) · [English](install.md)

## 安装与校验

| 平台 | [下载个人版](https://github.com/IdeaHorizon/sciencemate/releases/latest) | 签名情况 |
| --- | --- | --- |
| macOS 13 及以上，Apple Silicon | 在[发布页](https://github.com/IdeaHorizon/sciencemate/releases/latest)下载并打开以 `-arm64.dmg` 结尾的文件，将 ScienceMate 拖入「应用程序」。 | 使用临时签名，未经 Apple 公证。 |
| Windows 10 / 11，x64 | 运行 [ScienceMate-Setup.exe](https://github.com/IdeaHorizon/sciencemate/releases/latest/download/ScienceMate-Setup.exe)，默认安装到当前用户目录。 | 安装器未附 Authenticode 发布者签名。 |

首次打开时系统可能提示风险。请先用 [SHA256SUMS](https://github.com/IdeaHorizon/sciencemate/releases/latest/download/SHA256SUMS) 核对安装包。应用内更新会验证更新清单的签名。

<details>
<summary>从终端安装</summary>

可以先下载并查看脚本，再运行。两个脚本都会核对安装包与发布页提供的校验值。

**macOS**（Apple Silicon）

```sh
curl -fsSL https://github.com/IdeaHorizon/sciencemate/releases/latest/download/install.sh -o install.sh
less install.sh
sh install.sh
```

**Windows**（PowerShell）

```powershell
Invoke-WebRequest https://github.com/IdeaHorizon/sciencemate/releases/latest/download/install.ps1 -OutFile install.ps1
notepad .\install.ps1
.\install.ps1
```

设置 `AFS_DRY_RUN=1` 可以先预览安装步骤。Windows 下设置 `AFS_SILENT=1` 可静默安装且不启动应用，`AFS_INSTALL_DIR` 可指定安装目录。

</details>

## 更新与排查

等当前任务结束后，打开「设置 → 关于与更新」检查更新。部分版本需要重新安装桌面应用。个人远程运行环境请等服务器任务空闲后单独更新。

- **会话出错**时，从会话菜单选择「下载诊断摘要」，查看版本、标识和近期事件索引。若导出失败，请先点「一键下载诊断报告」再刷新。「下载诊断包（含对话）」可能包含研究内容、文件路径和工具结果。
- **应用无法启动**时，解压 [离线诊断工具](https://github.com/IdeaHorizon/sciencemate/releases/latest/download/ScienceMate-Offline.zip)，用浏览器打开 `ScienceMate-Diagnostics.html`。选择相关日志，在本机预览报告。
- **[公开反馈问题](https://github.com/IdeaHorizon/sciencemate/issues/new)**时，请提供操作系统、版本、复现步骤和脱敏后的错误码。请勿公开密钥、日志、诊断包或未公开的研究材料。

<details>
<summary>本机数据目录和自检命令</summary>

macOS 默认数据目录是 `~/.harness-framework/`，Windows 是 `%LOCALAPPDATA%\afs\`。目录下包含 `db.sqlite`、`logs/backend.log` 和默认项目存储目录。自选根文件夹或使用远程服务器的项目，请到相应位置查看。

**macOS**

```sh
"/Applications/ScienceMate.app/Contents/Resources/python/bin/python3" -m app.launcher doctor
```

**Windows**（默认安装位置）

```powershell
Set-Location "$env:LOCALAPPDATA\Programs\ScienceMate"
& ".\Resources\python\python.exe" -B -m app.launcher doctor
```

</details>
