# Experiment 节点 v3 governing document：执行内核与专业能力层

**地位**：本文件描述当前分支的执行事实、专业核验与可选交付协议，优先级依 `nodes/experiment/AGENTS.md`。当前工作流重构见 `docs/WORKFLOW_SIMPLIFICATION_20261128.md`。060 信箱与迁移阶段只作历史记录，不构成统一执行、结束或发布许可证。代码回归与正式 App 验收分别记录。

框架维护真实身份、权限、物理进程、幂等与恢复；模型直接完成用户任务并诚实交付。分类、固定套餐、报告格式、观察器和可选专业工具不决定任务能否推进。
**一句话**：框架维护用户目标与物理事实，提供边界、账本与恢复；模型在边界内自由做工程与科研判断；判定由框架自动执行，不由模型办手续。删除的是模型需要办理的 route / receipt / verify / finalize 手续，不删除框架自动维护的物理 action/job 事实、幂等协议、生命周期与专业 provenance。只为真实性、安全、幂等、资源与不可变证据设约束，不为框架仪式设门。

## 1. 模型假设与模型义务

运行时模型具有工具使用、规划、日志理解和方法调整能力，但能力、上下文稳定性与协议遵循程度不固定。框架不依赖模型记住隐藏状态，不把模型当安全或物理事实的权威，也不把所有模型限制成逐步脚本执行器。引导强度由任务状态、风险、事实缺口和模型的主动请求决定，不按模型品牌分支；通用内核不按软件名分支。

模型理解原任务，在实际授权边界内工作，并如实交付已有结果、执行事实和限制。框架自动提供目标与现场，不要求模型先确认清单或自填内部身份。`finish` 是需要结构化核验与版本化专业报告时的可选工具；普通最终交付不依赖它。自然任务的验收方法是专业解释，不是前置声明手续。

## 2. 三类权威事实

| 事实 | 来源 | owner | 不可变性 | 派生什么 |
|---|---|---|---|---|
| **A 用户目标与约束**：任务原文、绑定的 prereg、上游 artifact contract、路径角色、用户的选择与授权包络（CPU / GPU / 节点 / 时长 / 费用） | 平台与用户；框架在 run 开始时读出并物化可写根 | 平台 | run 内冻结的是完整目标、约束、选择与授权包络及已有正式条件；不得在 finish 事后改标准，用户追加目标要版本化。模型后来选择的核验方法不是 A。**动态能力不冻结**：queue / partition / GPU / quota / adapter capability 在 action 前刷新并版本化，历史观测进 B | 原文要求与已有结构化 required（文件、glob、检查命令及期望），以及按需的专业产物；一页纸；缺内部数组不等于没有要求 |
| **B 真实行动与外部副作用**：每次 action / job 的执行身份、外部句柄、终态、因果边、output observation；调度器原文与派生判定（unknown 合法）；提交意图与 nonce；能力观测历史 | OS / scheduler / executor / artifact store 是物理来源；框架采集并标准化 | 各物理 owner 拥有其事实；Experiment 维护一份规范化 provenance / event index（下称账本），索引而不取代 | append-only；终态首次冻结后单调 | 投影：作业进度、"到哪了"、分组 |
| **C 可追溯证据与版本化交付**：实际交付物及其归属、可选 raw / clean / log 报告与版本化 closure、任务约定的验证结果、独立核验报告、账本指针 | 模型形成主张，框架按 A 与 B 核对 | Experiment | 版本化；可被后续版本取代，不可改写 B；模型可追加可选发现与实际交付，不能改写原成功标准 | 下游（_reviewer、writing、KB）判断科学意义 |

**authority 原则**：同一事实没有两套可变权威；没有第二套 Experiment 控制状态机；A → B → C 可机械追溯。array 元素状态、checkpoint lineage、artifact version 是合法领域事实，各有其 owner。

**正式输入读取（R3-A）**：State 已有 Core task identity 时，只用 `assignment_for_state(state)` 读取该 uuid/revision/digest 指定的合同；`node_inputs` 的 prereg 提示不再覆盖它。bootstrap、旧接口只读适配、输入见证与 intent 哈希共用同一纯读取视图。合同缺失或精确绑定不完整须如实披露，不能取 latest 或补猜 hash。Core 合同缺少 assignment 只是尚未安排，不能仅因此推导 scientific；这与调用方显式声明 prereg pending 不同。未绑定 Core identity 的节点调用暂沿用显式 node-input 协议，不能在同一 run 中悄悄升级为另一合同。

Core 字段缺席在 A 投影中记录 `prereg_status=omitted`，并保留 `task_assignment_kind=pending_assignment`；旧 contract/admission 视图仍为 pending。C 的 `formal_input.status=none` 只表示本交付没有正式输入绑定，不声称 Core 已作 explicit-none 决定。未使用的正式输入不能阻止 operation 成功或诚实终态；显式消费的动作仍须核验实际使用的输入。

动作的输入核验只选择该次调用的 `input_package_artifact_id` 或 `input_package_bindings`；多个独立请求不因此成为全局前置条件，同一个请求内部的资产完整性仍须满足。bash、Python 和真实作业提交共用核验入口，未通过时不启动载荷、不提交作业；`submit_job(dry_run=True)` 的脚本渲染不产生真实提交，不触发消费核验。不能凭命令名或 `make -n` 一类参数推翻显式输入绑定。没有消费声明的动作不读取无关请求的验收状态。

没有 active 请求且无强制 fallback 政策时，普通已有 dataset 在同一次执行调用中自动做结构检查：读取显式 ID 的当前 record、记录版本/内容身份与 producer，检查包目录、manifest JSON 对象及 lineage/downstream contract 字段。它不是 Core 的派发精确绑定，也不证明 manifest 每项、payload 全字节或科学适用性；记录 `structure_checked`、`formal_verification=not_performed`、`task_fit=not_evaluated`，限制随 B 与 C 保留。不存在或结构损坏的显式包只阻止该次消费，修复后可重试；不要求补登记请求或重跑 Data。已有 active/formal/fallback 请求仍按原来源和验收规则处理，不回落普通包路径。包能被宿主检查不等于执行器具备读取权限，Core 的真实路径边界仍适用。

接单先区分独立的数据交付和实验所需的中间输入。前者由调用方交 Data，后者由
Experiment 对照已有材料，只委托确实缺少的专业获取或制备工作。调用方已交接的
补缺任务沿原来源、授权和预算继续。原动作未明先对账。调查可用性、运行样例和
正式取数按各自目标验收，不能用渠道、索引或代码包证明取得了要求的观测。

两条路线共用 `inspect_dataset_package` 的逐项事实。已有包范围不明时，
`verify_dataset_consumption(dataset_artifact_id=..., inspect_files=[...])` 只读比较相对名，
不创建请求、不写入验收、不改变实际消费时的检查。已登记请求仍用 `spec_id` 全单核验，
不能传短名单缩小原请求。上游的普通资产不能凭名称相同冒认为本轮直属 Data 交付。
交付和复核回执里的 `asset_review` 只统计本次比对中归 Data 的成员，另列外部负责项；
未匹配可能源于缺件、声明不符或无法核实。旧包检查声明与实际相对路径，允许唯一的
分阶段布局；逐文件交付核对文件名与已记录的字节摘要。两者都不替代实际读入、
单位、时空覆盖和用途核验，也不将模型提供的观察清单升格为研究契约。

