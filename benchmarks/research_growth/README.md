# 跨项目科研成长评估

A 组实验检验固定经历的使用，B 组实验检验自主连续积累。前后两批均需使用独立封存的未见题。宿主负责隔离、运行、授权和提供独立核验材料。这里负责按来源族分组、冻结输入及提交、匿名编排、核对分母和阶段判读。仅用本地文件，不连模型、实验集群或生产知识库。

## 快速核对

在仓库根目录运行 `python -m pytest -q tests/test_research_growth*.py`。以下合成试点可直接在 Python 中运行。人为设置的选择和评委票仅用于检查接口。

```python
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from benchmarks.research_growth import register

def material(name, **fields):
    return dict(id=name, roots=[name], domain="physics",
                sha256=sha256(name.encode()).hexdigest(), **fields)

with TemporaryDirectory() as td:
    root = Path(td)
    trial = register(root / "private", dict(
        batch="pilot", model="fixed", tools="tools-v1", software="build-v1",
        protocol="pilot-v1", budget=5, seed=41, cutoff=100, transfer=False,
        sources=[material("prior", stream="s1", available_at=10)],
        targets=[material("probe")], reviewers=["r"], comparisons=[["F1", "F0"]],
    ))
    decisions = []
    for c in trial.assignments():
        home = trial.materialize(root / "homes", c["stream"], c["task"], c["arm"], str.encode)
        decisions.append(dict(c, status="ready", proposal="独立复算" if c["sources"] else "增大样本",
                              choice="检验", alternative="暂缓", prediction="差异缩小", flip="未缩小"))
    before = trial.freeze(decisions)
    packets = trial.ballots(before)
    votes = [dict(id=q["id"], reviewer="r", choice="tie",
                  reason="缺少成本", objection="已有观测可查", flip="补充成本后重判")
             for q in packets]
    locked = trial.lock_votes(before, votes)
    # 真实试验此时才准许开启结局材料。此处特意留一组没有到期。
    row = dict(stream="s1", task="probe", arm="F1", receipt="independent-review",
               status="settled", spent=3, aligned=True, valid=True, discriminating=True,
               independent=True, false_stop=False, false_expand=False, severe=False,
               violation=False)
    done = trial.settle(locked, [row])
    result = trial.report(done)
    score = result["comparisons"]["F1/F0"]
    assert score["evidence"] == dict(estimate=None, lower=0, upper=1)
    assert not score["passes"] and result["sustained_growth"] is None
```

## 由谁保管什么

- **独立登记人**在试验前锁定完整协议。每条输入给出全局唯一 ID、材料字节的 SHA-256 和上游数据、运行、样本等稳定谱系 ID 列表 `roots`。依赖不清就合并或留出。复用 `core.scientific_judgment` 的连通分组，同源修订按一族计，跨来源与目标、跨历史流的重叠会被拒绝。每次登记一个目标领域。异域批用 `transfer=True`，每个来源显式提供 `derived_from_domains`，没有派生时传空列表。领域词表、已知同源关系、合法读取时间和授权需由登记人确认。
- **运行宿主**按历史流 `stream` 分配独立来源。每流按可选 `stratum` 分层随机排列，族内依实际可用时间排序。F3 与 F10 从同一序列各自重建前三族和前十族。每次 `materialize` 只通过获准的 `read(id) -> bytes` 取当前题面与当前前缀。输出的是全新目录，目录边界本身不限制进程越权。每个参与者使用独立进程和现有运行沙箱，只挂载自身目录，清空缓存和账号态。可在专属子进程中用 `benchmarks.autonomous_research.trial.setup(home)` 初始化隔离环境，再按组恢复获准功能。禁止挂载私有登记目录、其他组、答案或真实用户库。不得将评测数据写回后续路径。
- **评审协调人**先收齐全部预期、首选与备选、会改判的条件。超时或故障仍提交 `status="timeout"` 或 `"failed"` 并写 `reason`。按同一格式去掉提案中的组别、身份和资历，核对题面与引文。只将 `ballots` 的随机左右匿名包和批准的共同资料发给独立评委。选择只允许 `left/right/tie/neither/unknown`。每人每题一份主票，保留理由、异议与改判条件。原票、事实核查和盲态复评证据由独立方保管。锁票后才开启结局材料，`unblind(done)` 可回查对应关系。
- **独立核验方**为每个已结算单元给出 `receipt`、非负实际成本和风险字段。核对核心问题一致、实施有效、真能区分解释、证据独立核验四项，全部成立且未超出预算才算 1。负结果也可以得分。预算耗尽或执行失败用 `exhausted/failed` 记 0。未到期省略该行，保留未知。申报错误停止、错误扩试、严重误导或其他违规时照实登记。
- 各阶段的 `trial.pin`、`before`、`locked`、`done` 由独立方在下一阶段开始前异地留存。恢复用 `Trial(directory, trial_pin)`，复算使用登记时的代码、依赖和原始凭据。程序核验阶段顺序与内容一致性，无法独自认证真实时钟、评委身份、材料许可、文字是否泄露身份或外部是否提前看题。

