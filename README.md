# Agent Monitor

运行在 Mac 上的个人 Agent Workbench 与 Telegram 命令控制器：用浏览器管理 AI 开发任务，用 Telegram 在不打开电脑时查看任务、处理复核和解除阻塞。

> 定位：轻量级本机 Agent 运维助手，不是 AI 聊天机器人、OpenClaw 或 Agent 编排平台。Telegram 是推荐的远程控制入口；Wechaty 仅作为兼容桥接。

## Workbench：任务派发与人工复核

浏览器打开 `http://127.0.0.1:18081/workbench`，可以按项目管理 Pi 开发任务：

- 添加本地任务或 Redmine 工单编号
- 新增任务时可独立选择是否启用 Reviewer（默认启用，历史任务保持启用）；关闭后由主 Agent 做 Standards/Spec 自检与验证，变更任务仍进入人工复核，探索任务按原流程归档。该选择在续跑和重启后保留。
- 本地任务可选三种执行方式：探索排查（只读、直接归档）、普通变更（Git 基线+人工复核）、正式交付（完整工作包）；Redmine 默认正式交付
- Pi 自动领取队列，同一项目串行执行
- 同一任务首次人工复核驳回后，Pi 立即继续修复，并行启动一次只读诊断；诊断以 `steer` 补发给运行中的 Pi，或在后续执行时交给 Pi。成功 RPC 回执只记录已接收/入队，匹配的用户消息进入会话后才记录送达；拒绝、回执超时及入队后未消费均保留待投递，启动/重启也遵守同一确认规则。Pi 原有 reviewer 流程不变。
- 实时查看任务状态和工具活动
- 权限或信息不足时暂停并等待处理
- 查看完成摘要、嵌套源码仓库的 Git 基线/Diff、当前工作包的改动文件名和执行记录
- 在任务记录中维护验收矩阵作为已有结论的索引，不要求六层逐一填写或扩测
- 知识库不做任务启动前的静态召回。默认由主 Agent 围绕具体对象/行为直接 `knowledge_search` 一次，回读最相关的 1–2 篇实体页；没有具体入口、字段或业务约束增量就停止，转当前代码/配置调查。仅项目名匹配不返回候选，项目名/域名只限定范围。只有直接查询后仍需跨页归纳既有设计时才使用 `knowledge_scout`（独立 pi 进程，仅持 `knowledge_search`/`knowledge_read` 两工具，60 秒预算、最多 4 次搜索、连续 2 次无新页面即硬熔断）；未命中不自动升级探查，超时或失败不重试同一问题。探查证据必须是本人读过的页，负结论须列查证范围；主 Agent 采用前仍须本人 `knowledge_read` 回读，再调用 `knowledge_adopt` 记录具体入口/字段/旧规则及当前核对证据，不能为凑记录采用无关类比。工作台在任务详情展示探查、查询、已读和已采用轨迹。项目目录名与 vault 域名不同名时仍读取知识库 `scripts/domain-overrides.json` 做默认域映射。
- 知识不是越多越好。只有经过任务验证、能持续改善执行结果的知识，才值得成为系统资产。只有命中页面但没有改变实现、验证路径或排障结果的内容，不记录为采用结论；未验证的现象或假设保留为带边界的 `review` 候选。
- 知识有效性协议在 vault `_design/knowledge-lifecycle.md`：查询默认排除 retired，review 进入独立 `review_sources`，无元数据保持 legacy；章节回读也返回状态、历史验证日期、适用范围和替代入口。`knowledge_adopt` 拒绝 retired，review 仅允许 `usage=clue`；active/legacy 的实例、版本与环境是否适用仍由当前证据核对。
- 知识读取返回整页字节的 SHA-256 `read_hash`，并在事件中记录章节和截断情况。`knowledge_adopt` 可传 `section`、`read_hash`；服务端关联本人实际读过的章节/版本，页面变化后要求重读。原 `path + reason` 调用继续可用，自动关联匹配读取记录；无哈希的历史读取需重读，历史事件保持原样。采用理由应说明具体结论、用途和实例边界。任务轨迹展示采用章节，事件保留版本与读取记录 ID。
- 人工复核后的沉淀要求素材保留结论、适用范围、证据摘录和未验证边界。Agent 输出 `KNOWLEDGE_CAPTURE_RESULT=` 单行 JSON：`written` 附新增 raw 路径，`skipped` 附原因。工作台核对文件存在、属于 raw、新增而非既有素材、带当前任务来源，并记录内容哈希；写入实证完整时允许非零退出，纯文字输出或缺失文件不计成功。事件分为 `knowledge_capture_done` / `knowledge_capture_skipped` / `knowledge_capture_failed`。此校验确认产物身份，不替代事实复核。
- 人工复核驳回后携带反馈在原会话继续，不自动换会话。需要清理上下文时，手动点击「继承经验，开启新会话」；保留工作区、工作包、原需求、累计反馈和待处理反馈，从既有结果和失败证据生成最多 4800 字符的交接，继承改动结论、失败经验和证据入口，不复制旧对话、不新增总结调用或必填报告。
- 功能驳回首次将主执行思考等级提高到 `xhigh`，同一问题第二次改由 `gpt-6-astra / xhigh` 主执行（仍由 Pi 承载，沿用原会话；手动新会话继承升级后的配置）；模型不变且已使用更高思考等级时保留。复核时可选择「另一个新问题」重新计次，需求/文案调整和仅回退不计失败，已升级任务不降级。旧 API 未指定原因时按同一问题的功能驳回处理，旧历史不追溯计次。
- 升级目标保存在任务事件中；每轮启动先通过 Pi RPC 设置并回读实际模型、provider 和思考等级，确认后才发送任务，结果显示在执行记录。模型不可用、等级被降档或回读超时会停止该轮，可修复配置后重试。配置只影响本任务会话，不修改 Pi 全局默认值。功能返工要求先复现本轮失败，再以同一复现验证修复；无法复现先取证，不继续猜测修改。
- 提示词分工（v3）：首轮用户消息仅提供任务事实、原始需求、用户补充及反馈，正式交付先初始化工作包；续跑只补反馈和历史假设冲突处理，新会话保留原始需求与有来源的交接。`extensions/workbench-guidance.md` 维护通用动作，`workbench-guidance.mjs` 仅拼装当前模式及 Reviewer 策略；交付收尾在 `workbench-delivery.md`，字段类型、枚举与合并协议留在工具定义。旧会话首次续跑仅补一次规则迁移说明，并用 `prompt_policy` 事件记录版本及会话，保留原始需求、授权和证据。
- 验证与复核分工：主 Agent 加载 `extensions/workbench-verification.md`，独立 Reviewer 与关闭 Reviewer 时的自检共用 `workbench-review-method.md`。Reviewer 启动前，工作台按字段白名单提供原始需求、补充/驳回、行为版本和失败证据；改动摘要与验证记录后置，完整对象、代码片段及长响应改用证据索引，当前结果文件不可读时明确标注历史来源。专项动作在 `workbench-conditional.md`，按任务线索加载；固定规则始终提供实际文件路径和触发条件，供新对象或漏识别时补读。Fuyun 细则引用既有参考文件及门禁，不复制工具协议。业务 pending 仍可交人工复核。
- 复核通过后可选择提交并推送代码、将 Redmine 工单更新为已解决并登记工时，或仅完成工作台任务
- 任务完成事件会保存一次结构化闭环快照：`completion_status`、`reviewer`、`business_verification_detail`、`task_result_issues` 和 `soft_warnings`；历史任务没有 Reviewer 结构化事件时显示 `unknown`，不回写 `任务结果.json`
- Fuyun 工具出现白名单缺失、回读接口缺失或工具契约不匹配时，原任务自动进入工具阻塞，并在 `Fuyun Tooling` 项目创建独立修复任务。修复任务使用普通变更流程和 Reviewer，完成后从原任务详情执行安全恢复，恢复轮只允许 `recover` 或只读回读，禁止重复 `apply`