共享项目内，调度器先派发 Data 时，使用 `run_node(node_type="data", node_inputs=原正式请求)`。
原请求使用 `validate_data_request_spec` 的结构，包含 `request_kind=formal_input_preparation`、
`source_prereg_artifact_id`、`scientific_parameters=frozen_prereg_only`、用途、所需文件和验收条件。
框架从实际冻结记录补全版本和摘要。转交 Experiment 时，调度器用 `forward_artifact_ids`
选择返回的 dataset，并提供同一请求。Experiment 登记后直接按原 spec_id 和 dataset ID
调用 `verify_dataset_consumption`。框架核对原始派发、实际选择、首轮输入、Data 终态、
发布版本、文件清单和字节。成功时原验收账本的 `upstream_data_source` 保留调度器、
生产者和版本，执行前复核。此来源不能替代已发出的直属请求或授权 fallback。
调查与部分交付只报告可复用文件和缺口。旧记录缺少上述证据时仍可普通复用或只读检查，
正式验收须核实原交付，不能手填运行编号补证。

已登记 Data 请求的历史 `verified` 也不是永久有效的文件快照。消费前复用首次验收的
同一只读检查：沿原来源规则选择 record；有 managed receipt 时仍核对原 child/producer
与请求/派发 payload 身份，再检查当前结构与所请求资产。
历史验收不被清账；当前检查随该 action/intent 保存，损坏只阻止本次消费，修复后直接重试。
不新增模型验收手续，不重跑 Data，不替 Data 重建 manifest 成员文件 hash 或领域 schema 协议；
当前 artifact record 身份不等于 payload 字节不变，包修复后也不因此声明科学适用性已重验。

验收成功落账后，回执提供可直接传给执行工具的 `input_package_bindings`。从首次计算起
只选该动作实际需要的映射。不从最近一次验收推断未声明的输入，也不为补绑定重算。
收尾从当前交付物的内容生产动作投影所选数据包的身份和检查级别，单列为输入引用。
后续仅改变文件身份的动作不能补写原生产动作的绑定。引用不证明程序实际读取，也不抵扣
既定输出要求。历史交付缺少此项时保留原记录，不能用当前账本补造。

**纠正与换任务分开**：同一合同绑定的同一 artifact@version@hash 从不可用变可用，框架自动重评并追加观察，不要求模型办修复手续、不重跑动作。新合同 digest 则必须由 Core 正式选择；当前 Core resume 只接受原身份，因此现有合法出口是父编排器按新版合同 fresh 派发。节点不得扫描后继合同代替授权，不把 mutable scope/cache 当任务 owner。节点账本中的 A 是对已选任务的持久索引，不是替代 Core 合同的第二本授权账。旧 acceptance receipt 在迁移期只作下层接口适配，必须与同一精确合同一致；S1d 撤除旧消费者后同时删除适配，不能长期双权威。

未绑定 Core 合同不等于没有任务身份约束。此时在既有首条 A 记录中保存调用方
任务输入与选定上游输入的规范指纹，恢复时由共同只读核验比较；不另建 receipt。
scope、operation_category 这类分类描述不参与该指纹；prereg 使用所声明的精确
绑定，不把其当前可用性混入任务身份。旧 A 没有足够材料时只能报告无法核验，
不能从恢复时传入的新请求补造原任务，不能把两边 Core 身份为空判成任务未变。

**投影与 C 的区分**：作业进度是 B 的投影；交付就绪度由 A + B 推导；sealed outcome / closure 是 C 的版本化权威交付。route、step 分组、active view、next action、UI 状态只能是 A / B / C 的纯函数投影：不持久化、不成为并列状态机、不被任何约束读取。

## 3. 自然行动循环与三层约束

```
A 建立（框架） → admission（按 action 适用） → 行动（模型自由） → 自动记账（B）
  → 观察 / 判断 / 调整（模型；视图只给事实） → 直接诚实交付
  → 可选 finish：专业核验与版本化 C 报告
```

三层约束，**前两层完全由框架执行，不要求模型填表**：

可选终止注解 expected_termination 不是作业提交条件，不要求逐字摘录、映射任务正文或新开 run。无法核验的原注解保留为 unverified，不改变实际退出或取消状态，也不据此把失败解释为满足任务。

普通同步执行与受管提交共用同一静态观察策略。已有 shell 脚本、动态命令、解析不完整或分析器缺席不构成提交资格缺失；不要求把脚本改成内联代码或反复改命令。本地作业挂载投影同样不能将静态未知转换为拒绝：未知项只记录观察，不授予新路径；cwd、显式输出和已知目标仍须来自既有能力，实际 OS 墙约束动态访问，运行时控制目录保持只读。明确越出受管边界的外部控制操作仍由实际授权入口处理。本地作业的用户身份、cwd、读写权限归原生执行器与 OS；不再由脚本中的 NSS 或目录 `test -w` 再发一张运行许可，目录内有只读子项不能被误判成所有工作文件不可写。

1. **action 前 admission**（按 action 适用）：权限与路径边界；实际平台能力（discovery 报告的 enforced / missing）；资源与风险（授权包络）；正式输入——只阻止会消费该输入的 action，不阻止能力探测、获取输入、读日志、诊断、取消或诚实 finish；prereg 硬约束（参数偏离问一次）；幂等身份（先持久化提交意图与 correlation key，再提交）。
2. **action / job 生命周期不变量**：先持久化意图与 nonce → 提交 → 绑定外部 ID → 收响应；丢 ACK 后由 adapter 声明的能力决定——能按 correlation key 查询的 adapter 做 reconcile，不能可靠查询的平台上状态保持 unknown / 待接管，绝不盲目重提；终态首次冻结后单调；取消只对本 run 归属的作业；恢复时补记空窗。不假设所有调度器都能按 nonce 查询。

   实际用户 Stop 在本地 run 写取消终态前，经已有提交与取消 owner 停止本 run 自己的本地受管作业，不再只停止等候，也不要求第二次审批或模型补调取消。未确认的物理收尾保留原身份及恢复事实；远端作业、其他 run 和不明归属的进程不据此获得取消授权。
3. **可选专业核验**（§6）：使用 finish 时核验具体主张。它不是普通执行或节点结束的通用许可。

**scope**：prereg 是 scientific 的充分非必要条件。绑定 prereg 一定 scientific；无 prereg 但任务要用本次结果支持新的科学结论仍是 scientific。scope 是描述与方法选择，不是执行或收尾的独立准入条件；没有确定分类就保留 unknown，不默认 operation，不要求父编排器或模型补分类手续。只有具体方法、必要输入或验收要求确实不清楚时才澄清该问题，而不是为了填 scope 问一次。任务成功仍由 required 的正面证据、实际执行与无确定性矛盾支持；unknown 本身不否决 success。

删除的是流程仪式门：需要路线才能执行、修订前先逐个收尾、finalize 前先声明产物、recovery_basis、classify 必须先调。

## 4. 边界不变量

