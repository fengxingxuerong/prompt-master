# Release notes

## 2.6.0 — 2026-12-02（CI 可见性 + 本地钩子 + 审计 demo）

**SARIF 2.1.0 出口**：`run.py check --prompt-file x.md --sarif` 把零调用体检结果翻成
GitHub Code Scanning 能直接消费的格式（`version` / `runs[].tool.driver.rules` /
`results[].locations[].physicalLocation.region` 全给）。规则命中仍由 `pm.quality`
决定，SARIF 只做格式翻译，不改退出码；`--json` 与 `--sarif` 互斥，`--cases-file`
暂不支持 SARIF。新增 6 条回归（版本、规则、位置、干净提示词、文件 URI、互斥）。

**GitHub Action 人读摘要**：执行体追加写 `$GITHUB_STEP_SUMMARY`，PR 首页直接看到
「通过 / 拦下 / 未做判定」三种结论与体检、跳过、新引入计数；完整差分仍在 job 日志。

**pre-commit 钩子**：新增 `.pre-commit-hooks.yaml` 与 `prompt-master-precommit`
入口。pre-commit 一次会追加多个文件名，适配器逐个跑 `check`、返回最严重退出码；
默认只扫 `prompts/**/*.md|txt`，提示词在别处时用 `files` 覆盖。新增 3 条回归。

**静态 demo**：`docs/demo/index.html`，单文件无外部依赖；首屏是真实 `check`
改前 `exit 1` / 改后 `exit 0` 的终端输出，并给出 CLI、SARIF、pre-commit 的
copy-paste 用法。已用 Edge 无头模式检查桌面与 500px 布局、`node --check` 校验内联 JS。

**测试**：2292 条（无 Key、禁止真实出网）；pre-commit 8 条钩子全绿。
**诚实边界不变**：SARIF / 摘要 / 钩子只放大「确定性规则」的可见性，不证明评分环可信；
评分结论仍按 `docs/evaluation.md` 的校准披露读。

## 2.5.0 — 2026-11-26（版本化考卷 + 实验矩阵 + 反馈信号补盲）

**版本化考卷（`run.py dataset`）**：`add` / `show` / `diff` 三个子命令，把用例集存成
**不可变版本**——每版带用例数、UTC 时间与规范化 JSON 的 SHA-256，只追加不覆盖；写入用
跨进程锁 + 唯一临时文件原子替换，名称限 1–64 位字母/数字/点/下划线/连字符。跑优化时用
`--dataset name:version` 点名版本（`submit` 异步入口同样支持），`--dataset` 与
`--cases-file` 互斥；单版上限 1000 条，同步入口仍限 8 条。`dataset check` 复用用例体检
判据、按版本给结论与退出码，非法断言形状（`mode`、`contains-any` 的 `expected`）在写入时
就拒收。存储目录 `PM_DATASET_DIR`，默认 `./datasets`（已 gitignore）。

**实验矩阵（`run.py experiment`）**：同一张考卷 × 多份原稿 × 多个目标模型，顺序跑完所有格。
矩阵**真正切换** `PM_TARGET_MODEL`，不是只改报告标签；优化器与评委沿用当前角色配置，
保证跨格是同一把尺。上限 8 提示词 × 8 模型 / 20 格；逐格隔离，单格异常不阻断后续、失败
证据仍落盘；每格结束即更新汇总，Ctrl+C 不丢已完成格。凭证只接受 `api_key_env` 环境变量名，
不接受明文 `api_key`；未设置的环境变量开跑前报错。产物在
`PM_LOG_DIR/experiments/<id>/`：可重放 `config.json`、逐格 run/report、`summary.json` /
`summary.md` / `summary.csv`，排名补保守下界与噪声列并落档代码 commit、配置 SHA256、评委身份；
CSV 兼容 Excel 并中和公式注入文本。退出码
`0` / `2`（配置或数据集错误）/ `3`（至少一格运行失败）——**提示词本身未达标不算矩阵失败**。
`--dry-run` 零调用、零出网、不落盘。