Git 提交默认关闭；勾选后由原任务 Agent 继续执行提交并推送，结合任务上下文区分既有暂存及未提交文件，只提交本任务改动。工作台核验远端提交成功后才完成任务及所选 Redmine 收尾；失败可重试。工作台不会自动合并或部署代码。

执行收尾只读收集 Git 状态和差异，保留原暂存区，不自动暂存新增文件，避免同仓并行任务互相收走改动。新增文件按实际路径读取复核。浮云平台配置和离线验证材料统一放当前工作包 `evidence/`；门禁拦截 `write/edit` 和显式指向 `db/fuyun/` 的常见 shell/Python 落盘，读取、删除及迁出允许。该路径检查不是完整脚本解释器，动态拼接路径仍须按浮云规则复核。

工作台页面和 API 首版仅允许本机访问；跨设备访问需要后续增加令牌认证。

### 从 Codex 导入任务

拆好需求后，在 Codex 中说「把这几条建到工作台的『项目名』项目」即可调用 `$workbench-import`。确认后的任务整批入 Pi 队列，工作台回传各条任务编号。批量入口 `POST /api/workbench/items/import` 接收 `project_id`、`batch_key` 和 `items`，同一批重试会返回原回执。

### Codex 对话

添加待办任务时选择 Codex，填写所属项目、会话标题和首条消息。每个任务绑定一个本机原生 Codex 会话，也可在 Codex 桌面历史中按标题找到。工作台发起的每轮执行成功后进入「待复核」，点击「确认完成」后进入「已完成」。这两种状态下都可在原会话发送消息，新一轮成功后再次进入「待复核」。工作台定时读取 Codex 历史，显示两端已写入的消息。

工作台通过同一系统用户的 Codex App Server 启动轮次，工作目录使用所选项目，采用 Codex 的 `workspace-write` 权限。待执行和运行中的对话沿用项目队列，工作台每个任务同时只接收一轮。请在上一轮结束后切换客户端继续。Codex 可执行文件沿用 `workbench.codex_bin`，每轮超时可通过 `workbench.codex_turn_timeout_seconds` 设置，默认 900 秒。

### 执行耗时与统一交付入口

任务详情分别显示 Agent 执行、人工等待、模型响应、代码探查、Reviewer 和自动沉淀时间。执行时间按运行区间累计并扣除人工阻塞，人工复核等待单列；并行工具按区间合并。旧任务仅读对应 Pi 会话日志补充细分计时，不回写历史任务；缺日志时标记不完整。模型响应包含生成和网络等待，不能进一步当作纯思考耗时。
交付文件生成统计写入报告、结果 JSON 和结果整理脚本的模型响应及工具区间，包含 Bash/Python 写入及通过文件变化识别的间接脚本写入；混合调用按整轮计，它不等于整个交付整理阶段。历史任务即使已有计时事件，也会只读补算会话中的漏记区间，不重复累计模型轮次或工具次数；日志缺失时提示可能偏低。