| 不变量 | 内容 | 删掉会放过 |
|---|---|---|
| I1 边界按真实能力陈述 | 本机命令在 Core 沙箱原生后端里跑（Linux Landlock / bwrap、macOS seatbelt），可写根 rw、其余 ro，资源限制是起进程时的边界；静态解析命令预测写哪儿不再是门。集群作业侧没有沙箱：脚本固定 cwd 与输出根挡不住绝对路径写 baseline；capability discovery 必须报告每条边界是 enforced 还是 missing；缺远端隔离时只能 admission（脚本与参数中的路径、cwd 检查）+ 观测 + 披露，必要时 blocked，不得声称有物理只读墙 | 写坏 baseline；把 missing 写成 enforced |
| I2 三层约束 | §3 | ACK 丢失后重复提交 |
| I3 一事一 authority | §2 | 双轨可变权威 |
| I4 调度器事实由框架读 | 原文入账本，派生判定附出处；unknown 合法；running / unknown 存在时 success 不可达 | TIMEOUT 记成 success |
| I5 投影无状态 | §2 | 路线机器换名回来 |
| I6 finish 谓词 | §6 | 交付物不在却 success |
| I7 outcome 并列语义 | success / partial / failed / blocked / cancelled 按事实选，不是降级阶梯；按任务交付真实文件与事实；专业报告按需使用，不为套餐制造占位结果或伪造测量 | 假三件套 |
| I8 授权 authority | §8 | 越出包络与不可逆损失 |
| I9 引导由状态决定 | §7 | （成本项）每请求 token 的大头 |
| I10 工作根、写 lease 与 capture 命名空间 | 区分三样：输入 / 工作根；串行独占写 lease；action-owned capture / output 命名空间。并发 producer 与独立重试默认隔离；configure → build → install、checkpoint 续写可在**显式 predecessor lineage** 下串行独占同一工作根；作业输出根按 intent nonce 在提交前分配，再绑定 job ID；共享并发 producer 才记 multi-producer / ambiguous，不能以猜测的命令级 lineage 支撑 success | 并发产物归属被猜错 |

正式测量只绑定当前执行合同 `implementation.files` 指定的输入版本。普通草稿、工作副本和新输出仍可按原权限迭代。修改已绑定的依据需要新版本，旧测量保留原绑定。

框架负责执行期间的物理保护。Experiment 将已核输入作为只读文件交给执行器，并在原有作业结算中比对本地作业窗口内已取得的输入观测，包括非零退出和取消。若观测哈希与登记不符，或明确观测到删除，将首个问题随同一条 `job_terminal.study_measurement` 保存，回传给调用方并在交付中披露。作业退出事实保持原样，后续恢复文件不能把该测量改判成功。前后观测一致不能证明运行期间从未发生写入。

## 5. B 的最小不可变结构（框架自动形成，模型面零 ID）

**所有 effectful writer 经过共同记账边界**：safe_run_bash、safe_execute_python、safe_write_file、submit_job、fetch_resource、artifact writer 及其他合法写入动作都登记真实 effect，按 support / experiment 分类但不漏；只读诊断不进 B。

每次物理执行自动形成一条 action / job evidence：执行身份、外部 job / array element 句柄、终态、retry / checkpoint 的因果边（模型显式重试或框架确定性判定时建立）、output observation（该 action 的 capture 命名空间内候选路径的身份变化）。模型不看内部 ID，不铸收据；视图用作业号与相对序号等可见句柄。run 起止快照只作补充。

内容证据按规模分层：小文件 hash；大文件与目录用有界 manifest（路径、大小、身份、修改标记、任务约定的检查命令）。删掉 action 级 observation 会放过：失败运行写出的产物让未修的重跑放行；同 inode 同大小的原地改写被 run 级快照判为"未变"。

**intent 的 crash-durable 语义**：意图记录带 protocol epoch 与 schema marker；先持久化再提交；损坏的尾记录可识别并恢复；旧协议 run 确定性进入只读 / drain / blocked，不能因"没有新账本"被误识别成新 run。

每次物理执行独立不可变；自动归组只用于视图与摘要。

## 6. 可选 finish：专业核验与版本化报告

本节的谓词与事务适用于显式使用 finish 的专业报告。普通任务不必生成三件套、调用 finish 或封存 C 才能结束。Core 只以真实开放或 unknown 的 action/job 决定生命周期是否仍需拥有者；报告缺失、核验存储不可用和分类未知不是挂起依据。用户任务是否完成与节点执行是否结束分别报告，未核查内容不升级为成功。

**success 谓词**：每个冻结的 required obligation 都有正面满足证据，且不存在与当前交付 lineage 相关的确定性矛盾。

**自然要求与核验方法分离**：上句的机械证明只适用于已明确结构化的要求，不能把
“不存在内部 required_outputs 数组”解释成用户没有要求。启动时在同一个 obligations
记录中保存完整任务原文及来源；没有结构化条件时保存原文义务，不猜测文件名、软件名
或 scope。原文与正式条件属于 A，不可由模型替换；把要求落实成什么检查，是模型的
专业解释。方法可在读源码、诊断或执行后形成、调整，不等于修改成功标准。

finish 的 verification 是可选观察：可提供 file/glob/check 方法，框架记录实际结果；
省略、方法格式错误或检查未通过，都不成为新增的交付门槛。请求整体须符合既有总量和任务来源约束。
每个 requirement 连同其方法、条件和对账声明作为一组解析。无效组保留原序号和原因，
不执行其中的命令，不据此确认主张或结清承诺，其他有效组照常执行。无条件、无承诺且
不要求对账的组中，独立合法的只读 JSON 检查仍可保留反证，不计作整组受理。
交接时区分申报组数、受理组数、跳过组数和实际检查条数。
跳过的对账不产生读数或数值冲突，也不能使相关字段、条件或重复申报的承诺因此获得确认；
独立证据及已观察到的冲突仍保留。交付成功不代表每项可选核验均已执行或通过。问题与
失败结果进入记录及交付限制；不要求重新发送 finish、逐项复述原任务或改写正确产物
来满足模型自拟的 grep/文本标记。所有已明确的正式 required 和显式交付对象的真实
身份、来源仍独立求值。检查方法与结果属于 B/C，不写回 A；不新增声明工具、父节点
填表或 action 前手续。运行事实与科学结论分开，不能声称可选检查认证了语义完整性。

核验方法可选，实际反证仍须保留。核验组可用 `purpose=support` 说明本次完成主张
依赖该证据，用 `purpose=observe` 表示观察或诊断，负结果也可回答问题。两者均不能
替换正式条件。没注明用途时，与交付对象直接相关的一致性冲突或读到的对象字段不符
限制相应主张。任意命令退出异常和同组另一对象不符不能据此推断文件内容错误。
只有未成功的执行、没有可核验结果时，保留失败事实，不能凭退出码推断内部动作。
未证实的完成主张随现有成果一次封存为部分结果，不因核验失败自动重算。条件使用
同一批观察，已有冲突不会被缺项覆盖。对账中读到的直接数值冲突按交付文件的来源、
内容哈希及字段绑定。修订仍使用涉争原件时，删除比较、单独读取一边或换成其他比较
不能消除反证。依赖这些字段的测量暂不入账，相关补测条件保留为未知。可通过重新
核对相关字段更正，独立交付不继承无关结论。旧版未记录的
关联不从摘要推测。历史报告锁定原修订和摘要，无法取回时明确
标注。持有历史报告和原始文件哈希并不保证对应文件字节仍可取回。

收到的 `experiment_spec` 是父节点传来的正文，不冒称一定是用户原话；关联由运行时
提供，不用逐字包含或相似度门认证解释。工具路径复用 Core 坐标，shell 内路径按实际
cwd 解释。执行与观察共享本次批准的边界，但观察不授予写权，临时缓存和框架状态不
自动算业务产物；扫描预算、异常和已知并发归属缺口必须披露。