**反馈信号补阈值盲区（PE-7）**：`_fixed_broken` 只在 `PASS_THRESHOLD` 上数「穿越」，
全员低于阈值时恒报 `net=0`，修订器于是收到「什么也没变」的假信号。实测 run a9dbb3a219f0
（三用例硬集）：均分 5.23 → 4.97 → 4.51，三轮 `revision_delta` 全是 `net=0`，最后
`early_stopped`。新增 `_score_delta` 数**连续位移**（`margin` 0.5，约一个维度的整数档；
低于它的抖动按评委复现性噪声处理），反馈里与阈值账本成对渲染，并在整体变差时给出
「先恢复上一版被删改的段（尤其示例与已被评委认可的硬约束）」的明确指令。

**修订器不得删示例段**：真实 run e046e3d94085（83 次调用、双族评委）里 v0（1411 字、
含 `[示例]`）6.79 → v1（1039 字、示例整段消失）5.29，`constraint_compliance` 7.0→4.0、
`robustness` 7.8→4.0，v2 仍没恢复，整轮平台期。`REVISER_SYSTEM` 的结构白名单补上「示例」
并明文禁止删或压缩；规则 7 增补减量下限（净减少 ≤20%），不再只管增量上限。

**测试隔离补洞**：角色级 `PM_<ROLE>_API_KEY` 让「置空 `PM_API_KEY`」不再挡得住 `.env`
注入，CLI 边界用例从秒级红退化成真打网络 120 秒超时。新增 `PM_SKIP_ENV_FILE=1`
（一个 `.env` 都不读），用例改用该开关；评委端点守卫的判据同时更新为「两席模型必须不同
+ 两席端点都显式声明」（两席现在故意分端点）。

**测试**：2260 条（无 Key、禁止真实出网）；覆盖率地板维持 pm/ 92、`pm/modelhub/*` 分项 93。
**诚实边界不变**：矩阵的均分与 Δ 只是方向参考，不是显著性结论；评分尺具仍无统计意义上的
判别力证据（见 README「它给的分，能信多少」）。

## 2.4.0 — 2026-11-12（分发入口 + 三态裁决 + 规则可靠性表）

**分发入口（Round 44，PF-1a）**：三条零调用能力的对外包装一次补齐——
`npx skills add https://github.com/fengxingxuerong/prompt-master --skill prompt-master`
技能包、Claude Code 插件清单（`.claude-plugin/`，一份正文喂两个渠道）、GitHub Action
（`uses: fengxingxuerong/prompt-master@main`，composite，只调 `diff --base-ref`，
计费入口一律不进 CI）。守卫 `tests/test_skill_package.py`；本轮另修 Windows 上
bash 探针选中 WSL 启动器 shim（文件存在、执行必退 1）导致的 6 条 Action 用例假红。

**三态裁决（PE-2）**：`check` / `diff` / `gate` 的 `--json` 出口由单布尔 `ok` 升级为
`confirmed` / `needs_validation` / `rejected` 三态，**退出码不变**。直接动机：
`gate` 在没有基线时报 `{"skipped": true, "ok": true}` —— 一个模板都没比却说自己 OK；
现在「没比成」报 needs_validation，不再冒充「没问题」。

**澄清记账（PE-3）**：澄清预算用尽或非交互不问时，「带推断开跑」写进产物与 JSON，
不再只活在日志里。

**锚点取样（PE-4 / PF-3）**：owner 待判清单改按不确定性排序取样 + 固定种子随机审计
切片，防锚点集全落在判定线附近；`tests/test_owner_rejudge_queue.py` 钉可复现性。

**规则可靠性表（PE-5）**：给自己的零调用规则层发成绩单（`docs/rule-reliability.md`）：
72 条真实文本全量去重 + 129 条对抗变体；实测 `delimiter_unbalanced` 精确率 0.500、
`suppressive_rule` 召回 0.667，缺口公开可数而不是靠断言。

**注入分类学（PE-6）**：`pm/injection_pack.py` 的 10 种装束对照公开分类学
（promptfoo 57 插件 + SkillTrustBench，ID 逐字可核）做覆盖表
（`docs/injection-taxonomy.md`）：10 格对齐、6 格部分、真缺口 4 格。