只读统计及同项目、同模式前后对比：

```bash
.venv/bin/python scripts/workbench_timing.py --last 5
.venv/bin/python scripts/workbench_timing.py --compare 10 --project-id 2 --mode delivery
```

`code-scout` 预算为 3 分钟，Reviewer 保留 6 分钟；探查每次只定位一个问题，返回最多 5 个关键文件及阶段证据。已知文件/符号直接定位，超时后复用已确认结果。

正式交付时，Agent 只维护 `任务结果.json`：原需求、实际对象和证据保持完整，`acceptance` 可省略或只更新实际涉及的层，`report.change/verification/todo` 各写一两句，关闭独立 Reviewer 时另在 `report.standards/spec` 记录自检。调用 `prepare_delivery` 后自动生成以具体改动、成果文件和必要待办为主体的完成报告，验收矩阵从任务结果动态展示，验证及证据默认折叠；报告不写交付状态行，不复制需求表、平台明细、执行过程或同构/克隆清单，简单任务正文约200字。真实数据清空等风险在待办保留一句提醒，详细步骤留 JSON/evidence。`report.change` 写明本轮入口和行为变化，分析任务直接写关键结论；用户成果通过 `report.deliverables=[{"title":"数据来源说明","path":"evidence/数据来源说明.md"}]` 列出实际文件。页面优先展示改动和可点击成果，验证统一在下方折叠区查看；历史任务自动识别需求证据已引用的 Markdown 说明文档，不回写历史文件。旧长报告首次转换时原样归档到 evidence，历史已完成任务不自动重写。旧 JSON 缺少 report 时可继续校验并从现有字段生成摘要。

矩阵只引用已有证据，缺失的报告和矩阵由系统生成；说明缺项保留提示，不为矩阵额外扩测；无需手动读回 JSON 逐字段检查，通过且内容未变不重复调用。报告全文由程序维护，内容变化只更新 JSON；工作台收尾补入本轮、当前行为版本的 Standards/Spec，并将同一结果卡片用于任务摘要，避免状态重复维护。最终回复只给必要待办和工作包位置。普通变更按需使用，不增加三件套强制要求。

Agent 收尾优先一次调用 `prepare_delivery(updates=...)`：requirements 按预置 id、platform_changes 按 target、acceptance 按层 id 合并，runtime/report 按字段合并，未传内容保留，无需重写需求原文或整份 JSON。工具自动带入本轮当前行为版本的 `fuyun_verify` 记录到 `verification_records`、独立复核结论到 `reviewer`，并同步 runtime 验收层；业务覆盖和待办仍由 Agent 判断，局部检查不会自动提升业务状态。行为版本及真实失败取证仍在变更时及时登记。校验失败不写文件，修正后须重传本次更新；`check_only` 可预览更新但不保存，已完成任务只允许检查现有结果。

本轮存在通过回读的浮云配置快照差异时，工具自动补入 `platform_changes` 的对象、可识别的编码和版本及证据引用。Agent 只需补充未覆盖对象和业务说明。`report.change` 为空时，报告取已有需求改动结论。

命令行也可调用同一入口：

```bash
python3 scripts/prepare_delivery.py <工作台任务ID> --check-only
python3 scripts/prepare_delivery.py <工作台任务ID>
```

`--check-only` 只校验并预览卡片，不写工作包；已完成任务只允许只读检查。`runtime=pending` 在待办保留业务待验，不因报告生成或 Reviewer 完成而提升为通过。

浮云任务使用 `fuyun_verify` 固定入口，规则见 `~/.pi/agent/references/fuyun-verification.md`。列表改动先传 `kind=platform,view_codes=[受影响viewCode]`，工具用业务账号做空条件第一页查询；`query` 与分页列表 `cases` 自动追加基础查询，并保留实际请求的上下文参数。500、业务错误或分页结构异常即失败，账号/连接不可用为pending，均停止后续请求并标记skipped。只按本次改动追加筛选 `query` 或排序等 `cases`；基础请求复用为筛选的清除条件检查。已有配置回读证据直接引用，业务写入继续走 `fuyun_execute` 原门禁。

后端差异放项目根 `AGENTS.md` 的 `fuyun-verify` JSON块，执行器按目标选择固定JDK/仓库/模块及Gradle或javac路径；不在任务内反复切换构建方式。javac明确编译当前指定源码并运行JUnit，仅表示局部测试通过；固定依赖缺失或Gradle定义变化时停止。示例：

```bash
python3 scripts/verify_fuyun.py --project-root /Users/gali/JobProjects/hcp --target backend --test com.dcjet.cs.erp.service.MainlandDeliverySingleLogisticsTest --output /tmp/hcp-verification
```

结果保存当前任务 `evidence/`，工作台记录 `fuyun_verification` 事件与独立验证计时。当前运行的真实失败参与交付预检及执行收尾，同一请求及断言复验通过才清除；无关成功、较弱断言、pending或skipped不能覆盖已知失败。列表改动在 `platform_changes.code` 登记viewCode，交付时核对基础查询的行为版本及原生写入审计时间；首次因环境不可用而pending可保留业务待验，不能写成业务通过。测试、配置、真实运行时的范围分别保留，收尾JSON集中引用证据。原 `verify_hcp.py` 命令兼容保留。

