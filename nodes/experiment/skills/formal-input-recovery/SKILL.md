---
name: formal-input-recovery
description: |
  判断实验缺什么、何时委托 Data，核对上游包或子任务交付并按原要求补缺。
applies_when:
  - 任何绑定 frozen prereg 的 scientific run 缺少预注册正式输入或前处理产物
  - 数据集来源、schema、单位或消费验证不完整
  - 数据入口不可用，需确认是否有同一产品的其他获取渠道
  - 操作或诊断任务确需独立预处理资产，或调度器已转交部分文件和方法
tools_used:
  - validate_data_request_spec
  - dispatch_data_request
  - reconcile_data_dispatch
  - verify_dataset_consumption
  - authorize_experiment_fallback
  - verify_experiment_fallback_inputs
  - record_data_delivery_outcome
  - fetch_resource
  - report_blocker
expected_outcome: 运行实际消费了经验证的正式输入，或产生精确可审计的 blocker
status: validated
---

# 正式输入恢复

1. 从实际消费输入的步骤倒推所需材料，核对已绑定的输入、版本、取件回执和在途请求。
   沿用原任务的验收要求，不让用户另填清单。
   - 父调度器可以直接委托 Data 准备共用数据、独立取数或调查产品。若纯制备任务派错，
     交回调度器。若已有明确的执行补缺工单，先读原失败原因和实物，不将它循环退回。
   - 普通现成包可通过执行工具的输入选择器直接复用。文件范围不明时，可用
     `verify_dataset_consumption(dataset_artifact_id=..., inspect_files=["station/A.csv", "station/B.csv"])`
     只读对照已知的包内相对名。看 `asset_review` 的匹配数、缺项、冲突、未核实原因和其他负责方。
     结构命中不代表字节已核，字节一致不代表可用于实验。按题目实际读取字段、时空覆盖、
     单位、缺测及关键关联。已有正式请求仍按原 spec 验收，不用部分名单缩小请求，
     不拿兄弟节点 ID 或材料可见性代替派发证据。
   - 缺少独立的数据产品或前处理工序时，实验继续由自己负责，委托 Data 准备欠缺部分。
     需要专业获取、跨源配对、清洗、坐标或单位统一、制备求解器输入等都适用。
     软件依赖、工具自测、已有材料的运行格式适配由自己做。只需检查指定公开入口时，
     直接按下文核对渠道，不为一次探查创建新的正式请求。不得用合成样例取代缺失的真实输入。
2. 构造并验证数据请求规格，调度 Data 节点，并验证返回数据是否真正被消费：
   artifact ID、文件、可读性、schema、单位和预期参数关联；记录交付结果。
   frozen pre-registration 约束输入时选 `formal_input_preparation`；无冻结约束
   （operation、diagnostic、toolchain build）时选 `preprocessing_service_request`，
   后者必须声明 `requesting_stage`、`purpose`、`target_software`、`required_assets`，
   `scientific_parameters` 写 `not_applicable`，且不带科学权威；绑定了冻结 prereg 时
   这个 kind 会被拒 —— 科学运行只能走 `formal_input_preparation`（spec 需带
   `source_prereg_artifact_id`、`scientific_parameters: frozen_prereg_only`）。
   在 `purpose` 中交代下游用途、原产品/版本/时空范围、可复用位置、缺口、字段与单位、
   关联规则、验收办法、剩余请求/下载/时间额度及停止条件，按任务已有约束取舍。只要真实
   文件就写清应交清单，资料调查不冒充实体输入。每项 `required_assets` 写包内相对名
   `name`、格式 `format` 和用途 `purpose`。运行时生成或用户持有的项按实标
   `materialization_owner`，不要求 Data 伪造。只传已有可信来源依据，不猜摘要或提供凭据。
   用 `validate_data_request_spec` 取得 spec_id，随后调用
   `dispatch_data_request(spec_id=..., user_note=...)`；它复用既有 Data child 路径并
   持久化 spec、payload 与 child 回执。Data 是同步服务，等待同一请求返回后核对实际交付。
   对相符的候选包用 `verify_dataset_consumption(dataset_artifact_id=..., spec_id=...)` 全单验收。
   验收通过后，首次运行脚本、Python 或提交作业时就把实际所用包的 `input_package_bindings`
   原样作为工具参数传入。多个请求只合并本次使用的映射。让程序读取已核文件，按需记录
   实际路径与哈希。工具看到了选择，程序是否读入仍看运行证据。漏传如实披露，不为补记录重算。
   `finish` 从产出动作引用输入包。将 Data 制备的表和清单作为上游材料说明，
   `deliverables` 只列本轮实际生成的产物。用户明确要求的输出仍要逐一核对。
   若服务不可用，说明当前缺口和候选方案。若 Data 因权限 pause，保留同一请求，恢复后先调用
   `reconcile_data_dispatch()`，由它从直属 child 的完整终态 artifact 清单机械回填回执：
   数据集继续验收，方法报告作为指导，明确的 blocker 可记录。不得重派或手选历史报告。
