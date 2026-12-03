# 参考文献

- 每条 BibTeX 必须有可解析的 doi 或 arXiv 编号或 url；三者都没有的条目不写。
- 只写你确定存在的文献。作者、年份、题名、刊物必须与真实出版物一致；不确定的宁可不写。
- 核验状态见 `read_bibliography`：`invalid` 是无效标识，`mismatch` 是元数据不符，`unavailable` 是暂不可核验，不能写成已核验或不存在。网络不可用时保留草稿并在作者备注说明；`resolved` 也不证明文献支持具体句子，读取网页自身的期刊引文元数据可以发现指错论文或作者的问题；只有可达性时仍须打开原文。
- key 用 `作者姓小写年份关键词`，如 `mensh2017rules`。
- 类型：期刊 @article，会议 @inproceedings，预印本 @misc 加 eprint/eprinttype=arXiv，软件与网页 @misc 加 url 与 urldate。
- 中文文献用 @article 并给 language={zh}。
- 每篇文献必须在正文里被 \cite 至少一次；正文里出现的 key 必须在这个文件里。
- 引言的文献要「说它们做到了什么」，不要成串挂尾。

审读引文时把原稿那句话与原文中支持它的段落放在一起。原文报告的是设计、推导还是实测？研究对象、条件和结论强度是否一致？一串引文中只有一篇支持时，将其放在对应分句之后。参考文献条目的题名、作者和链接要对应同一版本，记录缺少全文时实际能核实到哪里。

For an imported or directly edited library, read_bibliography(verify_keys=[...]) checks selected existing entries against public metadata without rewriting the author’s BibTeX. Use it for pivotal or suspect citations when external lookup is allowed. Read the cited original passage to distinguish a proposal, a measurement and the specific comparison actually established.
