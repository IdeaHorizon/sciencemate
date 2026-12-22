# Writing

日常路径：**收材料和模板 → 在副本里写 → 有缺图才派图 → 交 PDF 和源码**。主笔不自行画图。
完整稿由 `_reviewer` 独立审读。附件、引用和排版由 Writing 返修；重大意见不等于需要重算。
审读明确转交 Analysis、有证据反驳稿中论断，或本轮重大科学异议列明依据、影响及受影响的用途时，交 Analysis 核查。作者也能主动咨询。同一委托、问题及证据版本可复用已核实的答复。
需等图时，在原位置放 `\WritingFigurePending{fig:key}`，图题和 `\label{fig:key}` 单写。
`request_figures` 可以直接接收上传原表的 `source_paths`。上传模板里的示例文章不是待图稿：主笔先写正文，再发布或复用阅读版、派图。用户上传的是已有成稿时，用 `source_role="manuscript"` 保留原文。
只看预览用 `publish_reading_preview`；只请求图或源码可指定 `reading_language="none"`。阅读版在副本中略去标准插图，不改原稿、不触发正式交稿；
模板自绘图形不保证被隐藏。需要 PDF 的完整稿，若初稿因尚未回图编不过，也会在首轮科学审读前尝试出阅读版。成功后在 GUI「成果 → 过程文件」打开 `reading-preview.pdf`；它不是被审的正式 PDF，回图后另交完整版本。

要交可重编的 PDF，最终调用 `submit_manuscript(verified_pdf=true)`。它复用仍匹配的
构建，从**将要交付的 ZIP** 独立编译并比对页面，再登记这对文件；同一任务中相同的
ZIP、PDF 和编译设置不用再编。只有源码或验证失败不能说 PDF 已交。局部任务不升级为
全文审稿；平台明确派出的完整论文审读仍按原约定执行。排版通过不代表科学结论成立。

正常主作者循环拥有整篇论文与原始项目材料，直接编辑真实工程，按证据与反馈全局修订。
当前完整任务执行见 `docs/WRITING_OWNER_EXECUTION_20261129.md`，实际最终页面观察见
`docs/WRITING_RUNTIME_PIXELS_20261129.md`。完整任务保留同一作者与原请求，实际科学审读
返回该作者继续修订；局部、只读及未明确范围的旧调用仍走普通循环。
`docs/WRITING_NODE_REBUILD_20261128.md` 保留历史方案与调研，不作为恢复旧流程门的依据。

工作区：`brief.yaml` 保留原请求、修订、语言与目标；`argument.md` 是短的论证工作记忆；
`outline.yaml` 声明实际章节顺序及证据位置；`manuscript/` 是真实稿件；`analysis/` 保存可重算检查。
原件通过普通文件工具和 `read_writing_source` 读取，卷宗只是导航，不是证据全集或结论认证。

多项返修可以给同一作者传 `node_inputs.revision_items`。每项写明 `location`（段落、表或意见编号）与
`check`（需要核对或反驳的问题），用 `source` 指向清单行段或原始证据。仅在逐字替换已经确定时给出
编辑副本根目录下的相对路径 `path` 与 `before`、`after`。不要求用户整理清单，也不把它当交付条件。

返修时分别观察新读到的证据、编辑副本的内容变化和独立核验回执。给齐逐字要求时，在原处找到唯一的
替换并提高同时匹配的项数才重置停滞计数。撤销后重新核对，来回切换同一版本不会反复计入。
其他内容变动只提示稿件有新版本。独审对原意见给出带依据的解决或撤回结论、登记新版本及核验重建
也可更新进展。文字匹配、稿件登记和独审意见各自只说明对应的事实，不能互相代替。

只读工作不使用返修检测。连续取得新材料时，第 12 个读取轮次只提示聚焦。若最近 9 个读取轮次中
有 6 轮以上的大多数读取都已在当前上下文中可见，先请委托方收窄问题，并尝试归档旧历史。
下一组读取仍达到同样条件且没有新进展时，保留已有修改，返回未完成及待核对的序号。
通用的连续重复读取保护仍独立生效。日志可查 `revision_source_observed`、`revision_milestone_observed`
和 `revision_progress_review`，记录中不额外保存稿件正文。

上传的 LaTeX 工程可以显式选 `source_role="template"` 或 `source_role="manuscript"`。
已有正文、等图时可用 `publish_reading_preview` 保存一份阅读 PDF，并在
`request_figures` 的请求项中填 `source_paths` 把原表交给图表服务。最终交齐 PDF 和源码时，
`submit_manuscript(verified_pdf=true)` 从实际交付 ZIP 独立重编，逐页核对后登记验证结果。
重编结果、科学审读和页面核查各自记录。

