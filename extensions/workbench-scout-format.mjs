const RELEVANCE_LABEL = { direct: "直接", analogy: "类比" };

// 探查结果返回主代理的证据文本：逐条保留 direct/analogy 标记，类比页同样标在「建议回读」里
export function formatScoutEvidence(evidence, followupPaths = []) {
	const lines = [];
	if (evidence.length) {
		lines.push("证据页（[直接]=本任务对象的约定，[类比]=其他地区/对象的类比线索，默认不回读采用）：");
		for (const item of evidence) {
			const label = RELEVANCE_LABEL[item.relevance] ?? RELEVANCE_LABEL.direct;
			lines.push(`- [${label}] ${item.path}${item.section ? ` #${item.section}` : ""}：${item.point}`);
		}
	}
	if (followupPaths.length) {
		const analogyPaths = new Set(evidence.filter((item) => item.relevance === "analogy").map((item) => item.path));
		lines.push(`建议回读：${followupPaths.map((path) => (analogyPaths.has(path) ? `${path}（类比）` : path)).join("、")}`);
	}
	return lines;
}
