# 同类项目对照与产品收口（2026-12-02）

> 目的不是"把竞品功能抄一遍"，而是回答三个问题：
> ① 用户为什么选别人不选我们；② 哪些差距是真差距，哪些只是平台体量；
> ③ 以本仓现有工程能力，下一刀砍在哪里回报最高。
>
> 数据快照：GitHub REST API，2026-12-02。星数会变，结论按"能力结构"读，不要按星数排名读。

## 一、对照对象

| 项目 | 星数（快照） | 主形态 | 它最强的一件事 | 它不做/弱的事 |
|---|---:|---|---|---|
| [linshenkx/prompt-optimizer](https://github.com/linshenkx/prompt-optimizer) | 42.7k | Web / 桌面 / Chrome / Docker | 零安装、一键优化、纯前端隐私、四端分发 | 没有确定性审计、没有 CI 增量门禁、没有评委校准 |
| [promptfoo/promptfoo](https://github.com/promptfoo/promptfoo) | 27.8k | CLI / 库 / CI | 声明式 eval + 红队 + 多厂商矩阵；**2026 已并入 OpenAI** | 没有"零调用静态体检"；评分器可信度不披露；中立性随归属改变 |
| [comet-ml/opik](https://github.com/comet-ml/opik) | 23.4k | 平台 / SDK | tracing + 数据集 + 实验 + 优化器 SDK | 重部署；不解决"改一版提示词会不会更差"的零调用问题 |
| [confident-ai/deepeval](https://github.com/confident-ai/deepeval) | 19.7k | Python 库 / pytest | eval-as-CI、指标全、GEPA/MIPRO 优化器 | 不是提示词静态审计器；无中文提示词事故规则库 |
| [Agenta-AI/agenta](https://github.com/Agenta-AI/agenta) | 5.0k | 平台 | 变体管理、并排比较、团队工作区 | 平台型重入口；不做零调用门禁 |
| [stanfordnlp/dspy](https://github.com/stanfordnlp/dspy) | — | Python 框架 | 用程序化优化器替代手写提示词 | 学习曲线陡；不提供审计/交付报告 |

补充参照：Langfuse（MIT core，tracing + prompt registry + dataset evals）与 Phoenix（OTel tracing）代表"可观测性平台"路线。它们和本仓不是同一入口，但会吃掉"团队要一个提示词资产库"的需求。

**2026 的两个市场信号**：

1. **promptfoo 已并入 OpenAI**（其 README 自述 "Promptfoo is now part of OpenAI"）。它仍是 MIT、仍可本地跑，但"跨厂商中立评测"的叙事会被打上问号；这对本仓是机会——**中立、可审计、可自托管**可以成为明确卖点。
2. **prompt-optimizer 用 AGPL-3.0 + 四端分发拿到 41.7k 星**。它证明"零安装体验"比"算法更强"更能拿用户；但它没有确定性审计，也没有 CI 门禁，这正好是本仓不该让出的入口。

## 二、七个维度对照

| 维度 | PromptMaster | prompt-optimizer | promptfoo | Opik / Langfuse / Agenta | DeepEval / DSPy |
|---|---|---|---|---|---|
| 首次价值时间 | 中（装 Python / 配 Key 才能跑闭环；`check` 可零调用） | **极低**（打开网页/插件） | 中（写 YAML、配 provider） | 高（部署平台） | 中（写 Python） |
| 零调用静态审计 | **独有且系统化**（7 类事故规则 + 增量 gate + diff） | 无 | 无 | 无 | 无 |
| 提示词优化 | LLM 闭环 + 原稿最小改动 | **一键、多轮、双模式** | 以 eval 驱动，不主打生成 | Opik/DeepEval 有算法优化器 | **GEPA/MIPRO 等算法** |
| 评测/基准 | 版本化数据集、实验矩阵、基线 Δ | 原稿/优化实时对比 | **声明式矩阵、provider 最全** | 数据集 + 实验 + 在线评估 | **指标与 pytest 生态最成熟** |
| 红队/安全 | 注入用例 + 静态 suppressive/delimiter 规则 | 无 | **自动化红队/渗透** | 部分 guardrails | 无 |
| 版本/协作/资产库 | 数据集版本、library；无团队协作 | 本地历史 | 文件/git 为主 | **registry + 团队 + UI** | 代码/git 为主 |
| 评分可信度披露 | **独有：κ/AUC/Δ 闸全披露** | 无 | 无 | 无 | 无 |

## 三、真正的差距与伪差距

### 真差距（会直接损失用户）

1. **首次价值时间**。prompt-optimizer 的 42.7k 星不是算法赢的，是"打开就能用"赢的：在线版、Chrome 插件、桌面安装包、Docker、Vercel 一键部署，再加截图/GIF 演示。本仓第一屏是命令表，`check` 已是零调用，但仍要求用户先有 Python 环境。
2. **CI 结果的可见性**。promptfoo 把 eval 做成 PR 里的矩阵/注释；本仓此前只有退出码、文本和 JSON。评审在 CI 日志里翻不到重点，门禁就会被人绕过。**本轮已补 SARIF 2.1.0**，这是把"确定性审计"送进 GitHub Code Scanning 的最低成本路径。
3. **资产库/版本叙事**。Opik/Langfuse/Agenta 卖的是"团队共享的提示词资产"；本仓有 dataset version 与 library，但没有"提示词版本"这一等公民，叙事上吃亏。

### 伪差距（不该追）

1. **100+ 厂商适配**。promptfoo 的护城河是 provider 矩阵与红队插件库；本仓只有 OpenAI/Anthropic 兼容端点。追这个等于用 1 个人打一个平台团队。
2. **多租户/团队协作/托管 registry**。这是 Opik/Agenta 的商业模式，不是本仓的差异化。
3. **算法优化器军备竞赛**。DSPy/Opik/DeepEval 已有 GEPA/MIPRO；本仓的评分尺子尚未校准（23 条 owner 锚点 κ 为负），此时上更复杂的优化器只会把"不可信的 Δ"放大。
4. **红队平台化**。promptfoo 有自动化攻击库与漏洞报告；本仓的注入用例是"防回归"不是"卖扫描报告"。

## 四、定位：不做平台，做"提示词 CI 的确定性那一半"

一句话：**promptfoo 管"跑起来表现如何"，prompt-optimizer 管"帮我写一版"，PromptMaster 管"这版会不会把已知事故带回来"。**

在 promptfoo 并入 OpenAI 之后，还多了一条：**不绑定模型厂商、所有判据都在本地可复算**。这不是情怀，是企业采购时能写进合同的性质。

三条产品线按可信度排序，而不是按功能多少排序：

1. **审计（零调用）**：`check` / `diff` / `gate`，规则命中即退出码 1；这是唯一不依赖评委、可进 CI 的硬判据。
2. **证据（低成本）**：SARIF、JSON、增量 diff、用例集体检；让评审在 PR 里看见"新引入了什么"。
3. **实验（计费）**：生成 → 用例 → 评估 → 修订；报告必须继续披露"Δ 是否可采信"，不把跑通当变好。

## 五、路线图（按投入回报排序）

### P0（本轮已做/应做）

- ✅ `check --sarif`：SARIF 2.1.0，零调用，GitHub Code Scanning / PR 注解可直接消费。
- ✅ README / agent-cli-guide 增加 Code Scanning 工作流；说明 `--json` 与 `--sarif` 互斥、`--cases-file` 暂不支持 SARIF。
- ✅ 把"为什么不是 promptfoo / prompt-optimizer"写成明确边界，而不是隐藏。
- ✅ GitHub Action 输出 `$GITHUB_STEP_SUMMARY`（人读摘要 + 计数），不用 Code Scanning 的仓库也能在 PR 首页看到命中。
- ✅ 官方 pre-commit hook：`.pre-commit-hooks.yaml` + `prompt-master-precommit`，默认扫 `prompts/`，多文件返回最严重退出码。

### P1（两周内，低成本高杠杆）

- **一条命令接入**：Action 增加 `sarif: true` 输入，自动生成 `prompt-master.sarif` 并暴露路径；文档给 copy-paste 工作流。
- ✅ **pre-commit hook**：`.pre-commit-hooks.yaml` + `prompt-master-precommit`；默认扫 `prompts/**/*.md|txt`，本地先拦，比 CI 更快。
- ✅ **本地静态 demo**：`docs/demo/index.html`，单文件、无外部依赖，首屏就是 `check` 的真实改前/改后输出；公开托管暂未做（需要发布链接，先把内容定稿）。
- **英文首屏**：README.en 增加 30 秒 quickstart 与 SARIF 示例，当前英文版仍偏"工程状态"。

### P2（有需求再做）

- 提示词版本/registry（先做 `prompt add/show/diff` 的文件级版本，不做多租户）。
- 与 Langfuse/Opik 的 trace 导入（只读，做"生产失败样本 → 数据集"的入口，不做平台）。
- 算法优化器（GEPA/MIPRO）只在评分尺子通过 owner 锚点校准后评估。

## 六、衡量是否真的变好

不要用星数当唯一指标。建议看四个漏斗：

1. **首次审计时间**：从 `git clone` 到第一条 `check` 结果 < 60 秒。
2. **CI 采用**：每周新增仓库里，至少一次 `gate`/`diff` 在 CI 中运行的数量。
3. **结果可见性**：SARIF 上传次数 / PR 注解点击率（若可得）。
4. **可信度**：owner 锚点数、κ 的置信区间、Δ 被标记"不可采信"的比例——这个比例高不是产品失败，是诚实；关键看它是否随锚点增加而下降。

## 七、不要做的事（本轮明确）

- 不把 README 改成"全能平台"；那会把唯一的硬判据淹没在功能清单里。
- 不在评分尺子未校准时宣传"提升 X%"；现有报告已经会打自己的脸。
- 不为对标 prompt-optimizer 去做在线提示词商城/Chrome 插件；分发可以借力，产品入口不能漂移。