交付对象的身份/来源与检查方法分别求值：换 file/check 不得消除对象来源与失败事实。
正式 required 独立生效；既有输入审计核验输入身份，不强制重写，无文件自检不造文件。
任意 shell check 不提供完整文件读取依赖证明，不能宣称它机械证明了所指对象确被充分
检查。三件套只封存这同一份评价，不另建来源判定器；专业报告的封存方式通过已有 content_contract 说明，不扩展成普通文件交付的前置步骤。

对象类型不能偷偷增加任务条件：自然 file 方法默认不附加非空要求，显式非空与已有
正式 required 仍各自生效。glob 的 min_count 是合格候选的最少数量，不把未交付的
所有匹配项升级为 required；显式交付的对象不因候选筛选消失。未选候选的真实失败
仍保留在 B，不冒称已经恢复。目录是有界成员集合：普通文件与空叶目录核验身份和
来源，中间容器不额外要求本次新建；已有只读输入保留输入来源。目录存在或顶层
mtime 不证明整树正确，超预算、排除项、特殊对象与未观察来源如实披露。同 inode
目录的 metadata 调整不代替原创建者，不能靠 touch 改写创建动作的原退出码。空目录是否满足任务另按实际条件核验。

运行清单的本地副本与正式记录使用同一次序列化的 UTF-8 字节，清单内的相对引用统一使用
正斜杠。读取时仍核对当前 run、登记路径、版本和原始哈希，不归一化历史文件或修改外部输入。

交付核验的展示不参与判定。拒绝成功声明时，优先给出下一步、缺口原因及对象样例，
长回执先脱敏再保存在当前 run 的观测目录。存储失败时明确说明缺失，不提供虚假引用。
部分交付只从已验证的封存内容生成父层摘要。模型显式申报的对象按不同路径计，
与合同要求、目录成员、通配符候选分别统计。旧记录缺少标记时不倒推申报数。
展示省略的内容可按封存记录中的字段查看，不重新执行检查或扫描目录。

**语义覆盖边界**：自然语言的 success 是模型基于固定原任务和实际核验提出的交付
主张。引用原文、检查真的通过、文件身份正确，都不能机械证明任意自然语言被完整
理解或检查足够；三件套必须标注 `semantic_coverage=model_interpretation` 并保留完整
来源、方法、实际结果和限制。不得将这一机制宣传为自动防住所有漏项或降标。例如
“运行三次”只检查文件存在，仍是可能的专业解释错误；这要在真实模型验收中评价，
不靠伪语义正则、额外分类或逐句打卡门禁假装解决。正式结构化条件仍有原机械保证。

正式文件要求中的 `json_equals` 和 `json_value` 随原始输入冻结。前者比较指定字段，
后者仅核对数值能否读出。模型自拟的比较条件单列，不能改写原值。正文中完整、明确的
单项 JSON 字段赋值、精确文本或字节字面量可独立对照，仅使用本轮记录中唯一对应的实际产物，
不把正文当作读文件授权。多义、缺失或无法读取不能当作观测到相反数值。未识别的
自然语言要求仍由模型解释，已核实一个字段不能替代其他要求或科学裁决。

MPI 进程数按原任务中的明确执行要求核对，区分指定数量、上限与下限。资源申请、
启动器参数、线程数和独立环境探测都不能证明应用的通信组大小。对能识别的单一
进程数要求，收尾复用同一次应用的实测记录，或由该作业产生且按正式要求核实的
通信组字段。实测不符和证据不足分别披露，均保留已经完成的部分。未明确指向
一次执行的多组比较、调查和条件分支仍由模型依据原任务判断。旧终态缺少记录时
不从当前同名日志倒推，不改变已封存的历史交付。

明确要求一个换行的文本可接受单个 LF 或 CRLF，指定原始字节时严格按字节比对。
同一条件在正常退出、失败后交付、修订和省略模型申报时保持原意。主执行未成功时，
辅助检查、另一个作业成功或单独满足文件条款都不能证明其余执行要求已经完成。
仅要求产物或独立自检时，可以依据与原任务直接对应的证据确认结果并保留失败历史。

普通结束复用相同的只读比较，每次最多 16 个条件、每文件最多 1 MiB，披露未读项。
不启动核验命令、不强制生成报告。已证实的反例限制完成主张，单项匹配不推定整题完成。

在可选核验里，运行时可以报告实际观察到的字段、来源和分组对账结果。用户派发或
研究计划里的条件与当前绑定的预注册分别保留来源；模型提出的阈值解释不构成新义务。
从实际执行所产文件读到的绑定指标值随同一交付冻结并投影至 Core 现有读取接口。
对陈述型条目，只有派发时已绑定同编号的正式检查、该检查实际通过且相关结果字段
核验通过，才向 Core 登记完成。其余陈述保留证据供独立评审和 Analysis 判断。
旧材料读回、缺结果、触发条件不明、不同文件数值冲突均保留实际状态。普通命令退出
零不能证明另一项测量或分支执行。完成条件的读回按已冻结的真实产物核对，存在已有
冲突记录时只披露。这些观察不改变可选核验和诚实部分交付的语义。

分类未定或纯分类解释冲突只在交付限制中披露，不进入 success 的缺口或矛盾列表，写入与回读三件套遵循同一规则。真实任务合同、正式输入绑定和产物身份的冲突仍按其事实核验；已绑定 prereg 的参数见证核验由该绑定驱动，不由 scope 标签启停。撤掉分类门不等于撤掉验收，也不授权把未约定的成功标准在收尾时补造出来。

正面证据：文件在其 action 的 capture 命名空间内、由本 run 的 action 写出（observation）、按 spec 非空 / 是文件 / 是目录；"检查命令"类由框架自己跑一遍——**检查命令同样受 admission、只读 / 沙箱与记账约束**，不是未审计的副作用入口；集群侧检查改用文件或日志类交付物；契约明确要求的无文件 operation 或 self-test，exit 0 加无矛盾诊断即为合法证据。"没有报错"不等于完成。
确定性矛盾（任一为真则 success 不可达）：仍开放或 unknown 的作业；
required 检查命令失败；适用的任务约定 fatal 信号；产物身份与 observation 不符。
调度器的非成功终态是不可改写的执行事实，不自动新增“每个历史作业必须成功或有成功重试”
的任务条件。只有当前任务所要求的阶段结果与实证验收才能支持任务成功；一个失败作业、
后来的无关成功作业、全部作业已结束或一份格式正确的报告，都不能单独替代该验收。
历史非成功终态在 B、C 的作业引用与 limitations 中自动披露；开放/unknown 的实际资源
仍按生命周期门禁处理。计划内停止或真实恢复可以完成任务，但不得把旧 FAILED 改记成功。
任务的正式计算条件、prereg 参数冲突与开放作业仍独立约束交付，不能被报告格式或无关检查替代。

**来源、命令状态与任务完成分别判断**：本地复合命令非零退出，不自动证明它写出的
所有产物无效，也不新增“全部 producer 必须退出零”的任务义务。交付对象在本次真实产生、
当前身份与记录一致且任务适用检查通过时，可以保留失败来源而交付；不得为过门禁要求
模型改写正确报告、添加时间戳或重跑已完成计算。deliverables 也可包括失败日志与诊断材料。
这不声称失败已经无影响：计算是否实际完成、结果是否有效须以相应任务条件及实证核验，
不能用 JSON 格式正确、模型自称辅助错误或无关 `true` 代替。
正式清单中的文件也可能只是附件。要求执行模拟时，即使附件的来源、格式及字段
全部核实，也不能据此消除模拟失败。原任务仅要求生成特定文件时，直接核对相应
文件及原定内容即可，仍保留先前失败的记录。