旧体裁 `sci_article_en`、`nature_article`、`sci_article_zh`、`project_summary` 保留兼容。
语言、研究指导、章节组织、目标期刊/类型/阶段与实际模板资源分别选择。旧名称不认证期刊合规。
明确必答问题、`editorial_focus` 和 `question_coverage` 保留；安全自定义章节可用于各语言。
研究完整性按实际内容阅读判断，不要求固定 Methods/Results 名称或文献/图表数量。
科学局限和反证保留给读者，操作待办进 `author_notes.md`。

`list_manuscript_formats` 列出通用、REVTeX、IEEEtran、acmart、Springer Nature、elsarticle、
PLOS、TMLR 八组资源。`prepare_manuscript_format` 在新目录安装完整真实资源，选定原生入口；
不覆盖已有工程，明确改投才另建目标版本并由作者迁移全文。资源的下载日期、来源、原字节及
上游 docstrip 派生记录保留，样例作者/数据/参考文献不植入稿件。官方资源实施代码不挤入
论文正文预览；全工程依旧保存并绑定，未知或改过的宏源不能借用原版身份。
自建英文 Elsevier 预印本使用 TeX 的 `lmodern` 字体包，让正文和连字可搜索、可复制。上传的模板沿用原字体。
这表示资源可用，不代表八组具体期刊均完成生产写作验收。Word 原生路线仍单独验证，
不能把 LaTeX 或 reference-doc 转换成功称为任意 Word 模板支持。

`web_fetch/web_search` 可直接读取本次实际目标的官方指南；`fetch_manuscript_resource` 下载
真实资源而不执行，`record_manuscript_target` 保存有来源、阶段和未知项的实际要求。
研究 craft 按需组合 theory/numerical/systems/empirical/review/resources 和 structure/venue。
`inspect_manuscript_structure` 读取真实入口与包含顺序，观察缺文件、重复标签、字面引用及模板残留；
它不是全文论述、引文支持或公式正确性的判定器。

已有 TeX 目录/ZIP 用 `configure_manuscript_project` 选定真实根、入口、引擎及编译 cwd，
保留原宏、目录、书目和可编辑资源；无源码才使用 `manuscript/sections` 脚手架。
原构建配置只作原件保留，不自动执行。工程不能选择框架 `paper/` 根或框架输出树，避免覆盖源码。

`read_argument_context` 一次分页读取整篇实际源码（包括定义和 Methods），不重复塞入整份论断元数据。
reviewer 读取自己的原生冻结对象，不会读到后来变化的工作稿；继续分页时带 `expected_revision`
可检测改版，避免混读。先重建中心问题、实际量、比较与推断，再用 `read_claim_context`
并列读取争议段落、原始证据和保存的计算。两者都只返回真实内容、位置、字节指纹和分页，不做科学裁决。
最终核查位置来自实际编译 TeX 的标题、摘要、表格、图注和全部正文；特殊发现标题、裸 input 也覆盖。
返修时，作者能在普通循环或完整论文循环看到先前稿件和当前稿件中的实际表行、误差说明、图注、图像文件与沿用段落，
也能看到协调员本次指定的同会话 Analysis 意见和证据位置。较长对照用 `read_argument_context(revision_offset=0)`
分页，继续翻页时传入 `expected_revision`。源码/数值沿用、图像字节变化及审稿意见都需作者结合原始证据判断。
它们是审读导航，不是事实数据库或科学通过标签。命名上下文在普通 turn/checkpoint/compaction 后
重读选定段落和证据，工作论证和审稿意见仍是可核查、可反驳的输入。

已经实际查阅的来源另有有界、替换式命名上下文：从真实 reader 的 host 来源观察及 Core 原工具结果的字节绑定引用投影原文，
保留早期材料及当前选定的证据/计算，避免仅剩作者摘要或算术。原件、派生计算与现稿读取分别标注；
`argument.md` 不成为独立证据。片段与索引合计最多 32000 字符，小窗口进一步收窄；重叠原文去重，
未展示部分用既有 `read_tool_result` 引用分页取回，不重执行原工具。原件变动、不可读或历史引用失配
只标 stale/unknown；字节相符不等于科学验证，来源内容也不是新的用户指令。此机制不决定能否结束或交付。

