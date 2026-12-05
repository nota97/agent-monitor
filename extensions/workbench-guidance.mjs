import { fileURLToPath } from "node:url";
import { conditionalPolicy, corePolicy, deliveryPolicy, reviewMethod, verificationPolicy } from "./workbench-policy.mjs";

export const conditionalPolicyPath = fileURLToPath(new URL("./workbench-policy.mjs", import.meta.url));
const mainPolicy = corePolicy.join("\n");
const deliveryRules = deliveryPolicy.join("\n");

function taskPolicies(context) {
	const selected = [];
	if (/fuyun|浮云|act_app_|\/eform\/|viewEngine|formEngine/i.test(context)) selected.push(`Fuyun\n${conditionalPolicy.fuyun}`);
	if (/接口|controller|(?:^|\s)api\b/i.test(context) && /新增|变更|调整|修改|修复/i.test(context)) selected.push(`后端接口\n${conditionalPolicy.backend}`);
	if (/定制|克隆|照搬|仿照|(?:页面|模块|表单|列表|菜单)[^，。\n]{0,8}复制|复制[^，。\n]{0,8}(?:页面|模块|表单|列表|菜单)/.test(context)) selected.push(`页面克隆\n${conditionalPolicy.clone}`);
	return selected;
}

export function buildWorkbenchGuidance({ mode, reviewerEnabled, subagent, itemId, packagePath, taskContext = "" }) {
	if (subagent) return "";
	const scopePolicy = `本会话由 Agent Workbench 托管，模式=${mode}，任务=${itemId || "未知"}。`;
	const modePolicy = mode === "investigate"
		? "【当前模式：探索排查】\n只读定位、复现和验证，禁止修改项目文件、数据库或 Fuyun 配置；取证输出保存到 /tmp。\n确需实施修改时，直接发起目标写操作，由门禁请求升级确认并初始化工作包，确认及初始化完成后再重试该操作。升级通过工作台门禁处理，无需用 ask_workbench 申请。\n本轮按只读结论归档，无需独立 Reviewer；升级后采用新模式的复核策略。"
		: mode === "delivery"
			? `【当前模式：正式交付】\n工作台已初始化工作包：${packagePath || "未分配（须由工作台完成初始化）"}。Fuyun 审计和证据写入其 evidence/。\n${deliveryRules}`
			: `【当前模式：普通变更】\n工作台负责 Git 基线和人工复核。Fuyun 审计和证据写入工作台指定工作包的 evidence/：${packagePath || "未分配"}。\n直接简述结果、验证与必要待办。`;
	const reviewPolicy = mode === "investigate" ? "" : reviewerEnabled
		? "【独立复核】\n完成适用的收尾准备后调用一次 reviewer。原始需求、反馈与复核规则由工作台自动提供，主 Agent 补充改动位置和证据索引。\n发现阻断并修复后，仅复核修复点，在 task 中声明“阻断问题已修复”；成功复核次数不设上限。失败或超时最多尝试两次，之后完成 Standards / Spec 自检，保留独立复核未完成状态继续收尾；已发现的阻断仍须修复。\n复核返回后由工作台回填结论并刷新报告，仅已完成的复核记为已复核。"
		: `【主 Agent 自检】\n本任务关闭独立 Reviewer。\n${reviewMethod}`;
	return [scopePolicy, mainPolicy, verificationPolicy, modePolicy, reviewPolicy, ...taskPolicies(taskContext)].filter(Boolean).join("\n\n");
}