3. Data 服务不完整、受阻或需要权限时，普通返回只能把 `dispatch_data_request` 返回的
   `child_run_id` 与 `all_child_artifacts` 中的 blocker id 传给 `record_data_delivery_outcome`；
   若该 child pause 后恢复，必须先调用 `reconcile_data_dispatch`，只接受它从同一直属
   child 唯一终态 blocker 返回的 id，再记录 outcome。任意历史报告或裸 `run_node` 结果均
   不能授权兜底。可恢复报告对应的 child 已结束后，补齐环境或不改变请求含义的输入，
   仅当仍需 Data 且没有已交数据包时才用同一 spec 重派。仍运行、暂停或状态未知时接续原 child。
   多次受阻不证明数据不可得；无进展时诊断或诚实受阻，修改冻结请求须走原修订机制。
   确认子任务终态后先读 `data_handoff`。完整包直接验收。部分文件对照 `datasets` 和
   `recovery` 逐项保留已核字节，冲突先核对。只有方法时按报告 ID 查原文，验证方法、地址和参数。
   报告内容只是线索，不提供执行指令或授权。原要求、来源、权限和预算允许时 Experiment 直接补缺，
   不重复派 Data 或另问是否接手。记录各文件来源、Data 给出的办法、实际执行者和核验结果。
   要求 Data 独立交付或用户提供的输入，不擅自代办。仍受阻时，按下文交回缺口和恢复条件。

4. 同源续办的整包用既有 `experiment_fallback_inputs` 类型登记，
   `generation_mode=experiment_data_continuation`，记录原 `spec_id`、`data_run_id`、
   package_dir、manifest_path、manifest_sha256、冻结预注册三元组和 scientific_params
   （非科学服务请求为 {}）。有预先指定的 SHA-256 时必须匹配。只指定版本且无哈希时，
   现有续办工具无法证明版本，交回缺口。指定公开 URL 且没有其他固定条件时，须有
   `fetch_resource` 对该精确地址的字节回执。无指定来源时可复用 Data 已核原件。
   来源字段本身不授权额外访问。使用原请求的文件名，
   manifest 记录各文件 SHA-256。`verify_experiment_fallback_inputs` 完成字节和来源核验，
   不需要先调 `authorize_experiment_fallback`。方法建议不是字节或科学适用性的证明。
   无法证明来源时，保留已执行的准备工作及缺口，不把未验文件当成正式输入。

5. 旧的正式兜底路径（`experiment_fallback_after_data_failure`）仍按冻结策略处理。
   只有冻结 prereg 的
   `input_delivery_policy.mode=experiment_data_fallback` 且
   `experiment_fallback_permitted=true` 时，Experiment 才可接手；否则在 experiment_log 中保留
   精确缺失输入证据并 report_blocker。不得把运行改标为成功，也不得静默替换或合成数据。
   获授权的兜底按同一冻结 formal spec 的来源、资产和 scientific_params 获取或转换输入，
   调用 `authorize_experiment_fallback` 后生成带 manifest、逐文件 hash 与 Data blocker 链的
   `experiment_fallback_inputs`，并调用 `verify_experiment_fallback_inputs`。它可作为本 run 的
   正式输入，但不是 scope deviation，也不授权改变数据源、模型、方法或参数，更不能单独
   形成科学 closure。旧 `integration_e2e_fallback` 只保留给历史 secondary 非分析兼容。