验证断言中 `min` 仅比较数值，数组条数使用 `result.length min N`，数组非空使用 `{"path":"result","op":"non_empty","expected":true}`；类型错误会返回实际类型和修正提示。每次验证保存独立证据文件，工作台记录摘要及响应哈希。数组误用 `min N` 后，只有同一任务、运行轮次、行为版本及请求，响应除顶层 `timestamp` 外一致，全部其他断言保留并通过，才自动允许改成同阈值的 `.length min N`（N=1也可改为 `non_empty`）。原失败保留，追加 `fuyun_verification_correction` 审计，结果明细以 `superseded_by` 引用替代事件；预检只读。证据缺失或变化、历史记录无哈希、业务500、较弱检查及跨轮/版本均不适用自动纠错，业务待验状态也不会因此提升。

工作台启动 Pi 时会传入任务模式和工作包路径。`workbench-gate.ts` 提供工作台任务的业务约束：任务模式、Reviewer 开关与次数、交付预检、原始需求和验收规则；`gali-workflow.ts` 强制执行通用安全：凭证保护、危险及外部命令确认、项目外文件写入确认、Fuyun 写入与回读门禁，并适配 Reviewer 输出协议。通用安全确认统一由全局扩展执行，同一操作只确认一次。队列、Git 基线、人工阻塞、人工复核及 Redmine 收尾以工作台为唯一事实源。探索任务若首次尝试写文件或写 Fuyun，工作台会要求升级为普通变更后再继续。

### 工作台 ↔ Pi 接口契约

契约分布在两个代码库：仓库内 `extensions/workbench-gate.ts` 及其业务策略模块与 Pi 全局 `~/.pi/agent/extensions/gali-workflow.ts`（执行安全门禁）。**双端共用的环境变量名、entry 类型、通知文本、文件名和 Reviewer 结果格式收敛在 `contracts/workbench-contract.json`（唯一事实源）**：本仓库 Python 与扩展在运行时读取该文件，Pi 全局扩展通过 `GALI_CONTRACT_PATH` 读取同一文件。工作台扩展完成业务准入后才创建 Reviewer 运行记录，全局扩展补入输出格式、解析原始结果并回填运行状态，附加版本化 `WORKBENCH_REVIEW_RESULT=` JSON；工作台后端只校验该标准化结果并投影为任务事件。交付文件和验收矩阵由工作台服务端统一预检，工作台扩展调用 `check_only` 接口。全局扩展在工作台会话中不注入任务模式或复核次数规则；主 Agent 的业务提示由工作台扩展统一提供，子 Agent 只接收角色和任务所需规则。`tests/test_workbench_contract.py` 验证契约结构和两端接线，不复制 Reviewer 字段、枚举或文案作为第二份校验清单。

启动方式：`pi rpc --session-id <id> --extension extensions/workbench-gate.ts --approve`，工作目录为项目根，并注入以下环境变量（设置方均为 `services/pi_workbench_service.py`）：

| 变量 | 值 | 消费方与用途 |
|---|---|---|
| `GALI_WORKBENCH` | `1` | gali-workflow 以此让位生命周期职责：不建 taskScope、不拦 scope 漂移、Fuyun pending 收尾降为警告、reviewer 范围记为 `WB-<任务ID>` |
| `GALI_WORK_ITEM_ID` | 任务 ID | 系统提示与 reviewer 范围标识 |
| `GALI_WORK_MODE` | `investigate` / `change` / `delivery` | workbench-gate 的初始模式；gali-workflow 兜底读取（会话 entry 优先） |
| `GALI_PROJECT_ROOT` | 项目根路径 | 工作包合法性校验：必须位于 `<root>/work/` 之下 |
| `GALI_WORK_PACKAGE` | 已分配工作包路径 | 仅 change/delivery 设置；Fuyun 证据落点 |
| `GALI_WORK_PACKAGE_CANDIDATE` | 预留工作包路径 | 探索任务升级后工作台建目录，该路径即时生效，无需重启会话 |
| `GALI_REVIEW_OWNER` | `workbench` | 预留，当前无消费方 |
| `GALI_WORKBENCH_API` | 本机工作台 API 地址 | `knowledge_*` 工具调用后端查询与审计 |
| `GALI_WORK_RUN_ID` | 当前运行 ID | 关联知识查询、读取和采用事件 |
| `GALI_CONTRACT_PATH` | `contracts/workbench-contract.json` 绝对路径 | Pi 扩展读取双端共享契约 |
| `GALI_KNOWLEDGE_ACTOR` | 仅探查子进程设为 `scout` | workbench-gate 据此给知识事件打 actor 标记；主会话不设置（默认 main） |

探索→变更升级握手：探索会话首次触发修改类操作时，workbench-gate 弹确认；用户同意后写入会话 entry `gali-workbench-mode/v1`（`{mode, changedAt}`，gali-workflow 优先于环境变量读取），发通知 `[workbench-mode] change`，并阻断当次操作提示重试。工作台监听到该通知即持久化 `item.mode=change`、创建工作包、补记 Git 复核基线。