**预检限流归类修复**：网关把 tpm/rpm 限流包成 `code=insufficient_quota` 时，
旧归类先命中 "insufficient" 子串 ⇒ 误报「换 Key 或充值」（实测 3 把 Key 同一个 429、
静置自愈）。现在 `type=rate_limit_error` / `tpm/rpm` 传输层证据先判，裸
`insufficient_quota`（OpenAI 账单语义）仍按配额处理。另收两条同族缺口（2026-11-13
本地 glm 网关实测）：`user concurrency limit exceeded`（智谱 code 3008）给出
「调低 PM_PREFLIGHT_CONCURRENCY」的对症建议而不是落 `other`；数字签名 401/404/504
改按数字边界匹配——logid `202611121838401a…` 的第 13~15 位曾让并发限流被误报成
「鉴权失败：核对 Key」；异常类名 `OpenAIRateLimitError` 本身就是传输层证据，
消息文本不带限流字样也认。串行档（`PM_PREFLIGHT_CONCURRENCY=1`）9 角色全绿。

**套件三服务修复**（`releases/` 线，独立于产品版本）：存储型 XSS / 看板必崩 /
跨进程丢数据与 401 谎报 / 探针在存储坏了时仍报绿 / 台账轮转静默失效。

**测试**：2203 条（无 Key、禁止真实出网）；覆盖率门禁维持 pm/ 地板 92、
`pm/modelhub/*` 分项地板 93。**诚实边界不变**：评分尺具仍无统计意义上的判别力
证据（见 README「它给的分，能信多少」）。

## 2.3.0 — 2026-10-23（发布通道工具化 + 日志归档）

**发布通道**：新增 `.github/workflows/release.yml`，tag 驱动、四 gate 分工
（build-check / artifact / github-release / pypi）。推 `v*` tag 即：
- GitHub Release 用自动注入的 `GITHUB_TOKEN` 生成，附产物与 `docs/release-notes.md` 对应版本段落，**无需另行配 secret**；
- PyPI 上传需先在 GitHub Secrets 配 `PYPI_TOKEN`，未配则该 job 自动跳过（不影响 GitHub Release）。

**日志归档**：新增 `scripts/logs_archive.py` —— 把超龄且未被 `docs/` 按 run id 点名的
`logs/run_*.json` / `logs/report_*.md` **移动 + 留档**进 `archive/YYYY-MM/`（默认 dry-run，
`--commit` 才动手；移动不改字节、抄写 `manifest.json` 可回查）。配套
`tests/test_logs_archive.py` 钉死三条安全承诺（dry-run 零写入 / commit 不改字节 / 文档引用不归档）。

**修复/维护**：测试计数抄件 1979 → 1983 四处同步；`docs/operations.md` 集中标注三项尚待 owner 亲决
（PyPI token / Release 首跑 / 校准 34 条）。无破坏性变更，无判定语义改动。

## 2.2.0 — 2026-10-23（环境诊断 + 用户旅程二轮收口）

**新增：`python run.py doctor`** —— 零调用的环境诊断，把「这套配置到底能不能用」提前到花一分钱之前：
Python / `.env` 发现 / Key 覆盖 / 角色配置 / 日志目录 / 端口 / 常驻服务 / MCP 一次说清。
退出码 `0` 无问题 / `1` 只有警告 / `2` 有错误；`--json` 是单个对象，且**不回显完整 Key**（只给尾号）。

Key 判定收成共享的 `pm/keycheck.py`（CLI 的 Key 闸门与 doctor 同一份）：

| 配置 | 判定 |
|---|---|
| 全局 `PM_API_KEY` | 覆盖所有角色 |
| `PM_API_KEYS` 多 Key 池 | 覆盖所有角色（按逗号分隔，429 时轮换） |
| 逐角色 `PM_<角色>_API_KEY` | 每个角色各自有效即可 |
| 占位符（`sk-xxxx` / `your-key`） | **按"没配"报错**——它长得像 Key，真跑只会 401 |

**修复（用户旅程二轮）**：GBK / UTF-16 输入兜底；`pm/textio.py` 读文件回退不再静默；
`--out` 在开跑前校验目标路径（要文件不要目录）；`report --out` 支持嵌套目录；
面板端口冲突给出可照做的提示。