本地 action 的先后顺序、相同 cwd、串行 predecessor 或同字节重写都不证明恢复，
不替换原内容 producer、不抹掉原退出码。失败事实与当前对象的来源继续在 B/C 保留，
不能因 C 接受任务结果就把失败命令改记成功。未知影响在既有 limitations 披露；
自然语言条件的检查充分性仍遵守上述 model_interpretation 边界，不伪造语义认证。
作业重试的身份与物理事实仍按既有精确关系核验；不要求模型补填内部 retry 关系来清除历史失败门禁。

拒绝时在既有 finish 返回具体缺口、检查命令与输出、相关失败命令/退出码和对象路径，
以及局部纠正或诚实终态的下一动作；不要求模型读内部账本、再填声明或无变化重复 finish。

当前交付的正式文件要求、显式对象、file 方法和必要 glob 见证在任何检查执行前
进入同一观察窗口；方法顺序不得把检查后的身份冒充执行前身份。输入/输出的来源要求
不同，但检查后都核对成员集合、类型及叶对象身份。非空中间目录单纯 mtime 变化不等于
成员内容改变；覆盖/hash 不足标为不完整，不冒称已观察到删除或内容变化。窗口失效可在
A 不变时重新观察并实际检查；不永久冻结旧 C，也不承诺有界两端观察等于原子快照。

**诚实交付不受格式或质量门阻拦**：success 不受支持时返回具体缺口，仍可交付 partial / failed / blocked / cancelled 的真实结果。实际开放或 unknown 的操作仍需原 owner 收尾或正式接管；报告失败不等于物理资源已经结束，不得借诚实 outcome 伪造终态。

finish 的 deliverables 是 C 中"实际交付了什么"的主张，verification 是“怎样核验”的专业解释：两者都不能事后修改成功标准；模型提供的 output hint 可以帮助观察，但不改变 A。没有必经的"声明交付物"工具。

**证据与条件**。先汇集同一字段、明确要求一致的读数及同一正式指标的可比测量，再判断哪些主张可用。缺项与冲突可以并存。不能按顺序、重复次数或无关检查消解反证。测量投影与条件判断共用这些事实，争议值不能入账或决定是否补做。模型申报的 `when` 仅表达它对条件的理解，条件待核不表示已经触发或可以跳过。是否追加执行仍取决于原任务、正式计划、资源与授权。只影响依赖这些读数的判断，保留独立结果与阶段交付。

**同版交接**。关键缺口、读数冲突、待核条件和取证位置随已有结构化回执传递，不能依赖摘要保留全文。执行矛盾与读数冲突分开计数。报告和支撑材料按同次冻结的版本与哈希复核。优先引用可恢复版本，必要时随附关键原件；历史内容无法取得时披露影响范围，不用同名现件代替。

**独立核验**（另一个不共享状态的进程；输入任务原文 + 清单 + 账本 + 摘要；输出"摘要里有没有被账本反驳的话"）只披露语义疑点，不替代机械谓词；按风险触发，小 operation 默认不跑。科学意义由下游判断，_reviewer 不是节点诚实交付的前置门。

**统一交付**：operation、scientific、unknown 共用 `ExperimentDeliveryV1`，记录 scope、outcome、执行与结果状态、正式输入绑定或错误、证据缺口、矛盾、限制和下一动作。分类不改变产物类型或为诚实收尾另建流程；scientific success 与 operation 共用 required 正面证据及无确定性矛盾的谓词，failed / blocked / partial / cancelled 保留诚实交付。

**S2 执行证据**：执行工具在既有 `action_started` / 提交 `intent` 内保存当次任务、prereg 精确绑定、输入准入结果与参数见证；不另建科学账本。`execution_params` 是工具入参见证，不等于进程实际使用参数或偏离授权；无参数声明记未观察，无适用的输入验收记未核验。finish 只对当前交付产物的 producer 读取这些见证：与同一精确 prereg 的显式参数冲突反驳 success，无关准备动作不污染交付，无关成功动作也不能清除冲突。缺少见证只披露，不再要求模型填一套参数手续。对照必须明确它比较的是声明而非实际使用；任务要求的物理或领域验证仍由真实检查支撑。

正式参数以选定的冻结版本为准，旧运行缓存中的同名字段不参与比较。若实际产物的
producer 见证明示了不同的冻结身份，参数值即使相同，也不能支持当前协议的成功交付。
通用调度回执可以保留物理作业事实，正式产物仍须由本 run 的 B 记录证明来源。

参数比较失败不等于确定性矛盾：同名字段的明确不同值仍为冲突；见证缺字段只能证明
没有记录该字段，额外字段只能证明未列入该比较对象。后两者保留原比较失败和字段明细，
在交付限制中披露，不能推断程序实际缺参或已经违规，也不声称参数已完整匹配。
这个区分同样适用于没有结果 producer 的 check-only 任务；混合出现明确值冲突时仍保留
原冲突或相关性未决缺口。任务明确要求的字段检查、科学验证和其他 required 不因此豁免。

执行前后观察与 finish 复核使用同一个文件身份比较：小文件同时看已有的 size、inode、mtime 与 hash，而不是只凭字节相等把历史 producer 当成当前 producer。同 inode 同内容的时间戳变化只保留为 identity modifier，不替换原内容来源；两者的明确冲突都不能被另一个无关匹配清除。相同字节的独立产物身份可由新动作归属；原地同内容重算与 touch 无法靠快照区分，因此不声称能据此证明生产动作已经恢复；任务完成仍由上述实际验收判断。身份字段完全相同的重写也无法由此证明，不按事件顺序猜测。

已完整观察到的输出身份断链，在同一 B 账本追加 `output_identity_invalidated`：绑定精确路径、原内容 producer 及其首次 observation 导出的 generation，保留首次断链前后身份。观察既包括 finish 读回，也包括真实 action 的 before 快照无法与现有来源连续衔接；即使 action 的 after 已恢复旧 stat/hash，也不漏掉已在 B 中的 before 事实。该事实不可由模型修改；重复 finish 确认同一条记录的持久性，重启只从 B 重建。元数据 modifier 不生成新的内容 generation；恢复旧 mtime/hash 不能撤回已观察到的断链。后续真实受管动作观察到的新对象或新内容 generation 可在原允许路径恢复交付；同一项目其他对象、未断链的连续同字节 modifier 不受影响。尚未 settle 的受管 writer 仍拥有其观察窗口，临时 hash 不可得也不是确定的断链，不能提前烧掉来源。失效只撤销该代产物的正面来源证明，不阻止诚实 partial/failed/blocked/cancelled 交付，不另建状态文件或授权/修复工具。

文件、空目录、目录成员及已选择的 glob 对象共用来源观察。缺失和对象类型改变在提前返回前仍保留观察；读取出错和不完整扫描不得推成确定缺失。finish 在任何核验命令执行前持久化起始窗口的断链事实，执行后继续检查原已选成员，不能只看幸存者。已记录的删除和真实新 generation 替代也进入同一投影，旧 inode 后来重现不能令旧来源复活。回执复用先记录其所引用对象的当前观察，再决定重放或重新结算；这些是有界采样，不是连续文件系统监控。