工作包约定：路径为 `<项目根>/work/RM-<工单号>-<标题>`（正式交付且有工单号）或 `WB-<任务ID>-<标题>`；探索任务不建包。包内 `evidence/` 是 Fuyun 快照、回滚参考与审计文件的固定落点。正式交付保留 `完成报告.md`、`任务结果.json` 两个顶层交付文件，验收矩阵保存在任务记录中并由工作台页面展示；报告从 JSON 生成，只含改动、验证、必要待办和证据入口。人工清单只列本次需求的必要缺口，不默认扩大到全地区/全角色回归。旧工作包中的开发切片/验证记录/复核记录仍兼容读取，新任务不再创建。独立 Reviewer 按任务开关执行；修复阻断后只复核修复点，不设成功复核次数上限；执行失败两次后由主 Agent 自检，保留独立复核未完成状态继续收尾，无需追加次数。仅定位验收单据的分页查询标记 `purpose=sample_lookup`，成功但零记录自动待验，不停止其他独立检查；真实功能失败仍须修复。只在业务口径、授权范围、不可逆操作或无法自行查得的必要信息上请求用户决策。发生过 Fuyun 写入时保留审计标记。

普通变更和正式交付还会预置 `任务结果.json`：按原需求编号保存入口、实际对象、改动、验证状态和证据，驳回反馈追加为新条目。Agent 保留系统预置的 `id`、`requirement`，补齐 `entry`、`target`、`change` 后标记 `covered`；不适用时说明依据。reviewer 前置检查会拦截未覆盖条目；任务收尾及刷新报告时校验任务身份和需求完整性，将结果写入任务事件。校验不通过会显示问题并保留人工复核入口。

`platform_changes` 按 `target=类型:ID` 跨轮合并，记录名称、版本、改动、`applied/reverted` 和本工作包 `evidence/` 内的审计文件。Pi 受控配置写入通过同对象回读后会保存快照对，工作台把实际配置差异随审计事件入库并按轮展示。Agent 的改动说明可作为补充，缺少快照对时沿用入库明细或历史 Markdown 摘要。`runtime` 独立记录开发环境业务验证状态与方式；配置回读、离线测试不能填业务通过，尚未实跑显示“待开发环境业务验证（不阻塞）”。`pending`/有依据的 `n/a` 只产生软提醒，不阻塞复核、任务完成或收尾；真实功能失败仍需按 Spec 处理。服务端校验的是记录完整性与证据文件存在性，业务事实仍需 Agent 和人工复核。

reviewer 的超时、失败与有效复核分别记录。有效复核须返回固定契约：`STANDARDS_STATUS=pass|block`、`SPEC_STATUS=pass|block`、`RUNTIME_STATUS=passed|pending|failed|n/a`、`BLOCKERS=...`、`REVIEW_STATUS=completed`；完成标记表示检查结束，仍可包含阻断项。`runtime=pending/n/a` 不得单独驳回任务，真实功能失败、需求遗漏和证据契约错误仍按阻断项处理。超时或失败不占成功复核额度，最多允许两次失败/中断恢复；累计两次后停止继续并转人工。超时会提示主 Agent 缩小上下文重试，会话恢复时悬挂尝试记为失败。失败输出保留阶段结论，修复复核聚焦阻断项和受影响链路。Pi 全局扩展或 reviewer 定义更新后，新进程加载新配置，已有会话须重新加载。

工作台配置位于 `config.yaml`：

```yaml
workbench:
  enabled: true
  pi_bin: pi
  poll_seconds: 2
  redmine_mcp_command: /path/to/run-redmine-mcp.zsh
  codex_escalation_enabled: true
  codex_escalation_rejection_threshold: 1
  codex_bin: /path/to/codex
  codex_node_bin: /path/to/node/bin
  codex_escalation_timeout_seconds: 900
  execution_escalation_enabled: true # 控制是否产生新的主执行升级，既有升级目标继续沿用
  execution_escalation_provider: dces-gpt
  execution_escalation_model: gpt-6-astra
```

Redmine 凭证由 MCP 服务管理，不保存在工作台数据库中。

浮云任务需要改后业务验证时，可在项目 `_local/凭证.md` 中同时配置默认账号和业务账号：

```text
实例地址: http://example.internal
账号: <管理账号>
密码: <管理密码>
业务账号: <业务账号>
业务密码: <业务密码>
```

管理读写继续使用默认账号；Pi 仅在改后业务验证时选择业务账号。凭证只由 `fuyun_*` 工具内部消费，不进入模型上下文。

基础对象创建使用 `fuyun_schema`（`table/er/unique`），调用规则见 [extensions/fuyun-schema.md](extensions/fuyun-schema.md)。默认预演，执行后核对完整元数据和物理结构；唯一约束仅限当前工作包由该工具创建且仍为空的 PostgreSQL 业务表，执行前展示 DDL 确认，凭证在工具内部消费。生成的 Liquibase 脚本需纳入项目变更集。Pi 全局扩展注册此入口，已有运行中的 Pi 进程需重新启动任务进程后加载。

原生表单保存校验使用 `fuyun_create(target_type=formCheck)`，固定走 `actAppFormCheck/add?formKey=...`，只允许单条 `checkType=2` 只读 SQL；工具创建前用 `queryAll` 查重，创建后按 `formKey/checkSql/checkOperator/expectedValue` 回读。