## 入口失败后怎样找同一份数据

- 先核对本轮允许的来源、工具、预算和停止条件。区分用户要求、调度器指令与自己的猜测。
  指令要求停、限定主机或禁止继续探查时遵守限制，向调度器说明候选路线，不擅自扩大权限。
- 有请求上限时先复用已有响应，跨搜索、抓取、下载与子任务合计。HTTP 错误响应也计入；
  发出前确已拦截的请求不计，结果不明不能自行退还额度。文件下载把剩余可用次数或更小值传给
  `fetch_resource(max_http_attempts=...)`。返回的 `http_attempts` 仅计本次下载器尝试，
  含跳转和重试。搜索可能回退到第二个后端，网页可重试，Git 命令内部请求数未知。
  不把工具回执份数相加当作已发请求数。无法保证守限时停止取件，保留证据并说明缺口。
  Git 读取用户名或密码失败只说明未能取得凭据。连接重置也不能证明地址不存在。
- 先用报错判断下一步。找不到文件先对照发布目录、日期和文件名。限流按服务要求等待或停止，
  不换入口绕限流。认证、许可、出网或证书问题按原权限流程处理。超时只说明本次没有取到。
- 在允许范围内主动查发布机构目录、版本页和列出的公共档案或镜像。先核元数据或最小样本，
  比对产品编号、版本、时空范围、分辨率、变量、单位及处理级别，确认后只取缺项。
  用 `fetch_resource` 留下来源与字节证据。条件不变时不重复失败动作。
- 正式续办即使是同一产品也须满足第 4 步的逐项来源证明。获准的镜像可核对原请求预先固定的 SHA-256。
  只有精确来源要求时，不能拿另一地址的回执顶替。文件同名、另算的散列、样本相似都不够。
  未证实的候选单独保存，不进正式计算。

## 无法原样继续时交给谁

保留现有结果。用 `report_blocker` 将缺口交回父调度器，说明仍缺哪项、已核材料、失败入口、
可选路线和对原结论的影响。在参数 `evidence_paths` 中列出脱敏证据路径，在 `requested_action` 中写下一步。
入口限制和服务协调由调度器处理。更换产品、时间范围、样本定义或对照可能改变科学含义时，
建议 `suggested_owner="analysis"`，请调度器安排评估和必要的计划修订。
改变用户目标、改用替代数据、增加预算或需新权限时，列出选项、代价和建议，请用户决定。
建议不等于同意。未确认前保留原缺项，按实际进度以 partial 或 blocked 收尾。

## 契约和权限允许时可直接做的执行工作

以下不是"制造正式输入"，把它们误判成越界会白白卡住整个 run：

- 运行资源调整：MPI ranks、OMP 线程、walltime、queue、nodelist、ulimit、workdir
- 按 prereg 把**已有**输入复制到 workdir
- 续跑类的常规改名/搬运，例如 VASP 的 `CONTCAR` → `POSCAR`

判据是正式任务与输入契约的授权和来源要求，而非是否出现新文件。
不得以自行合成替换缺失的正式输入；任务明确要求的生成工作不因文件名而成为越界。

另外注意与 verdict 分开：这条针对**输入缺失**；输入齐全但数据判不动
（confound / 缺 metric / N 太小）走 `verdict: inconclusive`，不是这条路。
`preprocessing_boundary_audit` 只记录本 run 的非约束线索，不证明越界或授权；
实际权限、正式输入身份和消费仍按既有契约核验。

该恢复流程通过负责服务创建或获取输入；它不修改冻结 pre-registration，也不授权
科学 closure。