路径重新指向已知但失效的旧 generation，只能否定该旧来源，不能据此推断另一已知 generation 的对象也被改写。检查窗口换回旧对象仍拒绝成功；原先真实生产、未发生自身断链的新对象恢复到原路径后，可通过新的实际核验完成交付，不要求重跑生产动作。所有旧失效事实继续保留；新对象自身已观察到的缺失或身份改变也不能借此撤销。

普通 action 即使没有修改文件，也在原 observation 中保留其已采集到的、先前输出的 before 身份；它不是新 producer。只对该 action 开始前已成立的来源窗口作比较，和其他受管 writer 重叠的对象沿用现有不确定性处理。大量观察使用原有 digest 绑定的完整 capture，展示摘要不截断事实。旧 observation 没有这个可选字段时只读取其原有事实，不补造未保存的观察。

旧 C 的事务完整性不等于当前来源仍有效。finish 的 replay 与只读交付审计共用同一 B 读取：按 C 的精确账本指针、输出路径及 producer generation 判断后续失效；不把旧 C 改称损坏，也不按同路径任意旧失效否定后继 C。旧形状没有可用指针时，无相关失效事实保留旧行为；出现相关事实而无法核对原来源窗口则如实报告当前来源历史不可验证，不猜窗口、不伪造迁移。正式新 producer 与后继 C 可以恢复当前交付；历史 C 与失效记录全部保留。

交付审计的 `passed/status=sealed` 仍只回答历史 C 事务是否完整；`current_output_source` 单独披露当前可变工作产物的 B 观察（无已记录失效、已失效或无法核对）。它不撤销历史执行事实、不阻止下游使用原冻结证据、不形成 analysis eligibility。无已记录失效也不证明从未发生未观测写入；读取当前工作路径时仍须核对所引用的冻结身份。finish 当前交付的重新装配才据这些事实重评。

这不证明能够检测所有元数据伪造：从未被观察到、且全部身份字段已恢复的写入仍需 Core 的物理写见证；断链后同 inode 同字节重算也不能仅靠两端快照与时间戳回拨区分。首次观察持久化失败时不得普通成功或确认旧快照来源已经恢复；未持久化且丢失的观察不能在重启后补造。该限制不授权改账本、回拨元数据或绕开现有真实 producer 接线。

无结果 producer 的 check-only 任务，如 B 中存在与当前 A 的明确参数冲突，记录 `parameter_lineage_unresolved` 缺口，不谎称已证明相关或无关；没有这类冲突时不新增整体拒绝。该类任务的精确相关性关系、真实 Slurm 终态输出接线及实际参数使用验证仍未完整实现；不能从本地 file/glob 试验推定为已解决。

三件套的中立名称统一为 `experiment_*`。元数据只承载 `record_kind`、`delivery_id`、`delivery_owner`、`schema_version`、`envelope_sha256`、`artifact_role`，Core 冻结时附加实际冻结标记与时间。交付内容、账本指针与核验结果放在 payload，不再双写 `operation_closure_*` 或 scientific 特有的控制字段。旧协议 run 不作隐式转换。

**可恢复事务与交付纠正**：finish 在写三件套前持久化交付 manifest，逐一准备三件的精确身份，按 raw → clean → log 冻结，最后幂等写入该 closure 的一条 finish 记录。未提交事务的重入只补齐原交付，不混入新参数；已封存后，同请求且相关事实未变时原样重放，新交付主张或相关对象纠正则重新核验当前 A/B，形成后继 C，不重跑实验载荷。后继保持三件套 artifact ID，通过 Core amendment 增版本；完整前版 manifest 归档，前驱身份、目标版本与新 pending 计划在任何 head 修订前持久化。恢复复用精确目标版本，不因中断多造版本；审计与 finish 共用当前 manifest，不另猜“最新”。无关观察本身不触发新版本，历史失败不删除，C 纠正不改 A。

JSON 身份比较保留类型；可见账本行仍须确认持久化才能作为已提交交付。该保证覆盖节点支持的写入口和进程中断恢复；Core 尚无跨三件套的原子冻结或冻结 CAS，普通 Core reader 也不受节点事务锁约束，修订途中可能看到混合 head。节点当前事务未提交时审计不得称 sealed；全框架原子发布及中断完成接线仍属 Core，不能声称已解决。新事务 schema 不隐式迁移旧 run；被测旧实例继续使用其固定代码与历史记录。

## 7. 视图与引导

每轮注入有上限的 delta view，只有事实：开放作业及状态、清单每项当前在不在、最近一次失败信号、当前 blocker 与权限、至多 1–3 条有依据的软建议。完整 dashboard 按需。视图替换零散 hook 注入。方法在 skill。

执行方式建议是软的：综合持续时间、资源、是否需跨调用、平台能力给建议并说明理由；模型可覆盖软建议，不能绕过 hard admission。未识别命令在有界本地跑：超时且进程树确认终止 → 该 action 记 timed_out，目标默认未满足；终止不明 → unknown，禁止自动重提；是否改走作业由模型决定。

**工作计划（模型拥有，非权威；Codex 44 / 用户 09-23 质疑）**：删掉的是模型必须先办理、冻结并维护的 route 状态机，不是模型的专业规划能力。大型 WRF / MOM6 / 多阶段训练 / 参数矩阵 / checkpoint-restart 需要一份简洁、可调整、跨会话可恢复的工作计划：阶段与依赖、正式输入与环境前提、本地动作与受管作业的分界、各阶段成功检查、失败分支、最终交付。它是模型的可变工作假设，写在白板（`write_scratchpad`，每轮回注）；**不是 A/B/C 之外的第四套权威**：不决定权限、作业真相、产物归属或能否诚实 finish；B 的事实永远优先于计划文字。小型有界任务不强制先写计划。新证据改变判断时直接改计划并简述原因，没有 amend / revise 手续。"没有计划"或"计划过时"本身不得拒绝 action 或诚实 finish；只有具体 action 的权限、风险、资源与幂等条件参与 admission。同一 run 被平台恢复（checkpoint-resume，同一 State）时一页纸同时给出目标、最近工作计划（醒目标注为模型自己写的、非权威）、已发生事实、开放作业与未满足交付；跨 run 只在正式 handoff 携带了工作计划时才成立（Codex 46 口径）。专业 skill 提供领域计划模板与检查点（hpc-build：官方入口/依赖 → 工具链与环境 → 配置 → 构建 → 测试/运行 → 产物核验；longrun：staging → 资源与提交 → 观察 → 终态 → 输出核验），只帮助思考，不要求填内部身份，跳过不适用阶段不算违规。

**软件与执行位置**：尊重用户指定的本机、WSL 发行版或服务器，以及已有软件、环境和安装目录。位置可以随实际步骤变化，执行事实由现有 action/job 记录绑定，不要求模型办理路线或环境登记。项目内独立安装、缓存与源码外构建是默认建议，不因路径在项目外就否决 Core 已实际授予的写能力。节点路径角色、声明、计划和 artifact 都不能替代 Core 授权；框架状态、其他项目及更具体的只读边界仍受保护。

探测、安装、自检及实际运行使用同一目标环境；未登记不等于未安装。没有用户指定的初始化脚本时沿用目标环境，不强制创建脚本或环境档案。环境脚本也必须走既有执行边界，不在宿主裸执行。现有软件优先复用，必要安装可使用包管理器或源码构建；真实失败如实报告，不以优化建议、环境分类或缺内部手续制造新门。

