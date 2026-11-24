// 工作台 ↔ Pi 双端契约（contracts/workbench-contract.json）的扩展侧读取入口。
// 路径优先取工作台注入的 GALI_CONTRACT_PATH（绝对路径），兜底按本文件相对位置解析。
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const contractUrl = process.env.GALI_CONTRACT_PATH
	? pathToFileURL(process.env.GALI_CONTRACT_PATH)
	: new URL("../contracts/workbench-contract.json", import.meta.url);
const contract = JSON.parse(readFileSync(contractUrl, "utf-8"));

export const WORKBENCH_MODE_ENTRY = contract.session_entries.workbench_mode;
export const REVIEWER_RUN_ENTRY = contract.session_entries.reviewer_run;
export const FUYUN_PENDING_ENTRY = contract.session_entries.fuyun_pending;
export const WORKBENCH_MODE_NOTIFICATION = contract.notifications.mode_change;
export const WORK_MODE_ENV = contract.env.work_mode;
export const WORK_ITEM_ID_ENV = contract.env.work_item_id;
export const WORKBENCH_API_ENV = contract.env.workbench_api;
export const WORK_RUN_ID_ENV = contract.env.work_run_id;
export const REVIEWER_ENABLED_ENV = contract.env.reviewer_enabled;
export const KNOWLEDGE_ACTOR_ENV = contract.env.knowledge_actor;
export default contract;
