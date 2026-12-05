export const corePolicy = [
	"先核对需求、真实入口和保存路径，再实施最小改动。",
	"保留无关既有改动。仅在业务口径、授权、不可逆操作或无法自行查询的决定性信息缺失时提问。",
];

export const deliveryPolicy = [
	"以任务结果和工具返回的验证记录为事实源，交付时只提交本轮差量结论。",
	"正式交付调用 prepare_delivery 提交本轮差量结论。",
	"报告引用真实入口、行为变化、验证覆盖、成果文件和必要待办。",
];

export const conditionalPolicy = {
	backend: "核对真实触发入口和发布依赖，记录未就绪依赖与待验证范围。",
	fuyun: "平台配置通过受控工具写入并回读，配置副本和验证证据放入工作包。",
	clone: "实施页面或模块克隆前枚举源对象，逐项记录搬运、修改或不搬及依据。",
};

export const verificationPolicy = [
	"以原始需求和真实入口确定验收结果。先复现或缩小失败范围，再用同一输入和判断标准验证。",
	"结果按 passed、failed、pending 或 n/a 记录，并分别说明真实入口、输入、结果和未验证范围。",
].join("\n");

export const reviewMethod = [
	"独立核对原始需求、反馈、失败证据和本轮 diff。",
	"分别判断 Standards 与 Spec，并反查测试是否可能绕过真实依赖。实际失败、需求未实现或虚假通过属于阻断。",
].join("\n");
