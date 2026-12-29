# ScienceMate

**Agent for Science · 个人版** &nbsp; · &nbsp; [English](README.md) &nbsp; · &nbsp; [更新日志](https://github.com/IdeaHorizon/sciencemate/releases/latest) &nbsp; · &nbsp; [从源码运行](DEVELOPMENT.md)

ScienceMate 是一款桌面端科研智能体，能查文献、跑实验、画图和写论文。你可以从一个问题、一份数据或一篇已有的稿件开始，随时打开原始文件核对结论，中途调整目标，或另开研究分支试一种新方法。

**[下载 macOS 版](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-0.7.0-arm64.dmg)**（Apple Silicon） · **[下载 Windows 版](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-Setup.exe)**（x64） · [安装与校验](#安装与校验)

## 用研究分支复核结论

从 8 线程加到 16 线程，耗时中位数缩短了 **2 秒**，为什么跑完 5 次反而多用了 **20 秒**？打开原始 CSV，另开分支换个指标，再切回原会话对照两次分析。

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/walkthrough/zh-CN/workspace.png">
  <img src="docs/walkthrough/zh-CN/compare.webp" alt="在 ScienceMate 中对照曲线查看 runs.csv，创建独立研究分支比较平均耗时，再切回原会话核对中位数。">
</picture>

[**下载演示视频**](https://github.com/IdeaHorizon/sciencemate/raw/refs/heads/main/docs/walkthrough/zh-CN/compare.mp4)（约 30 秒，MP4，含局部放大） · [高清截图](docs/walkthrough/zh-CN/workspace.png) · [示例 CSV](docs/walkthrough/runs.csv)

*录制于个人版 v0.7.0 的实际界面。计时数据为模拟数据，文件和模型回复预先准备，视频省略了等待时间。*

## 用同一份数据试一次

1. **连接模型**。在首次设置或「设置 → 模型与密钥」里填写服务地址、模型名称，以及服务商要求的 API 密钥。
2. **新建项目**。打开「项目 → 新建项目」，填写名称，选择「创建并打开」。默认在本机运行，创建后自动进入第一个会话。
3. **附上数据**。下载 [`runs.csv`](https://raw.githubusercontent.com/IdeaHorizon/sciencemate/main/docs/walkthrough/runs.csv)，点击「添加文件」，把附件和下面的问题一起发出。

> 根据 runs.csv 画出各线程数的耗时中位数。从 8 线程加到 16 线程，能省多少时间？保留全部 5 次测量。

![输入框中的提问和本次发送的 runs.csv，下方可以选择审批模式和模型](docs/walkthrough/zh-CN/attach.png)

4. **保留原分析，换个问法**。点击会话顶部的分支图标，打开「研究工作区 → 创建独立研究分支」。在新会话里继续问。

> 改用平均耗时，保留 46 秒那次。8 和 16 线程，哪个跑完整批更快？

| 线程数 | 5 次耗时（秒） | 中位数 | 平均值 | 总用时 |
| ---: | --- | ---: | ---: | ---: |
| 8 | 20、21、20、19、20 | 20 秒 | 20 秒 | **100 秒** |
| 16 | 17、18、16、46、23 | **18 秒** | 24 秒 | 120 秒 |

在侧栏点回原会话，就能对照两次分析。这组数据说明了统计指标为什么会影响选择。仅凭这 5 次记录，还无法解释第 4 次为什么变慢，也不能推断你的机器上哪种配置更快。

## 在同一个项目里推进多项研究

一个**项目**对应所选机器上的一个 Git 仓库。项目里可以有多项**研究**，各自保存计划、实验和稿件。**会话**是你与智能体沟通的地方，多个会话可以接着做同一项研究。

| 想做什么 | 怎样操作 |
| --- | --- |
| 换个会话，接着改原稿 | 打开「研究工作区」，选中已有研究，点「新开会话继续」。 |
| 保留基线，试另一种方法 | 点「创建独立研究分支」，从选中研究的现有进度开始。 |
| 从头研究另一个问题 | 在消息里写明「新建一项研究」，同时附上材料。需要复用其他研究的文件时，指明来源和文件名。 |
| 核对结论的依据 | 点击回复中的文件，在右侧对照查看。「执行过程」显示具体步骤，「文件」和「成果」分别列出项目材料和交付物。 |
| 中途改变目标 | 在对话里明确说出新的要求。交付时，系统会按调整后的目标核对实际文件。 |

### 沿着这个问题继续研究

- **查文献**。在「科研资讯」里关注学科、期刊和学者。让 ScienceMate 找出哪些论文报告了总耗时，哪些只报告最快的一次，并标出每个数字的出处。
- **做实验**。提供自己的测试代码和时间预算，让 8 线程与 16 线程交替运行，保存原始日志，并在报告中同时列出支持和质疑加速效果的证据。
- **写论文**。要求用一张图和一段结果描述，区分典型耗时和整批耗时。独立编辑可以对照同一版校样检查图表与正文。定稿时，可以一起取回同一版本的 PDF 和源码包。

### 哪些决定需要你确认

输入框旁的审批模式对**项目内所有会话**生效。

| 模式 | 工作方式 |
| --- | --- |
| **协作** | 常规工作自动推进，关键研究决策和新增授权由你确认。 |
| **自主**（默认） | 常规决策由系统独立复核。遇到无法判断的选择或需要额外权限时再问你。 |
| **无人值守** | 在已有权限内尝试其他方案，无法继续时说明原因，不等待人工确认。 |
| **持续科研** | 交付阶段成果后继续检验和改进。不会新增授权，停止前会持续消耗模型和算力额度。 |

### 项目和计算放在哪里

- **本机**是默认选项。桌面应用自带 Python、Git、Shell 和 TeX 引擎。首次编译 PDF 需要联网下载 TeX 宏包和字体。
- **个人 Linux 服务器**可以在桌面端关闭后继续执行任务。在「设置 → 算力与环境」中通过 SSH 连接服务器，配置服务器上的模型。新建项目时选择服务器和根文件夹，重新连接后可以查看进度和结果。
- **模型服务单独选择**。保存的 API 密钥会在所选机器上加密存储。即使项目在本机运行，发送给外部模型的请求也可能包含提问、文件片段和工具输出。请根据研究数据的保密要求选择服务。

本仓库提供个人版源码和安装包。团队共用的组织服务器、账号和邀请功能属于专业版。

## 安装与校验

| 平台 | [个人版 v0.7.0](https://github.com/IdeaHorizon/sciencemate/releases/tag/v0.7.0) | 签名情况 |
| --- | --- | --- |
| macOS 13 及以上，Apple Silicon | 打开 [DMG](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-0.7.0-arm64.dmg)，将 ScienceMate 拖入「应用程序」。 | 使用临时签名，未经 Apple 公证。 |
| Windows 10 / 11，x64 | 运行 [ScienceMate-Setup.exe](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-Setup.exe)，默认安装到当前用户目录。 | 安装器未附 Authenticode 发布者签名。 |

首次打开时系统可能提示风险。请先用 [SHA256SUMS](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/SHA256SUMS) 核对安装包。应用内更新会验证更新清单的签名。

<details>
<summary>从终端安装</summary>

可以先下载并查看脚本，再运行。两个脚本都会核对安装包与发布页提供的校验值。

**macOS**（Apple Silicon）

```sh
curl -fsSL https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/install.sh -o install.sh
less install.sh
sh install.sh
```

**Windows**（PowerShell）

```powershell
Invoke-WebRequest https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/install.ps1 -OutFile install.ps1
notepad .\install.ps1
.\install.ps1
```

设置 `AFS_DRY_RUN=1` 可以先预览安装步骤。Windows 下设置 `AFS_SILENT=1` 可静默安装且不启动应用，`AFS_INSTALL_DIR` 可指定安装目录。

</details>

## 更新与排查

等当前任务结束后，打开「设置 → 关于与更新」检查更新。部分版本需要重新安装桌面应用。个人远程运行环境请等服务器任务空闲后单独更新。

- **会话出错**时，从会话菜单选择「下载诊断摘要」，查看版本、标识和近期事件索引。若导出失败，请先点「一键下载诊断报告」再刷新。「下载诊断包（含对话）」可能包含研究内容、文件路径和工具结果。
- **应用无法启动**时，解压 [离线诊断工具](https://github.com/IdeaHorizon/sciencemate/releases/download/v0.7.0/ScienceMate-Offline.zip)，用浏览器打开 `ScienceMate-Diagnostics.html`。选择相关日志，在本机预览报告。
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

---

[开发与测试](DEVELOPMENT.md) · [全部版本](https://github.com/IdeaHorizon/sciencemate/releases) · [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0) · 随包第三方组件声明正在整理中。
