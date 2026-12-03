# Writing tools

主作者使用正常平台工具，不调用隐藏章节作者。

| 工具 | 作用与边界 |
|---|---|
| read_file / list_files / search_files | 全项目直接访问，章节不是访问边界 |
| read_writing_source | 文本和 PDF 提取、来源哈希、字符分页；扫描件明确需 OCR，提取不等于验证 |
| read_argument_context | 整篇实际稿件和 Methods 分页；reviewer 读冻结对象；expected_revision 防止跨改版混读，不调用模型或裁决科学 |
| read_claim_context | 将争议论断、原件和已保存计算并列；不把原件结论当作验证 |
| read_dossier | 材料导航，保留无标题正文，展示未索引原因；可直接读取索引外原件 |
| load_writing_guidance | 按需 craft + 实际任务/简报/全稿论证；不调用模型 |
| write_file / edit_file | 主作者直接写实际稿件和论证工作记忆 |
| execute_python | 复算已有数据，也可直接生成普通数据图；脚本/检查存 analysis，匹配PDF/PNG存 manuscript/figures，不改原始证据或伪造图审记录 |
| configure_manuscript_project | 以 source_path 或 source_dir 别名选原工程目录/ZIP；返回真实根和入口，不迁移目录；两参数并存须指向同一输入 |
| write_brief | 可选工作记忆，非交付或结束手续：体裁、语言、原始任务和修订要求、目标及明确必答问题；返回实际工程/入口与该体裁可选变体；已有工程继续原位编辑 |
| write_outline | 可修改的论证与真实章节顺序；证据可用导航 ID 或项目路径#定位，存在不等于支持 |
| read_bibliography / write_bibliography | 文献身份核验；标识可达不证明引用支持 |
| run_node | 普通研究、文献、图表及独立审读委派；请求具体缺口及判别目标 |
| request_figures | 按现有图服务契约传来源、比较目标和约束，可复用有效原图 |
| render_manuscript | 编译选定原工程入口，无工程才装配脚手架；实际编译输入绑定 PDF，科研证据单独观察，不改作者原工程 |
| read_pages | 返回逐页抽取文字；实际看图使用 inspect_visual_source；如实标注尚无实际视觉输入 |
| inspect_manuscript | 显式以最多4页一批发送最终 PDF 像素；默认整篇（单次最多40页），精确报告未看页；作者看当前渲染、reviewer 看冻结对象；不重渲染、不设交付门 |
| inspect_visual_source | 实际原图/PDF页/裁图观察；host dispatch 与原参数绑定回执，provider ID 重用不借用旧图 |
| referee_review | 完整源码快照及同版 PDF → 正常 `_reviewer` → 原生 critique，无固定三轮上限 |
| write_author_notes | 来源、待办与操作缺口；不能替代论文中真实科学局限 |
| submit_manuscript | 导出真实源稿/当前 PDF；作者阶段、原生审读与缺口分开记录，不据阶段决定任务结局 |

旧 draft_section/revise_section 模块仅为迁移兼容保留，不在生产 whitelist。
作者备注、本地 JSON 报告和模型分数不能代替实际证据或原生审读凭证。

交付与结束：submit_manuscript 导出已有实际源稿/当前 PDF，无需先补 brief、备注或评分；质量阶段仅为作者标记。writing_delivery_observation 在结束后只读记录真实源/PDF/review与未核验范围，不决定生命周期或task outcome。

`must_haves` 优先保留用户原文字符串，默认由独立审读核查；对象须含非空 `text`。
只有用户明确要求且受支持的机械条件才写 DSL，不从示例或体裁捏造引用数量。
非法条目或规则会明确返回原要求和错误，旧简报保持原样，不通过静默丢约束来修复调用。