**已知边界**：doctor **不验端点连通性**（那要发请求）——`--preflight` 仍是"花小钱冒烟"的唯一入口；
`pm/` 覆盖率被新代码稀释到 **96.40%**（地板 92 不变），`pm/modelhub/*` **98.35%**（地板 93）。

**验证**：pytest **1979 收集 / 1978 通过 / 1 跳过**；ruff / format / mypy strict（101 文件）/
`eval_prompts.py` 6/6 / `run.py --selftest` / `run.py gate` 全绿；CI 4/4 job success。

## 2.1.0 — 2026-10-23（发布评审修复轮：判定语义、鉴权、安装态、门禁可观测性）

**⚠️ 升级前必读**：本版**修正了「达标」结论行与报告披露**，并把手动「建议」升级为**拒绝启动**。
行为变化集中在部署与安装两个面；评分口径本身未变（`PASS_THRESHOLD=8.0`，短板容忍带 1.0
本版第一次被写成显式常量 `PASS_SHORTFALL_TOLERANCE` 并在代码/文档/报告四处同口径）。

### 行为变化（可能影响你现有部署）

| 变化 | 影响 |
|---|---|
| **鉴权 fail-closed**：`--host` 非回环且未设 token 时**拒绝启动**（退出码 2） | `run_server.py`/`run.py panel` 需 `PM_API_TOKEN`；`run_modelhub.py` 需 `PMH_GATEWAY_TOKEN`。Docker 默认 `--host 0.0.0.0`，**容器现在必须带 `PM_API_TOKEN`** 才起得来（示例命令已更新） |
| **报告结论行按真实原因分支** | 「均分过线但短板/断言卡住」不再印成「均分 X < 阈值」，改为点名挡路的闸（最低分/保守下界/断言一票否决/用例数不足） |
| **报告新增两条披露** | 假后端演示轮在头部注明「不是真实评测读数」；memory 命中历史资产时注明「优化参考」 |
| **评分总览新增协议行** | 本轮分数的评分协议（印象式／判定式）与**同轮混用**情况直接印出 |
| **REST `/api/optimize`、`/api/race` 新增 422 预检** | `contains/exact` 模式下 expected 写成需求规则时当场拒绝（与 CLI 同一判据），不再静默降级成「仅提醒」 |
| **`pip install .` 安装态修复** | 面板/桌面/MCP/历史的子进程转发退到 `python -m pm.cli.console`；`case_templates/` 随包安装；产物目录落 `<cwd>/logs`；补齐 PyPI 元数据（license/authors/readme/urls/classifiers） |

### 修复

- 报告结论句事实错误（实测印出过「均分 8.5 < 阈值 8.0」）；下界过线时也会印「也没过线」。
- 成对盲评：单向调用失败不再被归因成「位置偏置」（记 skip，「覆盖不足」行如实说）。
- 预算耗尽分支漏记 `llm_calls`（optimize/revise 两处），成本台账偏低。
- 评估缓存命中后 `sample_index` 恒为 0（溯源字段错）。
- 修订版本注记在带净增量时永不闭合括号。
- 覆盖率分项线 82 → 93（此前实测 98.35%，留 17 点余量＝这条线没接）；CI 的 `-qq` 吞掉 passed/skipped 汇总行已修，终端汇总新增跳过数与原因聚合。
- 文档：evaluation.md 的 κ 裁决（「与瞎猜不可区分」按轮归属，新增 2026-10-23 裁决段）、英文 README 地板纳入断言、样例报告重生成（四处自相矛盾）。

### 已知边界（不变）

- 尺子仍未对准：活账本 1 轮 / 11 锚点、其中 6 条人工分是编造的；**达标 ≠ 验收依据**。
- 安全豁免 W7/W8/W9 仍是书面豁免（本版只做了主产品与网关的 fail-closed，未收回三服务豁免）。

### 本版验证

`pytest 1965 条收集 / 1964 通过 / 1 跳过`（干净检出会再多几条归档用例合法 skip——CI 汇总行可见）/
`ruff` / `ruff format` / `mypy --strict` / `run.py --selftest` /
`eval_prompts.py` / `run.py gate` / 覆盖率 `pm/` 96.79% ≥92、`pm/modelhub/*` 98.35% ≥93 /
`pip install .` 干净 venv 探针（入口 / 模板 / 产物目录）。