实体注册后以原ID查询表头与全部列，不使用表名缓存判断成功。部分注册中断先用原报文 `recover=true` 只读核查；确认为“已注册待建表”后使用 `resume=true` 仅对原ID续建物理表。曾发起物理建表的未知结果不会重试，详见上述恢复规则。

### Fuyun 批量写入

Pi 扩展提供 `fuyun_batch_apply`。将 manifest 和各项 `payload_path` 放在当前任务工作包的 `evidence/` 目录后调用：写入项的写前快照最多并发 3～5 个，实际写入与回读仍逐对象串行；每个通过回读的项会写入同名 `.state.json`，失败或 pending 后再次调用会从未完成项继续。

manifest 最小格式：

```json
{
  "version": 1,
  "base_url": "http://example.internal",
  "items": [
    {
      "kind": "write",
      "target": "view:123",
      "snapshot_endpoint": "/api/eform/manage/actAppView/list?id=123",
      "write_endpoint": "/api/eform/manage/actAppView/edit",
      "payload_path": "work/RM-219501-示例/evidence/view-123-payload.json",
      "verify_assertions": {"result.id": "123", "result.viewCode": "example"}
    }
  ]
}
```

`kind=create` 可用于受控创建端点，需额外提供 `target_type`、`create_endpoint` 和含 `{id}` 的 `readback_endpoint`。批量工具不会并行写入，也不会跳过写后回读。

首次安装或升级依赖执行 `scripts/bootstrap.sh`；日常 launchd 启动只加载已固定的 `.venv`，不会联网安装依赖。

工作台 Node 固定为 `.nvmrc` 中的 `22.19.0`。首次准备环境时在工作台目录执行 `nvm install`；启动脚本通过 `scripts/node-env.sh` 优先使用该版本，缺失或版本不符时停止启动。此设置仅作用于工作台进程及其子进程，不修改系统默认 Node；业务项目仍按自身配置选择构建版本。

### 人工处置不可用的验证样本

维护人员可运行 `.venv/bin/python scripts/mark_sample_unavailable.py --help` 登记 `sample_unavailable`。需指定原验证事件/检查、之后同请求确认零条结果的事件/检查、当前运行、已有明确批准回复的 blocker、处置原因和工作包内人工验收步骤路径。默认预演，核对后加 `--apply` 写入处置事件。

此入口仅支持成功只读列表请求返回零条、且原失败仅为空数组 `all_eq` 的样本定位，不处理 HTTP/业务错误、基础查询、竞态或实际数据不符。原失败及其证据不改写，结果 JSON 同时展示失败和人工处置；业务状态必须保持 `pending`，后续独立失败仍阻断。证据、人工回复或验收步骤发生变化后需重新处置。更新服务代码后需重启后端生效。

## Telegram 命令控制

Telegram Bot 是 Workbench 的远程控制面，适合在任务等待复核或阻塞确认时处理：

- `/reviews`：列出待人工复核的任务与完成摘要
- `/review <任务ID>`：查看完成报告、Diff 摘要和改动文件
- `/blocks`：列出等待确认的阻塞项
- `/block <阻塞ID> allow [处理说明]`：允许 Pi 继续执行
- `/block <阻塞ID> reject <原因>`：拒绝当前操作并停止任务
- `状态`、`任务列表`、`截图`、`claude <任务内容>`、`codex <任务内容>`：查看本机状态、任务或派发后台任务

所有 Telegram 命令均受 `allowed_chat_ids` 白名单保护；Workbench 页面和 API 仍只监听本机地址。

## 功能

- 查看 Mac CPU、内存、磁盘、网络、公网 IP
- 监控 Codex Desktop、Claude Code、Cursor、VSCode、Chrome
- 获取桌面截图
- 获取指定应用窗口截图
- 查看 Claude/Codex 最近日志
- 判断 Claude 是否疑似卡住
- 通过微信派发 Claude 简单任务
- 查询任务列表
- 任务完成后主动推送微信通知
- 白名单控制与命令审计

## 架构

```text
浏览器 / Telegram / Wechaty
            ↓
       FastAPI API 进程
            ↓
       SQLite 事实源
       ├── WorkItem 状态机
       ├── ExecutionRun / Review / Blocker
       ├── TaskEvent 审计事件
       └── runner_commands 持久化命令队列
            ↓
       独立 Runner 进程
       ├── Pi Runtime
       ├── Agent 子进程
       └── 工作包 / evidence / Git / 外部工具
```

API 进程负责接口、看板、调度和状态投影。Runner 进程负责 Pi 子进程及其心跳，二者通过 SQLite 命令队列通信。任务状态带版本号和租约，Runner 会持续更新心跳，服务重启时按租约恢复或中断任务。

旧的微信 `claude <内容>` 和 `codex <内容>` 入口保留返回格式，但新提交会先创建 WorkItem，旧 `Task` 记录仅作为兼容投影。

## 技术栈

- Python 3.12+
- FastAPI
- Pydantic
- SQLite
- SQLAlchemy
- Wechaty
- psutil
- loguru
- yaml
- osascript
- screencapture
- launchd

## 目录结构

```text
agent-monitor/
├── app.py
├── config.yaml
├── requirements.txt
├── README.md
├── PRD.md
├── api
│   ├── wechat.py
│   ├── status.py
│   ├── screenshot.py
│   └── task.py
├── services
│   ├── monitor_service.py
│   ├── screenshot_service.py
│   ├── process_service.py
│   ├── task_service.py
│   └── log_service.py
├── providers
│   └── wechaty_provider.py
├── models
│   ├── task.py
│   └── audit.py
├── database
│   └── sqlite.db
├── logs
│   ├── app.log
│   ├── claude.log
│   └── codex.log
├── screenshots
├── tests
└── scripts
```