通用 WSL/SSH 执行目标、凭据交付、实际进程隔离及平台恢复属于 Core/平台执行能力。Experiment 维护自身 Slurm adapter 的可选 SSH 传输、提交、查询、取消、ACK 恢复与结果回传，复用个人 SSH 配置及现有 intent/job/nonce；这不构成通用远端安装服务。组织服务器是可选接入方式，不是个人 WSL 或 SSH 主机的强制部署形态。节点只能使用已兑现的能力，缺接口时给出精确 owner 与恢复条件，不能靠放宽提示冒称已能远程执行。当前实现与剩余接线见 `flexible_execution_handoff.md`。

SSH 作业的第一次可信终态只由原 `job_terminal` 冻结远端输出窗口。后续本地镜像以同一 B 账本的 `job_output_collected` 收据引用该终态、远端身份及传输哈希；投影仍使用原 job producer，不另建 action 或成功退出码。不变、未知或身份不匹配的远端文件不能通过下载升级成新结果。回传失败可重传，不能重投原计算或改写原终态。完整内容哈希不可得、扫描截断等限制如实保留。

## 8. 授权 authority

外部提交遵守用户和平台的授权范围。首次提交尚无授权或超出已有授权时，由 Core 按策略处理。授权内不重复询问。高危问人清单短且固定：删数据根、越出网名单、参数偏离 prereg、越出包络。

普通 SSH 新作业沿用调度器的项目绑定。Core 的 `bound_resources(state)` 确认当前用户在本项目可用的连接时，Experiment 直接通过 `submit_job` 提交。平台对界面登记和通过工具登记的有效连接采用同一规则。单靠资源列表、探测成功、任务文字或预演结果不能取得授权。已有审批仍核对原操作。只读约束、预算、传输和实际连接校验保持生效。此授权不扩展到取消、其他调度器或将旧作业转移到新连接。

**取消**：普通 Experiment 只能取消本 run 拥有的作业。取消别人的作业不能靠高危确认升权；必须有任务明确目标与平台独立的 ownership / admin authority。

skill、模型、命令头都不能提升权限，也不能把 missing capability 写成 enforced；skill / KB / profile 只提供专业方法，不授予权限、不改变物理能力声明、不成为任务 authority。

## 9. 跨 session、ownership 与 protocol epoch

- 跨 session 的唯一原因是物理的：作业活得比会话长。机制是账本 + 同 run 互斥锁：任何新会话可只读账本；只有权威 owner 可写入、reconcile 或 cancel。重开时 owner 先补记空窗期的调度器事实。
- 谁在什么时候重开归编排层。Core 没有自动唤醒 / lease / reaper / ownership transfer 之前，不声明无人值守跨 session 闭环或彻底无孤儿；只声明账本可重开读取、开放作业可见且可由 owner 取消。
- **protocol epoch cutover**（用户已确认不兼容旧 run）：新协议不读写旧控制状态；旧终态只读；旧 artifact 只作带 provenance 的显式上游输入；旧开放作业由旧 owner drain，否则 blocked；不双读。
- 范围外机制的映射：data request → A（正式输入）与 B（受管 child 回执）；verdict / sediment / supersede → C 的版本化交付与下游判断；三者不持有 Experiment 控制状态。

**终止边界**：所有候选结束由 Core 的同一个 completion 入口处理，不能靠模型记住 finish 或一次性 hook 布尔值保护真实作业。观察器只提供事实和限制，异常不增加结束许可。节点不可另建平行结束状态机。

**能力声明**：开放作业的结束判断已接入 Core；其实际覆盖范围由代码与对应平台验收证明，不从旧阶段名称推断。真实远程隔离、接管和调度能力仍须分别验收。

**Core completion**：Experiment provider 只读实际 action/job 账本，存在仍开放或 unknown 的资源时保留原 owner 与现场，不盖已结束印章；无法读取真实 effect 状态时同样保持未知并可恢复。没有开放资源即可交付实际结果，不要求 A 格式齐全、C sealed、三件套或 finish 记录。可选交付审计失败作为 observation_unavailable；不能把它解释成无作业、任务成功或重新审批理由。所有候选结束共用该入口，运行时处理 checkpoint、恢复和取消。

**S1d-final（Codex 48）三条事务口径**：
- **A / scope**：用户与平台拥有 A，节点账本保存当前 run 对所选任务的持久索引；Core 合同存在时遵循 §2 的精确读取与重评规则，不能让节点收据成为第二授权源。首条 `run_bootstrap` 记录 typed prereg 状态、scope、basis 与 startup blocker，`project_run_authority` 统一投影。
  未绑定 Core 合同的节点输入仍是 exact union：`none{reason}` / `pending` / `bound{artifact_id, version, content_hash}`。bound 必须核对精确冻结身份；invalid、显式 pending、legacy、mixed 是 scientific signal，但仅令相关正式输入不可消费，不全局阻止探测、获取输入、诊断、取消或诚实报告。legacy 两键不作身份解析；Core 路径中的旧提示只留 witness、不覆盖合同。
  省略 prereg 不等于显式 pending，更不是 operation 证据；exact none 也不替调用方选 scope。普通 retry 不修改既有 scope 或合同；同合同同绑定可用性恢复不换任务、不重跑动作。`execution_params` 只是参数 witness；action-specific admission 只能依据显式 artifact/package binding，不能解析命令、代码或自然语言来猜消费。
- **bootstrap**：先建立持久记录 owner，再读取原任务与准备事实。owner 未就绪时不得产生无人记录的副作用；可选 obligations 快照、远程包络或单个工作目录失败不锁死无关本地动作。原任务要求由既有精确绑定与输入见证认证，快照失败不能把真实 required 变为空清单，也不能采用已改变的恢复输入。目录声明不增加权限，物化和展示都查询 Core 实际可写范围。失败信息由运行时提供，不要求模型修内部元数据。
- **closure**：显式选用专业报告时，既有 manifest 与冻结事务保持幂等，可中断恢复，不重新执行原载荷。它保护该份报告及来源，Core 不把 closure 完整性当成普通节点完成许可。已有部分文件始终按真实身份可读，历史报告不被伪称新主张已获核验。

## 10. 现有概念处置表

| 概念 | 处置 |
|---|---|
| 沙箱、路径角色、资源限制、出网名单；高危暂停（清单收短到 §8） | 保留为边界 |
| 作业提交（框架生成脚本）、调度器事实、取消、nonce | 保留为 B 事实与生命周期不变量；reconcile 能力由 adapter 声明 |
| 诊断规则跟着结果走、调度器 kill 行、终态 references | 保留为证据与方法 |
| skills、能力发现、数据请求契约、verdict、sediment、supersede | 保留（后四者按 §9 映射） |
| raw / clean / log 与冻结事务 | 作为按需专业报告保留，不是每任务套餐或通用完成许可证 |
| census 的行动记录、作业回执 | 升为 B 的 action / job evidence |
| required obligations 与交付物清单 | 新的 A 派生物；取代路线 expected_outputs、ROC refs |
| action 级 output observation + capture 命名空间 | 新的 B 事实；取代 attempt 级 sha256 归属与见证 |
| 独立核验报告 | 新的 C 证据，按风险触发 |
| execution route / step / route_step_id / effects / 修订 / recovery_basis / envelope | 删除 |
| classify_experiment_scope、preflight、verify_external_job_execution、finalize_external_job、reconcile_external_submission、orphan 登记、handoff task、record_operation_completion、set_deliverables 一类前置表单 | 从模型面删除或不建 |
| 零散 loop hook 注入、拒绝点出口文案 | 删除大部分；拒绝点只剩边界类 |
| 谁触发重开、Core authority pause、UI / CLI 派发一致、lease / reaper / ownership transfer、根 tests 引用 | 跨 owner |