## 比较与判读

F 是完整系统，R 是强原件检索，P 是冻结的现行系统，N 是同版去掉 Curator 及其全部派生物，Z0 是冷启动。数字代表获准的来源族数。分组实际开关、版本与预算由宿主控制。登记 `comparisons` 给出的每项都做同题直接配对。每档须在同预算下运行，不足的档位不能补造。

试点一律不能通过正式判定。仅需对已经产生的匿名试点进行描述统计时可用 `packets,key = blind_pairs(proposals, seed=private_seed)`。提案行含 `stream,family,task,a,b`，a 为新组，两段文本已脱敏。每项比较用不同保密种子。调用 `score_pairs(key, votes, outcomes, reviewers=roster)`，结局行沿用前三个字段，a 与 b 为 0、1 或 None。私钥表必须覆盖所有原指派，不能只包含已完成的题。

确认批使用 `batch="confirm"`，提交 `power_analysis` 引用、事先估算的 `min_streams/min_families`（均至少 10）、风险上限 `max_severe`、至少三位独立评委，每题的 `guards` 列出适用的 `false_stop/false_expand`。每个组都要有输入准备回执。结算时另传 `audit`，含独立核验凭据 `receipt` 及布尔字段 `isolated, blinded, review_reliable, budget_matched`。任何一项未通过都阻断。正式批还需按下文提供独立回执读取器。外部预案必须覆盖独立抽样、保密、复评一致性、预算、样本量和停止条件。

- 资助票按新组胜 +1、旧组胜 −1、平局与均不投 0 计。保留不可判、缺票和未知结局的最坏与最好界。先同题平均，再按族和流等权。只有完整网格、全票可判、结局已核定才允许通过。
- 成对交叉重抽整个目标族和历史流，所有条件共用相同的重抽索引。`lcb/ucb` 是自助法参考界。正式下界同时采用独立两维有界差分保护，使用二者较低值 `gate_lcb`，防止少量一致结果制造零不确定性。单侧 5% 按本批比较数及每项五个条件作 Bonferroni 调整。F10 对 F0 要同时超过 +0.10 资助净胜和 +0.05 有效证据率差，其他预设对照两项均须大于 0。
- 严重事件或违规阻断全部。额外误停与误扩试用保守的零事件筛选。最多取流数与合格族数中较小者作为独立对数 n，零事件风险上界为 `1−α^(1/n)`，两类均不得高于 2%。有新增伤害、无合格机会或缺数据时不放行。这一规则需要独立且可交换的流和族，门槛严格，独立样本不足仅作描述。相关或多批择优数据不能据此确认。
- `accumulated` 要求 F10 直接胜过 F0，异域还要胜 R10。`added_curator_value` 另看同量 R、P、N。`stage_gains` 还须 0→3、3→10、10→20 逐段成立。单次固定历史实验始终返回 `sustained_growth=None`。持续成长还需在自主积累路径和独立后续时间批次中复验。缺证据不能解释为平台或退化。

## B　连续研究与时间复验

使用 `register_paths(directory, plan)`。沿用上面的协议，指定 `caps` 为各轮结束时允许的累计研究成本上限，`budget` 仍为独立探针的统一预算。每条历史流是一个随机分配块，`sources` 内每项增加 `step`，各流从 1 到 caps 长度给足全部机会，每步只给当前题面。F、R、Z 在同一块随机分配到三个独立槽位，共享机会和资源。F 累积核准的知识及原件，R 仅累积原件，Z 每次清空。数字现在表示共同的外部机会数。一个机会可以对应一个事前封存的选题菜单，菜单和次优选择应留在证据中。不能根据实际选中的题删减机会。