`render_manuscript` 只用实际编译输入判定 PDF 是否过期；工作笔记改动不要求无意义重编译。
已查阅科学材料单独绑定审读版本，原始证据改变会使其旧审读失效。
`referee_review` 通过正常 `_reviewer` 产生原生 critique，逐组给出 supported/contradicted/unverified/out_of_scope
及理由、原件引用；未核查不能当支持，缺材料不能当实验失败。
返修的 `response_path` 和前轮原生 critique 冻结为本轮输入；重要旧意见须逐项保留、解决、撤回或标未核实。
作者可以依据证据反驳；单改本地报告、换审稿人、改冻结答复无法更新原生凭据。导出时记录真实绑定，结束后只读观察；缺失不变成收尾许可。
`submit_manuscript` 导出实际稿件与源码包；`ready/draft/needs_research` 是作者阶段标记，不能决定任务结局或授予科研通过。
已有非空源稿不需先补 brief、作者备注、评分或审读登记；缺 PDF 可导出源稿。结束钩子只读观察身份与检查，不否决完成。
`inspect_visual_source` 通过已配置 `visual_review` 模型发送实际原图/PDF 页像素，可选裁剪；
记录原件 SHA、页码/裁剪、像素指纹、实际请求指纹、观察、请求/响应模型及用量。
模型拒绝、截断、失败不计完成；未配置角色也不退化为文字“看图”。共享论文库遵循 Core 只读范围。
视觉覆盖如实区分完整、部分、未核验；文字、PNG 路径或旧 PDF 的观察不算看过当前页面，也不为拿到文件强迫补齐覆盖记录。
这仍不保证图意判断正确，更不保证科学质量或期刊接收。
`inspect_manuscript` 是显式的最终文档视觉能力：默认分批实际发送所有页像素（长文档单次最多40页），
每批最多4页，每批保留独立真实请求。作者读当前渲染稿，reviewer 读其冻结对象；只看部分页时列出全部未看页。
中途改版或服务失败不会伪称完整；unknown 保留原进程归属、不继续下一批。作者自己的当前像素回执
可随导出保存，独立于同行审读是否完整，不为记录最终视觉再强迫开一次 reviewer。
恢复绑定原 host dispatch 和原参数；provider call ID 重用不借用旧图，恢复旧操作也不冒充新版本核验。

源码 ZIP 绑定并保留完整可编辑工程；实际编译清单与完整源码包是不同用途。
Core 使用相同编译版本算法与声明的本地查找候选，交付视图只展示提交者绑定的文件，
不会让审稿引用或来源图 PDF 挤掉真正论文和源码包。
每次导出把实际源码输入、PDF和源码包保存在`paper/deliveries/<内容指纹>/`，不是新增冻结/审批手续。
工作稿继续改动不会覆盖旧配对；目录分别显示已保存稿件与工作稿是否同版。尚未重编译的工作源码
可以单独导出，旧PDF不能冒充该源码的当前输出。可选作者备注不决定印刷稿的新旧。

`referee_review`首次`scope=auto`覆盖全篇论证；focus/paths 只是该次全篇审读的优先问题，
不会再因填了 focus 静默降为局部。`scope=focused`保留真正单句/局部任务。
后续有真实前轮对象时`scope=auto`聚焦实际修订及其论证后果，旧未核查内容继续显式保留。
整篇论文的自动终审也遵循这一原则：没有收到整篇首审意见就审全文；收到后核对修订和未解决的问题。任务明确要求最终再审全文时，传 `writing_work.final_review_scope: full`。
同一源码/PDF/证据、同一问题返回已认证的原生观察并标记reused，不再暗中启动相同审读；
有新问题、新证据或`fresh_review=true`仍可请求独立意见，`scope=full`可明确请求整篇审读。
`fresh_review=true` 且未指定局部问题、路径或目标时，默认重读全文。整稿复审先独立检查，再对照冻结的异议和答复。
复用不增加已完成审读轮次，不继承科学通过，也不抹掉旧重大异议。

主笔直接编辑稿件；不再注册另行调用模型写章节的工具。工具说明见 `tools/README.md`。

代码回归使用项目 pytest，覆盖材料可读、同版交付、native critique 与完成准入。
质量验收必须通过真实 ScienceMate 生产入口，以同材料、任务、模型和预算对照；
临时 fixture、脚本探查和 pytest 成功不算质量提升证据。
生产 App 载荷与开发树分离；版本加载及新 worker 必须单独核实。旧会话未发布材料也不自动进入新会话。
