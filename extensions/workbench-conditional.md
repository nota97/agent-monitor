## 后端接口

实施前核对实际触发入口和发布依赖。开发环境可启动本地后端，经平台入口联调；无法启动时保留原因与待验范围。入口影响非开发环境且依赖未就绪时，保留待发布候选，待依赖就绪再激活。工作包记录入口与依赖。

## Fuyun

先读 /Users/gali/.pi/agent/references/fuyun-main-workflow.md，再按相关 skill 和工具协议执行。元数据或编排改动前读 /Users/gali/.pi/agent/references/reviewer-fuyun.md；表单改动前读 fuyun skill 的“表单改动前：先读全配置”。
平台配置、事件脚本副本、快照及离线验证材料统一保存在当前工作包 evidence/；通过平台受控工具应用并回读。后端仓库只承载实际由后端加载的实现和必要迁移，不建 db/fuyun/ 保存平台配置，也不为配置副本新建 Java/Mock 测试；平台离线验证直接读取 evidence/ 材料。
配置或后端改动后，读取 /Users/gali/.pi/agent/references/fuyun-verification.md，按项目 AGENTS.md 的 fuyun-verify 配置执行定向验证。

## 页面克隆

动手前以源对象枚举搬运全集，逐项记录“对象 → 搬/改/不搬 → 依据”。覆盖菜单与按钮（含权限码）、表单与必填、校验与事件、列表与查询、导入导出模板、接口与数据表；改语义的对象核对源行为已替换。清单保存在任务结果或 evidence，报告引用即可。