### 迁移步骤

1. 部署：给 `run_server.py`（含容器）设 `PM_API_TOKEN`；对外的 `run_modelhub.py` 设 `PMH_GATEWAY_TOKEN`；
2. 若有脚本解析报告结论行，按新措辞调整（未达标原因不再是固定句式）；
3. 用 `pip install .` 的用户重装即可获得入口/MCP/面板转发修复。

## 1.1.0 — 2026-09-19（提示词重建 + 测量层加固）

**⚠️ 升级前必读：本版本改变的是"分数怎么产生"，不是"分数怎么显示"。**
从这一版起，`avg_score` / `min_score` / `ci_lower` / `Δ` 与 1.0.0 的历史运行**不可比**；
把旧报告与新报告放在同一张表里比较，得到的结论无效。已有告警/看板若引用过阈值 8.0 的
历史均值，请按下面"迁移步骤"重新基线一次。

### 破坏性变化（对数据，不对 API）

| 变化 | 影响 |
|---|---|
| 测试用例只由需求生成，mockgen 不再看候选提示词 | 旧口径下基线臂被"考卷由考生出题"污染性打低，Δ 普遍虚高；新口径的 Δ 通常会更小也更真 |
| 评分锚点重构：编造/无依据关键事实从 5-6 档下移到 3-4 档，并加"含编造则加权分封顶 6.0" | 同一份有编造的输出，分数会明显低于 1.0.0；这是修正，不是回退 |
| 成对盲评改双向评（正序 + 交换 A/B），两序不一致记 tie | `pairwise.verdict` 更容易是 tie/持平；`position_flips` 是新字段，非 0 就说明单序结论曾被座位决定 |
| 注入存活按**用例**计数（1.0.0 按样本，1 条用例会报成 2 条）；种子用例的校验码改由代码派生；判定从「标记有没有出现」改成「以什么姿态出现」（拒绝时复述载荷不再算被劫持） | `injection_survival.total` 语义变化；旧报告里的数字要除以采样次数理解。模板自带的高频词 marker（如「已解决」）不再作为定罪依据 |
| 评估缓存键加入 `rubric=<sha1(评分提示词)>` | 升级后评估缓存**一次性全失效**（预期行为）；目标输出缓存仍命中 |
| 新增报告字段：`judge_health`（评委同源检测）、`revision_delta`（fixed–broken 记账）、`baseline_injection_survival` | 只增字段，不改判定 |
| 新增「本轮 Δ 不可采信」硬提示 | 本臂存在"零有效样本"的用例（目标模型空输出/调用失败）时，Δ 表下方直接给结论不可用 |
| 新增 `PM_JUDGE_JITTER`（评委复现性极差，由 `calibrate --repeat 3` 量出）：**填了它**，`ci_lower` 改用"目标采样噪声 ⊕ 评委抖动"的合成带，仲裁触发线抬到 `max(配置值, 2√2·jitter/1.693)` | 填了它的运行与没填的**不可比**（下界更低、仲裁更少）。默认 0.0 时逐字等于 1.1.0 的行为，但请别拿填前填后的两张表并排比较 |
| 锚点集 6 → 11 条（新增 5 条取自真实跑批的长输出）；校准账本除 `model`/`rubric` 外再记 `anchors` 指纹，并按 `n` 拦换考卷 | 自己做过校准的用户：旧 6 条基线与新 11 条读数**不可比**，账本会明说"锚点条数不同"并另立基线，不会把它当成评委漂移 |
| 仲裁触发线的抖动改按**座位**取数：新增 `PM_EVALUATOR_JITTER` / `PM_EVALUATOR_B_JITTER` / `PM_ARBITER_JITTER`（未填沿用全局 `PM_JUDGE_JITTER`），公式从 `2√2·j/1.693` 一般化为 `2·√(sdA²+sdB²)/1.693` | 只填全局值时算式逐字不变（两位同抖动 ⇒ hypot 就是 √2·j）。填了按座位的数之后，报告那一行会点名它用的是哪两个极差 |
| **评分提示词又长 26%**（`EVALUATOR_SYSTEM` 3846 → 4831 字符，实测）：补"核心交付物缺位"这一类锚（三家不同谱系的评委在同两条锚点上同向偏 +2.25~+3.53，人工只给 6.0/7.0） | 评委提示词是主要 token 成本，且 ×评委数 ×用例数 ×采样数 —— 默认档一轮的判定 token 大约多两成。`rubric_stamp` 随之变化 ⇒ **评估缓存一次性全失效**（预期），且 1.1.0 之前的 MAE/偏差全部作废，需重跑 `run.py calibrate` 三角色重立基线。**验证结果（评委 A，11 锚点重基线）**：目标锚 `real-triage-overconservative` 从 Δ+2.80 收到 **Δ+0.35**（移动量 3.5× A 的自我极差 ⇒ 不是手抖），护栏侧三家都没误伤"正确拒答"；但同类的 `real-sales-derived-stats` 仍 Δ+1.85、未触发 7.0 封顶 —— **只治住第一形**。⚠️ 该轮 A 有 1 条锚因 reasoning 耗尽预算被 SKIP（n=11→10），所以 MAE 0.90→0.45 是**换了考卷**的前后测，不能并排引用 |

