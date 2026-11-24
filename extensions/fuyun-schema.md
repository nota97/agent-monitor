# 浮云基础对象创建

新建业务表、独立单表 ER，或为本任务新表加唯一约束时使用 `fuyun_schema`。既有对象微调仍走 `fuyun_write`；表/ER不放入通用批量创建。

## 执行

1. 从需求确认应用 `groupId`、业务数据源 `dsCode`、表名和完整字段；生成 `evidence/` 下的候选 JSON。
2. 传 `action` 和 `payload_path` 预演（`apply` 默认 false）。预演只检查报文，不请求平台；需看到结构正确再执行同报文 `apply=true`。
3. `table` 完成实体注册 → 物理建表 → 全量元数据/物理字段回读。工具生成新 ID，注册时固定 `isSync=0`；用 `queryById` 取表头、`queryActAppColByMainId` 取全部列校验。名称查重/ER发现使用 `queryPageAll` 列表；不用可能缓存创建前null的 `getTableByTableName` 判定注册结果。
4. 需要唯一约束时执行 `unique`。工具只认当前工作包的新表创建记录，回读表 ID/应用/数据源/字段，通过原数据源只读检查实际search_path和目标表目录，确认唯一schema、完整列集合及表OID后生成固定DDL。确认后执行事务：加独占锁 → 核对OID未变 → 拒绝非空表 → 加UNIQUE → 提交；提交后独立目录回读。将审计旁生成的 `.liquibase.sql` 纳入项目变更集后才算跨环境交付完成。
5. `er` 创建单表模型，引用同应用下的物理表，核查全局编码唯一并回读 ID、编码、名称和完整关系。

成功证据直接引用工具返回的审计路径；每片分别验证，失败即停止。结果不明时保留 pending，使用原报文 `recover=true` 仅回读。完成后再次调用仅复核，不重复创建。进程被强制终止可能留下状态目录锁，人工核实无在途请求后才移除。

## 已注册、尚未建物理表的恢复

先重新启动任务的Pi执行进程，加载本次工具定义，保持原工作包和报文。`recover=true` 通过原ID核对完整实体字段，并从物理目录证明表不存在后，返回“已注册待建表”，保留pending。此时调用：

```json
{"action":"table","payload_path":"原evidence下的报文路径","resume":true}
```

`resume` 与 `apply/recover` 互斥，不重新注册或替换ID。仅允许原记录为pending、最后请求阶段为 `actAppTable/add`、没有物理建表结果的对象；续建前再次核对ID/应用/数据源/描述/全部列，以及 `isSync=0` 和物理表不存在。只调用一次 `createTable?id=原ID`，发送前持久化阶段，随后回读物理结构。管理员已完成物理表时仅验证，不再发送写请求。

若记录显示曾尝试 `createTable`，即使当时超时或物理表未查到，也拒绝resume；使用recover只读核查。报文变化、元数据不符或物理目录查询失败均拒绝续建。不通过编辑状态文件解除门禁。

按ID验证可避开表名接口缓存，但不等于清理运行时缓存。缓存是否命中过旧null仍须目标实例实证；工具不调用整表edit/syncTable或全局缓存清理来尝试修复。

## 唯一约束连接预检失败的恢复

连接属性缺失、URL无效、认证失败、连接不可达、权限不足、schema不唯一分别返回脱敏错误代码。JDBC未配置currentSchema本身不构成失败：沿原连接的实际search_path查询目标表，不能猜schema或改接其他数据源。已配置currentSchema时按同一搜索路径连接。

`recover=true`只做连接、元数据和约束目录读取。约束不存在且记录证明尚未发送DDL时，返回可使用原报文`resume=true`；恢复前核对数据库/schema/OID仍一致。仅旧版固定连接校验错误“数据源必须明确 currentSchema=ics，且具备内部用户名/密码”可迁移为已证明未执行阶段；没有phase而错误来源未知，仍不可重试。

新工具在预检阶段记录`unique-preflight`；发送DDL前持久化`unique-ddl`。曾发送或结果未知时禁止resume，仅允许recover；若目录验证约束已存在，则完成收尾而不再执行。相同固定DDL复用原确认，不重复询问业务口径。连接预检通过不等于DDL已执行，以status=complete和提交后的独立回读为准。

## 报文

`table`：`groupId/tableName/tableDesc/dsCode/actAppColList`。必须包含七要素 `id/create_by/create_time/update_by/update_time/sys_org_code/trade_code`；仅 `id` 为不可空单主键。列支持 `colCode/colName/colType/colLength/colPointLength/isKey/isNull/orderNum/showType/isRequired`。`colType` 使用平台枚举 `varchar/clob/blob/number/date`，`varchar/number` 必填正长度，数字默认小数位0，`isKey/isNull` 明确为 `Y/N`。工具拒绝自由SQL、默认值表达式、系统表、保留字段、驼峰列码及 `_数字` 后缀；表注释不含单引号、反斜杠或控制字符（旧平台会直接拼注释SQL）。

`er` 示例：

```json
{"groupId":"应用ID","objCode":"tGwMasterObj","objName":"主数据模型","objRelation":{"tableKey":"t_gw_master","tableComment":"主数据","type":"main","children":[],"fks":[]}}
```

`unique` 示例（多租户唯一键按实际需求确定）：

```json
{"groupId":"应用ID","tableName":"t_gw_master","constraintName":"uk_master_code","columns":["trade_code","business_code"]}
```

唯一约束保留 PostgreSQL 默认 NULL 语义；需要 NULL 也参与排重时，先明确需求，此入口不自动改为空字符串或设 NOT NULL。

## 边界

凭证始终在安全工具内部消费：平台认证复用现有Token/robotLogin；唯一约束内部读取该表dsCode对应的PostgreSQL JDBC数据源，以平台attributes的name/value为准，兼容attributesJson和顶层字段，使用短生命周期0600 pgpass调用本机 `/opt/homebrew/bin/psql`。密码不进命令参数、输出或审计；原始数据库错误仅在内部分类。审计仅保存已确认的数据库、schema、表OID及列集合。需要本机能访问原业务库；不支持或不可达时停止，不转Bash读取凭证。建表/ER通过平台API，不直插元数据库。

接口行为按本地平台源码核对；目标实例可能存在版本或权限差异，工具须以实际回读为准。工具回读仅证明结构，页面与业务验证另按任务需求执行。