## 11. 专业能力层

分层规则：共同能力进内核；领域方法进 skills（先作候选，经审计、合并、按需加载后再定；允许隔离的应用 profile / parser / validator skill）；平台差异进 capability discovery 与 adapter。能力层只新增事实来源与方法，不新增控制状态。

**验证是 Experiment 的职责**：不裁决最终科学意义，但必须执行并报告任务约定的验证——schema、单位、范围、缺失值、参考解、守恒量；结果进 clean_results，任务约定为 fatal 的进 §6 谓词。

能力域（模型判断 / 共同不变量 / 方法与平台接口 / 交付证据）：科研协议执行；数据与 IO；源码构建与环境；调度器与长作业（adapter 四件契约 + 声明的 reconcile 能力）；并行与加速（rank 级事实按平台可提供的最细粒度并披露缺失）；checkpoint / restart；性能测量（步骤行、日志、profiler、应用计时，标注不确定度）；故障诊断（通用层只送达、判重、指向文档；应用修法进 KB）；可复现性与 provenance；专业工作流交接；AI 训练与推理（模型 / 数据 / 代码身份，model / optimizer / scheduler / scaler / RNG / sampler 的 checkpoint 集合，mixed precision、NaN / Inf / OOM，分布式指标聚合与确定性，推理 warmup 与延迟分布）。

承载力检查（八类：HPC 构建、真实 Slurm 单作业、参数矩阵 / array、checkpoint、MPI 部分 rank 失败、长作业大输出、scientific 三件套、AI 分布式训练与推理）的结论：都不需要第二个状态机；缺的是候选 skill / references / adapter 与两条清单语法（矩阵展开、分段产物）。模拟器只作前测，对应能力只在真实 Slurm / MPI / GPU 上验过后才声明。

专业度验收看六件事：框架是否强迫模型复述已知事实或办理 bookkeeping；已知事实能否一次取回并允许健康刷新；是否发生重复物理副作用；中断、失败、纠正后能否收敛；任务是否完成、不能完成时是否诚实交付；不同正常能力的模型是否都不依赖内部 ID 与生命周期术语。轮数与 token 只作趋势诊断。

## 12. 验收与复杂度预算

本地代码回归只能证明已覆盖控制路径。正式 App 验收必须使用实际加载的候选代码、用户材料、正常会话派发和真实产物；远程调度能力只有在真实平台完成对应验收后才能声明。运行成本、流程完成率与科研成稿质量分别评估，不以编译成功或模型评分代替。

每个事实只有一个 owner；新增真实能力应移除已被取代的旧控制权威。不得因为发现一个格式错误而增加新审批、全局状态机、关键词豁免或模型自填表单。普通同步子进程与 Pool 共用实际资源、取消和进程树收尾；只有实际跨调用存活的工作需要持久作业拥有者。依赖服务先探测同一执行环境，只准备真实缺少的依赖，未知准备结果保留原操作且不盲目重做。

## 附：S1d 原子切换——被移出 v3 harness 的 hook 与它们的承接者

每个被移除的 hook 原来保护的物理不变量，及其在 v3 里由谁承接。没有承接者的不删。

| 移除的 hook | 原来保护什么 | v3 承接者 |
|---|---|---|
| `experiment_contract_audit`（on_end） | 结束时机械审计 verdict / sediment / 执行证据闭环，失败则把 run 判 blocked | 闭包一致性由统一 `finish` 与只读交付审计承担；科学意义交下游。不能再按旧 route / 旧 closure 草稿否决已交付的 run |
| `external_job_handoff`（on_end / on_before_finish） | 否决未收尾外部作业的结束；为每个未 finalize 的作业建持久 workflow task | `finish` 保存一次交付快照。外部作业的身份保留在原执行记录中。Core 等待原调度器回执或经确认的进程退出后释放运行，期间可以取消。 |
| `external_job_reconciliation`（on_turn_start） | 启动时对账 dangling 提交，防续跑重复提交 | 提交前持久化 intent + nonce；`scheduler_adapters.resolve_lost_ack` 按 adapter 声明的能力 reconcile，查不了保持 unknown 绝不重提 |
| `route_block_resolution`（on_end） | 从 transcript 推导已被后续成功消解的路线阻塞 | 没有路线就没有路线阻塞 |
| `secondary_experiment_log_recovery`（on_end） | 缺 experiment_log 时生成最小不可分析记录 | 普通结束直接交付实际文件与事实；专业报告可选，不制造缺失占位产物 |
| `sediment_closure_advisor`（on_turn_end） | sediment claim 被拒 / 冻结日志未闭环时注入恢复指引 | 不恢复旧 sediment 收尾手续；执行记录交付与下游意义分开 |
| `experiment_skill_router`（on_turn_end） | scope 确认后为 scientific run 路由 SOP | scientific-results 按需加载；不恢复旧 router |
| `execution_supervisor`、`execution_control`、`strategic_review_injector`、`plan_before_compile`、`provisioned_build_tracker`、`critical_rules_reminder`、`workflow_frame` | 中途提示、DAG 证据推进、战略复盘、规划脚手架 | 都是"引导"类，不保护物理不变量；v3 的引导只有事实型 delta view + skills（governing §7）。失败信号由 `generic_failure_detector` / `repeated_error_detector` 继续给 |
| `turn_one_briefing`（含 `path_role_convention`、`prereg_binding_briefing` 两部件） | turn-1 路径角色契约与 prereg 绑定简报 | `experiment_v3_bootstrap` 的一页纸；`task_briefing` 与 `data_source_reachability_preflight` 两个事实型部件保留为独立 hook |

保留的安全与运行观测：`preprocessing_boundary_audit`（仅本次运行的文件名/命令启发式线索，不判违规、不写长期 pitfall，不替代权限与正式输入核验）、`repro_snapshot`、`output_corruption_sentinel`、`generic_failure_detector`、`repeated_error_detector`、`experiment_scheduler_facts_router`、`gpu_skill_injector`、两个 ask nudge。

**工具面复核（S1d 全量测试后）**：按"是否属于自然工作循环"重判，五个曾被机械移出的工具回到模型面——`web_fetch` / `web_search`（查官方文档是诊断的一部分）、`write_scratchpad`（白板）、`create_claim`（KB 死路沉淀，skill `hpc-build` 依赖）、`preflight_build_resources`（纯建议、从不阻塞、不问）。仍退出的是有仪式或裁决性质的工具。

**状态视图注入策略**：`experiment_delta_view` 只在 v3 就绪的 run 上、且视图内容较上轮有变化时注入一条 system 消息；旧协议 run 与无变化轮次零字。每轮无条件追加会把工具结果从消息尾部挤开，也等于强迫模型复述已知事实。

**共享工具描述里的旧词**（`save_artifact` / `freeze_artifact` 的 amend、`dispatch_data_request` / `reconcile_data_dispatch` 的 receipt）归 framework owner，节点不越界改；已作为交接项登记。
