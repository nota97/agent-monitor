import assert from "node:assert/strict";
import test from "node:test";
import { parseFuyunDatasource } from "../extensions/fuyun-schema.mjs";

const attrs = () => [
	{ name: "url", value: "jdbc:postgresql://localhost:5432/business" },
	{ name: "username", value: "internal-test-user" },
	{ name: "password", value: "internal-test-secret" },
];
test("数据源属性完整而JDBC未带currentSchema时，接受连接并留待目录确认schema", () => {
	for (const config of [{ attributes: attrs() }, { attributesJson: JSON.stringify(attrs()) }]) {
		const parsed = parseFuyunDatasource(config);
		assert.equal(parsed.database, "business");
		assert.equal(parsed.currentSchema, undefined);
	}
});
test("连接错误分别报告属性、URL、用户名和密码问题，错误不含凭证", () => {
	for (const [config, code] of [
		[{ attributesJson: "{" }, "DS_ATTRIBUTES_INVALID"],
		[{ attributes: attrs().filter(a => a.name !== "url") }, "DS_URL_MISSING"],
		[{ attributes: attrs().filter(a => a.name !== "username") }, "DS_USERNAME_MISSING"],
		[{ attributes: attrs().filter(a => a.name !== "password") }, "DS_PASSWORD_MISSING"],
		[{ attributes: attrs().map(a => a.name === "url" ? { ...a, value: "jdbc:oracle:internal-test-secret" } : a) }, "DS_URL_UNSUPPORTED"],
	]) assert.throws(() => parseFuyunDatasource(config), e => e.code === code && !e.message.includes("internal-test-secret"));
});