## 微信命令

| 命令 | 说明 |
| --- | --- |
| 状态 | 查看 Mac 与 Agent 总体状态 |
| 截图 | 获取当前桌面截图 |
| codex | 查看 Codex 状态 |
| claude | 查看 Claude 状态 |
| cursor | 查看 Cursor 状态 |
| chrome | 查看 Chrome 状态 |
| claude日志 | 查看 Claude 最近 100 行日志 |
| codex日志 | 查看 Codex 最近 100 行日志 |
| codex截图 | 获取 Codex 窗口截图 |
| claude截图 | 获取 Claude 窗口截图 |
| cursor截图 | 获取 Cursor 窗口截图 |
| chrome截图 | 获取 Chrome 窗口截图 |
| claude <任务内容> | 派发 Claude 后台任务 |
| codex <任务内容> | 派发 Codex 后台任务 |
| 任务列表 | 查询最近任务 |
| 帮助 | 返回命令列表 |
| 唤醒 | 唤醒屏幕 |
| 息屏 | 关闭显示器 |

## 返回示例

### 状态

```text
Mac Mini

CPU: 18%
Memory: 13GB / 32GB
Disk: 45%
Network: Online
Public IP: 1.2.3.4

Agent:
🟢 Codex Desktop
🟢 Claude Code
⚪ Cursor
⚪ VSCode
🟢 Chrome
```

### Agent 状态

```json
{
  "codex": {
    "running": true,
    "pid": 1234,
    "cpu": 8.2,
    "memory": 512,
    "started_at": "2026-06-18T08:30:00+08:00",
    "uptime_seconds": 3600
  }
}
```

### 任务提交

```text
任务已提交

任务ID：
202606180001
```

## 配置

`config.yaml`：

```yaml
app:
  host: 127.0.0.1
  port: 18081
  timezone: Asia/Shanghai

wechat:
  enabled: true
  whitelist:
    - wxid_xxx
  allow_file_helper: true

screenshot:
  path: ./screenshots
  retention_days: 7

agent:
  codex:
    display_name: Codex Desktop
    process_name: Codex
    log_path: ./logs/codex.log
  claude:
    display_name: Claude Code
    process_name: claude
    log_path: ./logs/claude.log
    stuck_threshold_minutes: 5
  cursor:
    display_name: Cursor
    process_name: Cursor
  vscode:
    display_name: VSCode
    process_name: Code
  chrome:
    display_name: Chrome
    process_name: Google Chrome

security:
  forbidden_keywords:
    - rm -rf
    - shutdown
    - reboot
    - sudo
```

## API

### 状态

```http
GET /api/status
GET /api/status/agents
GET /api/status/agents/{agent_name}
```

### 截图

```http
POST /api/screenshot/desktop
POST /api/screenshot/window/{agent_name}
```

### 日志

```http
GET /api/logs/{agent_name}?lines=100
GET /api/logs/{agent_name}/health
```

### 微信

```http
POST /api/wechat/command
POST /api/wechat/push
```

## 安全

### 白名单

仅允许配置内的微信 ID 使用：

```yaml
wechat:
  whitelist:
    - wxid_xxx
```

### 禁止危险命令

禁止执行包含以下关键词的任务：

- `rm -rf`
- `shutdown`
- `reboot`
- `sudo`
- `launchctl`
- `chmod 777`
- `mkfs`
- `dd if=`

任务派发只允许固定格式：

```bash
claude -p "<任务内容>"
```

不得直接执行用户输入的 Shell。

### 命令审计

所有微信命令记录到 SQLite：

- 时间
- 微信用户
- 命令
- 执行结果
- 是否成功
- 错误摘要

## 安装

### 1. 安装或升级依赖

```bash
cd /path/to/agent-monitor
scripts/bootstrap.sh
```

### 2. 初始化目录

```bash
mkdir -p database logs screenshots scripts
```

### 3. 启动服务

```bash
./scripts/start.sh
```

### 4. 验证

```bash
curl http://127.0.0.1:18081/api/status
```

## 一键启动

`scripts/start.sh` 会同时启动 API 和独立 Runner：

```bash
./scripts/start.sh
```

执行：

```bash
chmod +x scripts/start.sh
./scripts/bootstrap.sh
./scripts/start.sh
```

## Telegram Bot 配置

推荐入口。Telegram Bot 不依赖 Web 微信，稳定性比 Wechaty 更好。

### 1. 创建 Bot

在 Telegram 搜索 `@BotFather`，发送：

```text
/newbot
```

按提示创建后拿到 Bot Token。

### 2. 配置 Token

复制环境变量文件：

```bash
cp .env.example .env
```

编辑 `.env`：

```bash
TELEGRAM_BOT_TOKEN=你的token
```

或写入 `config.yaml`：

```yaml
telegram:
  enabled: true
  bot_token: 你的token
  allowed_chat_ids: []
```

### 3. 获取 chat_id

启动后端：

```bash
./scripts/start.sh
```

另开终端启动 Telegram：

```bash
./scripts/start_telegram.sh
```

