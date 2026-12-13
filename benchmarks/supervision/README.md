# 委托中途的决策回放

从一次真实决策之前截取记录。两次对照的委托、参数、已知事实保持一致，只替换要检验的条件。在回放后单独核对原始证据和后续结果。未公开的研究数据保存在项目外部。

```sh
python -m benchmarks.supervision.replay prefixes.json
python -m pytest -q tests/test_supervision_replay.py tests/test_delegation_supervision.py
```

输入是一组按时间排序的观测。下面的例子能区分查询成功和作业失败。删除第二行提议或加上 `--through 1`，只有失败的事实，无需委托方作决定。保留原样重投提议，运行时会请求判断，并把未执行的提议标成 `deferred`。保留原委托不授予重投许可。工具参数仅供比较，回放不会执行命令。

```json
[{
  "case": "retry",
  "node": "experiment",
  "goal": "估计测量误差对主要结论的影响",
  "assignment": {"task": "核对一组校准样本"},
  "history": [
    {"turn": 1, "tool": "submit_job", "arguments": {"command": "calibrate"},
     "result": {"status": "success", "state": "failed", "exit_code": 139, "job_id": "sample"}},
    {"turn": 2, "tool": "submit_job", "arguments": {"command": "calibrate"}}
  ]
}]
```

- 只把有送达证据的内容填入 `delivered`。工具成功返回的一整份原文和实际请求中的一页可能相差很大。页码、归档、再次取回以及证据可见性由 `test_budgeted_evidence_reads.py` 在真实请求边界检验。
- 有可信作业身份时，`source` 写对应的流标识，`lines` 写当时已收到的完整行。流中可包含一行 JSON，例如 `{"research_progress":{"seq":1,"unit":"control","outcome":"reference unavailable","issue":"comparison unresolved","evidence":"controls.csv"}}`。只有原始字段参与判断。补做的检查或新增的事件另设对照，不能当作历史上已送达的信号。
- 默认只记录是否请求判断。`decisions` 中的 `null` 表示没有取得决定。若需看模型选择，可在获准使用数据的环境中把现有客户端传给 `await replay(case, through=turn, client=client)`。模型只可调用 `guide_delegation`。它调整或收回委托后，旧轨迹后续动作不再适用。
- 这是对一次委托、同一版程序和输入、未发生用户改口的局部回放。改动后重新截取一段。不要将后续版本的任务、完整日志或最终成品放进早期输入。回放不模拟资源竞争、网络故障、命令实际执行或系统的完整研究循环。

## 验收

先写清什么证据足以改变决定，再看输出。查看是否重复提交、是否丢失部分结果、证据能否真正到达执行者、是否过早停止健康作业、理由能否指向可核验的前提。对照可选同样等待时间下不同的有效样本、同样成功退出下不同的内部检验结果、同样阴性点估计下不同的置信区间。完整干预需要另取运行记录，核对请求、决定、接收、应用及下一个实际动作。收到建议只能证明通信成功。
