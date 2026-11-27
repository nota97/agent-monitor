# PRD 只读排查

线上查询始终使用用户 `/prd-connect` 提供的业务身份，接口和方法由 `fuyun-prd.mjs` 的 `READ_APIS` 固定校验。新增采集和本地证据处理不扩大白名单。操作日志和数据日志允许通过以下 GET 接口查询，筛选参数放在 URL，默认 pageNo=1、pageSize=20，每页最多100条：

- `/api/system/log/operationlog/list`
- `/api/system/dataLog/list`

两个接口均支持 cURL 导入、原请求重放、批量及有界分页；自动分页要求响应符合下文的 `result.records/total` 契约，实际权限由业务账号决定。其他操作历史、部署版本仍可由有权限人员提供脱敏 JSON 后离线导入。

## 连接与复现

1. 用户执行 `/prd-connect <cURL 文件路径> [排查描述]`，或命令后粘贴单条 Copy as cURL (bash)。手动入口只填部署根地址，含 `/api/` 的完整接口地址会被拒绝。
2. 导入的请求保存为 `original`。首次取证优先调用 `fuyun_prd_query`，参数 `{"replay_id":"original"}`。工具沿用原 endpoint、body、语言、Referer 和路由头，不猜测企业上下文。
3. 后续可使用返回的 `query_id` 重放。覆盖 `query_payload` 时提交整个对象；覆盖 GET 单据 ID 时提交完整 `endpoint`。`request_diff` 记录相对于模板的改动；`stores`、`fks`、`parameterValue` 相对原请求有变更或缺失时，无论是否重放都返回上下文警告，不自动补值。仅覆盖 `lang` 时同步更新 URL 的语言参数。
4. 重放限同一接口和页面标识（包括 viewCode/formCode/formKey/objCode/viewDragLayoutCode）。跨页面使用实际请求显式提供 endpoint、body 和上下文；缺失原上下文会返回 `context_warnings`，工具不会擅自继承 Referer、declare 或企业 stores。

`/prd-status` 显示连接、是否有 original 和证据目录。Token 仅在当前会话内存；切换项目/会话或 reload 后重新连接。重新连接会清除旧模板，同一会话已落盘证据继续保留。断开后仍可处理当前会话本地证据。

## 查询诊断与证据

查询返回 `status`、`http_status`、`business_code`、`error_kind` 和响应中可用的 `trace_ids`。`error_kind` 区分网络、超时、取消、重定向、非 JSON、响应超过 1 MiB、HTTP 错误、业务失败和认证/权限问题。响应追踪信息只取固定的请求 ID/trace 字段，不收集任意响应头。

- HTTP 200 的业务失败仍为失败；401 清连接，403 保留连接并报告权限缺口。
- 默认保存每次查询的脱敏请求、响应和网络失败记录，返回 `artifact_id`、`evidence_path`、`evidence_index`。`query_id` 用于请求重放，`artifact_id` 用于证据处理。
- `save_evidence=false` 只跳过短成功响应；失败和大响应仍存证。预检不通过时不会发请求。
- 输出过大只返回有界预览和文件路径；完整文件未截断。读取完整文件后再分析字段，不能根据预览断言缺值。
- 目录权限 0700、文件 0600，索引按当前项目和会话隔离。临时证据不会自动删除；需要长期保存时导出到工作包。reload/重启后不会自动重新挂载旧临时证据包。

## 受限批量和分页

`fuyun_prd_collect` 的两种模式：

```json
{"mode":"batch","requests":[{"replay_id":"original"},{"endpoint":"/api/eform/engine/formEngine/getData?formKey=实际表单&id=实际记录ID","page_path":"/实际HTTP页面路径"}]}
```

整批先做白名单和参数预检，再串行查询；最多 10 个请求，任一失败即停止。这里的页面和 ID 必须来自实际请求或已核实的调用链。

```json
{"mode":"paginate","request":{"replay_id":"original"},"max_pages":5,"max_rows":500,"id_field":"id"}
```

分页仅接收 `result.records` 数组和数值 `result.total` 的响应，必须从 pageNo=1 开始；分页参数放在 URL。单页仍限 1–100，最多 10 页、1000 行。工具保持原 pageSize 和父子关联参数，不自行更换排序或过滤。

`complete=true` 要求各页 total 一致、稳定 ID 均存在且无重复、采集条数等于 total；存在 current/size 时同时核对。失败、总数漂移、缺 ID、重复 ID、短页不匹配或达到上限均返回 `status=incomplete` 和 `reason`。若剩余额度放不下完整一页，会提前停止，不擅自缩小 pageSize 导致偏移变化。

完整性仅表示本次分页检查通过，不代表数据库事务快照；同数目的记录替换等并发变化仍可能无法识别。

## 本地证据处理

`fuyun_prd_evidence` 不发任何网络请求。

| action | 必需参数 | 结果 |
|---|---|---|
| index | 无 | 当前证据目录、索引及最近100条条目 |
| export | output_path | 导出当前项目 evidence/ 或工作包 evidence/ 下的新目录；不覆盖既有目录 |
| import | path | 导入用户指定的脱敏普通 JSON（最多1 MiB、1000条对象） |
| compare | left_id、right_id、keys、fields | 按显式稳定键对照完整快照，保存报告 |

导入格式：

```json
{
  "kind":"operation_history",
  "source":"有权限人员导出的单据操作记录",
  "captured_at":"2026-11-21T04:00:00Z",
  "records":[{"document_id":"实际单据ID","time":"实际操作时间","operation":"实际操作","trace_id":"实际追踪ID"}]
}
```

`kind` 支持 `operation_history`、`deployment_version`、`business_snapshot`；业务快照还须声明 `complete:true/false`。records 内容由证据提供者整理，工具不验证操作真实性，也不执行其中的 SQL/脚本。保留 source/captured_at，并明确标注“用户提供的离线证据，未由工具认证”。导入前由提供者去除不必要的敏感业务内容；工具额外脱敏凭证字段、当前 Token、Bearer/JWT 和常见凭证文本。凭证/配置目录、符号链接和非 JSON 文件拒绝导入。

对照示例：

```json
{
  "action":"compare",
  "left_id":"源快照artifact_id",
  "right_id":"目标快照artifact_id",
  "keys":[{"left":"lineNo","right":"lineNo"}],
  "fields":[{"left":"extractNo","right":"linkedNo"},{"left":"extractLineNo","right":"linkedLineNo"}]
}
```

稳定键必须来自已核实的业务对应关系，不能仅为方便选择行号。keys 支持1–5组映射，fields 支持1–20组映射；默认记录路径为查询的 `response.result.records`，或分页/离线快照的 `records`，可用 left_path/right_path 显式指定点路径。

键按类型和值精确匹配（数字1与字符串"1"不同）。缺失/null/空键和重复键单独报告为歧义，不按数组顺序配对；字段缺键、null、空字符串分别报告。报告行索引从0开始。失败、截断、不完整分页以及条数未达到 total 的单页不能用于确定对照。字段不同只证明当前快照差异，不证明变化原因。

## 验证边界

本地验证命令：

```sh
node --test tests/fuyun_prd.test.mjs tests/fuyun_prd_investigation.test.mjs
```

测试使用合成数据、本地 HTTP 服务和 Pi 实际加载器；不连接生产。生产验证需用户重新连接并提供实际请求；真实权限、实例分页契约和线上业务结果以那次查询为准。