给 Bot 发送：

```text
/id
```

Bot 会返回：

```text
chat_id: 123456789
```

将它加入 `config.yaml`：

```yaml
telegram:
  enabled: true
  bot_token: 你的token
  allowed_chat_ids:
    - "123456789"
```

重启 `./scripts/start_telegram.sh`。

### 4. 使用命令

直接给 Bot 发：

```text
帮助
状态
截图
claude日志
codex日志
任务列表
claude 分析订单模块
/reviews
/review <任务ID>
/blocks
/block <阻塞ID> allow 已确认
/block <阻塞ID> reject 不允许修改该配置
```

## Wechaty Bridge

Node Wechaty 负责微信消息监听和主动推送桥接。

```bash
npm install
npm run wechaty
```

或使用脚本：

```bash
./scripts/start_wechaty.sh
```

消息流：

```text
微信消息 -> providers/wechaty_provider.js -> POST /api/wechat/command -> 回复文本或图片
任务完成 -> POST http://127.0.0.1:18080/push -> Wechaty 主动推送
```

需要先在 `config.yaml` 配置 `wechat.whitelist`，可填 `contact.id`，也可临时填终端打印出的 `contact.name()`。推荐最终使用稳定的 `wxid_xxx`。

如果扫码后出现 `wechat4u` / `AssertionError 1 == 0`，表示当前微信账号不支持 Web WeChat 登录。可选方案：

1. 换一个允许 Web 微信登录的微信号。
2. 使用 Wechaty Puppet Service token：

```bash
export WECHATY_PUPPET_SERVICE_TOKEN=你的token
./scripts/start_wechaty.sh
```

3. 暂时用 API 直接测试后端：

```bash
curl -X POST http://127.0.0.1:18081/api/wechat/command \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"Lanlanlan_i99","command":"帮助"}'
```


## 开机自启动

生成 `scripts/com.agent.monitor.plist` 和 `scripts/com.agent.monitor.runner.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.agent.monitor</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>/path/to/agent-monitor/scripts/start.sh</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/path/to/agent-monitor</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/path/to/agent-monitor/logs/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>/path/to/agent-monitor/logs/launchd.err.log</string>
</dict>
</plist>
```

安装：

```bash
cp scripts/com.agent.monitor.plist ~/Library/LaunchAgents/com.agent.monitor.plist
cp scripts/com.agent.monitor.runner.plist ~/Library/LaunchAgents/com.agent.monitor.runner.plist
launchctl load ~/Library/LaunchAgents/com.agent.monitor.plist
launchctl load ~/Library/LaunchAgents/com.agent.monitor.runner.plist
```

卸载：

```bash
launchctl unload ~/Library/LaunchAgents/com.agent.monitor.plist
launchctl unload ~/Library/LaunchAgents/com.agent.monitor.runner.plist
rm ~/Library/LaunchAgents/com.agent.monitor.plist
rm ~/Library/LaunchAgents/com.agent.monitor.runner.plist
```

## 测试

```bash
bash -c 'source scripts/node-env.sh && .venv/bin/pytest -q && node --test tests/*.test.mjs'
```

核心测试范围：

- 命令解析
- 白名单校验
- 危险命令过滤
- Agent 进程识别
- Claude 卡住判断
- 任务状态流转

## 开发原则

- 代码模块化
- 类型注解完整
- 日志完善
- 异常处理明确
- 最小功能优先
- 支持后续插件化扩展
- 优先兼容 macOS Sonoma / Sequoia

## Codex 连续会话

`codex <任务内容>` 默认使用 Telegram requester 专属的 Codex 会话上下文。

| 命令 | 说明 |
| --- | --- |
| `codex 审查当前项目` | 第一次新建 Codex 会话，后续自动续接 |
| `/codex session` | 查看当前绑定的 Codex session id |
| `/codex new` | 重置上下文，下一次 `codex` 新建会话 |
| `/codex resume <session_id>` | 手动绑定已有 Codex 会话 |

Claude 和 Codex 互不抢 active agent，可并行：

```text
claude 总结需求
codex 审查代码
/ps
```

## cc-connect Inspired Enhancements

参考 cc-connect 的远程 Agent 控制思路，已增加以下增强命令：

| 命令 | 说明 |
| --- | --- |
| `/help` | 查看帮助 |
| `/status` | 查看系统状态 |
| `/tasks` | 查看任务列表 |
| `/ps` | 查看当前工作目录和运行中任务 |
| `/dir` | 查看后台 Claude 工作目录 |
| `/dir /path/to/project` | 设置后台 Claude 执行目录 |
| `/dir reset` | 重置为默认执行目录 |
| `/cancel` | 取消最近一个运行中任务 |
| `/cancel <任务ID>` | 取消指定任务 |
| `/screenshot` | 获取截图 |
| `/wake` | 唤醒屏幕 |
| `/sleep-display` | 息屏 |

`claude <任务内容>` 会在后台执行 `claude -p`；`codex <任务内容>` 会在后台执行 `codex exec`。两者可以并行运行，并使用 `/dir` 设置的目录作为 cwd。

## 后续扩展

- RustDesk 状态监控
- Docker 容器监控
- PostgreSQL 监控
- Git 仓库状态
- Cursor Agent 监控
- Gemini CLI 监控
- GitHub Actions 监控
- MCP 服务监控
- Home Assistant 集成