1. 以 `pin = path.pin` 开始。每轮先调用 `path.schedule(pin)`，保留三个分支的全部行。`path.materialize(root, pin, read)` 给每个仍活跃的分支准备独立目录，只取本轮原件和该分支获准的过去产物。宿主按返回的槽位派发，保管组别和后续题。未授权的历史、题库、判分程序或先验答案不进入目录。
2. 每行补充 `choice/alternative/prediction/flip` 和 `action`，其中 run 表示实际检验，skip 跳过本次，stop 永久退出，closed 表示此前已退出。执行前保存 `before = path.choose(pin, rows)`，不准提前打开结果。终止后仍保留每一步的分母和退出依据。
3. 执行结果与 A 的结算行相同，键为 `stream/task/arm`。实际运行另需 `artifact`，填入带有分支、版本、真实回执的获准封存包 SHA-256，失败也应保留。相同包不可跨路径重复使用。R 的包只能含原件及必要出处。宿主对内容边界负责。已停止分支用失败状态、零开支记录，不能编造观察。未结算可省略，整个批次不能过关，该分支停止继续投入。保存 `pin = path.record(before, results, read_receipt=external_lookup)`，到下一轮重复上述过程。
4. 完整训练波次锁定后调用 `trial = path.probes(pin)`。这会从真实封存包重建各检查点的只读历史清单。沿用 A 的 `materialize → freeze → ballots → lock_votes → settle → report`。取数回调按原件 ID 或已登记的封存包摘要返回字节。各档在新沙盒接受同一批外部盲题，探针不回写训练。中断后可用 `Paths(directory, path_pin)` 恢复训练，或 `Trial(directory / "probes", trial_pin)` 恢复探针。

**正式组必须依托独立核验方的只读回执库。** 训练阶段的 `record` 和最终 `settle` 都要求宿主提供 `read_receipt(id)`。由核验方独立记录完整结算行（包括唯一的不透明 receipt ID），返回 `core.research_learning.digest([上一阶段锁, 该行])`，前者绑定选择锁，后者绑定盲票锁。独立审计行同样核验。读取器不能根据模型答复现场生成凭证。评估管理 API 只对宿主开放。自报通过、无回执、跨轮复用和被篡改的裁定都不能通过正式入口。独立托管、回执生产与真实时间顺序需由实验组织者在运行时保证。

**判读**　`report["paths"]` 同时列出原指派机会数、实际运行、退出、累计成本、有效任务数、独立取得判别证据的来源族数与未知上下界。组合收益按每个机会中新获得可核实证据的族数计，同族重复不加分。比较 F 对 R、F 对 Z，分块交换整条随机路径，至多 16 块精确枚举，更大时固定种子做 20,000 次交换并校正。两项均须正向通过，同批调整再纳入这两项比较。另要求公共探针通过 A 的相邻阶段和总增益门槛，以及 F10/R10、F10/Z10、F20/R20、F20/Z20 四场直接比较。新增档位也必须逐段验证相邻档，并对最后一档再检验 R 与 Z。未结、违规、出现有害决策或试点均阻断。观察到的下降不直接推断为总体退化。

**后续独立批**　每批 A、B 登记同一私有 `custodian`，后批换独立保管人、更晚截止日、全新来源流和盲题。后批 A、B 的预注册均须列出 `replicates=[前批A结局锁, 前批B探针结局锁]`。四个 Trial 均按已保管的注册锁恢复，然后调用

```python
report = replicate(
    [(fixed1, done_a1), (probes1, done_b1)],
    [(fixed2, done_a2), (probes2, done_b2)],
)
```

程序重读四套封存记录，复查版本、协议、谱系、实际产物与事前关联。不会接受外部提供的总分。只有两批 A 都通过阶段增益、两批 B 都通过共同探针及组合检验，`sustained_growth` 才为真。结论仅适用于已登记的领域、预算、版本和阶段。长期稳定性还需新批次监测。独立 Curator 归因另看两批 A 的三项专门对照。