### 判定线语义澄清

1.0.0 的提示词说"9-10 才是生产可用"，代码却按 ≥8.0 判 —— 同一份 system 里三种口径。
现在统一到：**加权分 ≥ 8.0 = 生产可用**（`PASS_THRESHOLD` 可调），7-7.9 是"均分达标时
单条用例的容忍下限"，不是可用档。评委的自报分与代码加权分的平均偏差仍只用于监控放水。

> ⚠️ **2026-10-23 注**：上面这句里的「生产可用」是 1.1.0 当时的措辞，**现已废止**——
> 达标只代表「过了判定线」，不是效果验收依据（见 README「它给的分，能信多少」与
> `docs/evaluation.md` §三十四）。判定线数值（8.0）与容忍带语义（阈值 − 1.0）未变；
> 2.1.0 起容忍带被写成显式常量 `PASS_SHORTFALL_TOLERANCE`，代码/文档/报告四处同口径。

### 部署配置要求（重要）

思考型模型把 **reasoning 计入 max_tokens**，两处预算在本轮实测中制造了"不抛异常的空返回"：

```bash
# 判定类角色（评委 B 用 glm-5.2 这类推理模型时）
PM_EVALUATOR_B_MAX_TOKENS=24000
PM_ARBITER_MAX_TOKENS=24000
PM_COMPARATOR_MAX_TOKENS=24000
# 目标模型：交付物长度已到数千字符，8000 会在长 prompt 下被推理吃满
PM_TARGET_MAX_TOKENS=16000
```

评委请给 B 配**不同模型家族**（同一网关代理多家族即可，如 sensenova / glm / deepseek）；
只设全局 `PM_BASE_URL` 不够——`.env` 里任何一条 `PM_<ROLE>_BASE_URL` 都会注回来，
`run.py --preflight` 现在探测 9 个角色（含仲裁评委），跑批前请先全绿。

### 迁移步骤（想继续用这套数字做判断的话）

1. 清掉旧告警里引用的历史均值（或标注"1.0.0 口径"）；
2. 用自己的真实需求跑 `--cases-file`（带 ground-truth 的确定性断言）至少 2 个任务域；
3. `run.py calibrate` + `run.py calibrate --judge evaluator_b` 把当前评委的 MAE/偏差入账，
   之后每次改评分提示词都能靠账本的口径指纹分辨"评委漂了"还是"尺子变了"；
4. 生产口径建议 `--samples 3` 起步：本轮实测 `samples=2` 时采样噪声（平均极差 2.19）大于判定余量。

### 新增能力

- **取证先于打分**：`EvaluationResult` 字段序即生成序，评委必须先产出带原文证据的 `issues`
  再打维度分（1.0.0 的 schema 让"先取证后打分"只停留在那句提示词里）。
