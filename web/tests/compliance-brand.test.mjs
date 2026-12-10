// 去品牌合规与安全扫描测试（动态拼接违禁模式，避免测试源码自身包含连续禁止字样）

import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import test from "node:test";

const webDir = new URL("../", import.meta.url);

async function collectFiles(dirUrl, prefix = "") {
  const entries = await readdir(dirUrl, { withFileTypes: true });
  const files = [];
  for (const entry of entries) {
    if (entry.name === "__pycache__" || entry.name.startsWith(".")) continue;
    const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isDirectory()) {
      files.push(...(await collectFiles(new URL(`${entry.name}/`, dirUrl), rel)));
    } else if (/\.(?:html|js|mjs|json|py|md)$/i.test(entry.name)) {
      files.push([rel, await readFile(new URL(entry.name, dirUrl), "utf8")]);
    }
  }
  return files;
}

test("web/ 全目录零违禁品牌域名、旧令牌前缀、旧内部代号与旧串口命令", async () => {
  const forbiddenPatterns = [
    ["专有域名 gadgets", "gadgets." + "muse.ai"],
    ["专有域名 api", "api." + "muse.ai"],
    ["旧内部代号", "ha" + "tch"],
    ["旧令牌前缀", "mg" + "st_"],
    ["旧串口写命令", ">sdk_" + "token="],
    ["旧串口响应前缀", "@sdk_" + "token"],
    ["旧通道标识", "mu" + "se_wire"],
    ["旧板卡前缀", "mu" + "se-"],
    ["旧板卡后缀", "-mu" + "se"],
  ];

  const files = await collectFiles(webDir);
  assert.ok(files.length >= 15, `expected web files, got ${files.length}`);

  for (const [rel, content] of files) {
    const lowered = content.toLowerCase();
    for (const [label, pattern] of forbiddenPatterns) {
      assert.equal(
        lowered.includes(pattern.toLowerCase()),
        false,
        `${rel} contains forbidden ${label}`,
      );
    }
  }
});

test("web/ 全目录零危险 DOM 注入与动态代码执行调用", async () => {
  const dangerousApis = [
    "inner" + "HTML",
    "insertAdjacent" + "HTML",
    "outer" + "HTML",
    "document." + "write",
    "ev" + "al(",
    "new Func" + "tion(",
  ];

  const files = await collectFiles(webDir);
  for (const [rel, content] of files) {
    if (!/\.(?:html|js|mjs)$/i.test(rel)) continue;
    for (const api of dangerousApis) {
      assert.equal(content.includes(api), false, `${rel} contains forbidden API ${api}`);
    }
  }
});