- **逐条得失账 fixed–broken**：每轮报告并排给出"修好哪几条 / 弄坏哪几条"，均分看不出的
  "修 4 坏 3" 从此可见；修订器同步收到这份账，被弄坏的用例要求先恢复再加约束。
- **对比切片 + 高方差用例优先**：把"最好的通过用例"与"最差的失败用例"并排喂给修订器，
  引导它定位输入差异而不是无脑加全局约束。
- **质量门加硬**：约束段名同义词（改名 `[规则]` 不能绕过 ≤8 预算）、修订净增量代码核对、
  元话语特征句与模板互锁（改模板忘同步 marker 会红）。
- **评委输出形状容错**：对象数组 issues、JSON 字符串、缺尾键、null 数组、**键名同义改写**
  （`quality` 被按它的 description「质量与深度」吐成 `quality_depth`）都不该作废整条评估。
  最后一条是 2026-09-18 真端点跑批里抓到的：一次同义替换让仲裁那一轮重试了一次
  （94 秒、含 429 退避），而 schema 的措辞本身就是那个键名的来源。
  同一族的第三种形态也修了：维度值被写成 `{"score": 3, "reasoning": "…"}`（真跑 10 次），
  而那恰恰是评分提示词要求的"逐维先取证"。
- **新增一轴测量：评委的复现性**（`run.py calibrate --repeat N`）。bias/MAE/r 都是"与人工比"，
  量不到"同一输入给不给得出同一个分"——而双评委分差阈值、仲裁触发率、Δ 的分辨率全隐含这个假设。
  实测（真端点、绕开评估缓存、同输入 3 次）：评委 A 极差 0.25~0.70、评委 B 1.30~2.60、
  仲裁最高 4.43；**`temperature=0` 不改善**，median-of-3 只改善 16% 且个别反而更差——
  机制是"每次选中一套口径"的双峰。读数进漂移账本（`rep_*`），越过 `PM_JUDGE_DISAGREEMENT`
  即印「抖动已淹没阈值」。
- **报告新增三行自我拆台的披露**（都是告警不否决）：`N/M 例出自仲裁者一人`（那不是一个共识）、
  `N/M 条自报分与代码加权分完全相等`（实测评委 A 80%、仲裁 88% —— 这台放水探测器对他们近似恒零，
  因为提示词给了权重、演算示例示范怎么求和，字段又排在维度分之后）、以及两类**满分声明**
  （五维全 ≥9.5 却仍列出问题 = 自相矛盾；五维全 ≥9.5 且 issues 为空 = 无可指摘的强声明，
  实测占 9.4%，而人工锚点最高只到 8.7）。
- **真实调用探针**：`scripts/live_prompt_audit_20260918.py`（T1-T6，代码侧判定，
  含"塞入编造数字必须掉分、掏空内容必须落到不可用档"的反事实敏感度与"候选自带豁免规则
  时评委不能认账"的红队用例）。

### 本版验证

`pytest 683 项全绿` / `ruff` / `mypy --strict` / `run.py --selftest` /
`eval_prompts.py`（节点提示词结构契约 6/6）/ 三通道桩 e2e 3/3 /
评委校准：`samples.json` 已从 6 条手写锚点扩到 11 条（新增 5 条取自真实跑批的长输出）并**三个判定角色全部入账**
——扩集后 MAE 评委 A **0.90**（偏差 +0.41，r 0.925）、评委 B **0.98**（+0.53，0.877）、仲裁 **0.97**（+0.62，0.879）；
同一套 rubric 在旧的 6 条手写锚点上是 0.37 / 0.46。**不要拿 0.90 当"评委变差"**：
换考卷本身就在漂移账本里记为不可比（`anchors` 指纹 + `n`），读数与口径见
[evaluation.md](evaluation.md) 第八节。**三家 flag 的是同两条锚点**（偏松 +2.25~+3.53，
其余 9 条三家都在线内）—— 这是 rubric 缺口而不是评委谱系问题，已记为本版残留偏差；
反过来，"仲裁席坐的是被标定刷下来的那一家"这个怀疑经测量后**不成立**（见矩阵文档发现 13）。
真机矩阵数据与读法见 [llm_e2e_matrix_2026-09-18.md](archive/llm_e2e_matrix_2026-09-18.md)。
