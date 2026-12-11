// 日志全量脱敏、指纹计算、版本比对与烧录中止差异化提示单元测试

import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";

const {
  sha256Hex,
  fingerprint,
  redactText,
  parseVersionLine,
  versionsMatch,
  stopMessage,
  createSessionLog,
  logFileName,
} = await import(new URL("../flasher-core.js", import.meta.url));

const { render, setLanguage } = await import(new URL("../i18n.js", import.meta.url));

const expectedFp = (secret) => {
  const bytes = Buffer.from(secret, "utf8");
  const hex = createHash("sha256").update(bytes).digest("hex").slice(0, 8);
  return `${bytes.length} chars, sha256 ${hex}`;
};

test("sha256Hex 与 fingerprint 输出与标准 SHA-256 精确一致", () => {
  assert.equal(fingerprint(""), "none");
  assert.equal(fingerprint(null), "none");
  const sample = "bbsdk_example_token_01";
  assert.equal(fingerprint(sample), expectedFp(sample));
  assert.equal(
    sha256Hex(new TextEncoder().encode("abc")),
    createHash("sha256").update("abc").digest("hex"),
  );
});

test("redactText 脱敏全系列 BotBod 令牌、Bearer、控制台凭据与 JSON 敏感键，零明文残留", () => {
  const secrets = [
    "bbsdk_alpha_secret_token_99",
    "bbrt_refresh_secret_value_88",
    "bbdt_device_access_value_77",
    "bbvm_session_node_value_66",
    "super_secret_wifi_pass 1234",
    "webhook_hmac_key_value_55",
  ];

  const raw = [
    `token=${secrets[0]}`,
    `>botbod_token=${secrets[0]}`,
    `>device_token=${secrets[2]}`,
    `>wifi.pass=${secrets[4]}`,
    `Authorization: Bearer ${secrets[1]}`,
    JSON.stringify({
      sdk_token: secrets[0],
      refresh_token: secrets[1],
      device_token: secrets[2],
      vm_auth_token: secrets[3],
      webhook_secret: secrets[5],
      hub_token: "hub_tok_secret_1122",
      api_key: "ak_secret_3344",
      password: "pwd_secret_5566",
    }),
    '{"access_token": "unclosed_line_secret_7788',
  ].join("\n");

  const masked = redactText(raw);
  for (const s of [...secrets, "hub_tok_secret_1122", "ak_secret_3344", "pwd_secret_5566", "unclosed_line_secret_7788"]) {
    assert.equal(masked.includes(s), false, `plain secret leaked: ${s}`);
    assert.equal(masked.includes(`<redacted: ${expectedFp(s)}>`), true, `missing fingerprint for ${s}`);
  }
});

test("parseVersionLine 与 versionsMatch 精确校验写后版本号", () => {
  assert.deepEqual(parseVersionLine("\x1b[32m@version 1.2.3+gabcdef1\x1b[0m"), {
    version: "1.2.3+gabcdef1",
    source: "answer",
  });
  assert.deepEqual(parseVersionLine("I (10) link.app:   Version:  1.2.3"), {
    version: "1.2.3",
    source: "boot",
  });
  assert.equal(parseVersionLine("I (10) link.app:   Version:  ?"), null);

  assert.equal(versionsMatch("1.2.3", "1.2.3"), true);
  assert.equal(versionsMatch("1.2.3+gabcdef1", "1.2.3+gabcdef1234"), true);
  assert.equal(versionsMatch("1.2.3+abcdef1", "1.2.3+gabcdef1234"), true);
  assert.equal(versionsMatch("1.2.3", "1.2.4"), false);
  assert.equal(versionsMatch("1.2.3+gabcdef1", "1.2.3+gabcdef1.dirty"), false);
  assert.equal(versionsMatch("1.2.3", null), false);
});

test("stopMessage 覆盖写前取消、写前失败、已擦未写与部分写入四类差异化提示", () => {
  setLanguage("zh-CN");
  try {
    assert.equal(render(stopMessage({ cancelled: true, oldVersion: "0.9.0" })).includes("0.9.0"), true);
    assert.equal(render(stopMessage({ cancelled: true, oldVersion: null })), "未写入任何内容，设备仍运行原有固件。");
    assert.equal(render(stopMessage({ erased: false, writeStarted: false, oldVersion: "0.9.0" })).includes("0.9.0"), true);
    assert.equal(render(stopMessage({ erased: true, writeStarted: false })), "烧录在擦除 Flash 后、写入新固件前中止：设备当前无法启动，请保持连接并重新烧录。");
    assert.equal(render(stopMessage({ erased: true, writeStarted: true })), "烧录在写入中途被中断：新固件仅部分写入，设备可能无法正常启动，请勿断开并立即重新烧录。");
  } finally {
    setLanguage("en");
  }
});

test("createSessionLog 自动脱敏与自主日志文件名规范", () => {
  const fixedDate = new Date("2026-12-03T08:09:10");
  assert.equal(
    logFileName("botbod-waveshare-s3-175c", fixedDate),
    "botbod-web-flasher-botbod-waveshare-s3-175c-20261203-080910.txt",
  );
  assert.equal(
    logFileName("botbod-sensecap-watcher", fixedDate),
    "botbod-web-flasher-botbod-sensecap-watcher-20261203-080910.txt",
  );
  assert.equal(
    logFileName("bad/board name", fixedDate),
    "botbod-web-flasher-bad_board_name-20261203-080910.txt",
  );

  const log = createSessionLog({ now: () => fixedDate, maxLines: 4 });
  log.add("token", "sent >botbod_token=bbsdk_secret_token_alpha");
  log.add("line", "2");
  log.add("line", "3");
  log.add("line", "4");
  log.add("line", "5");

  const output = log.text();
  assert.equal(output.includes("bbsdk_secret_token_alpha"), false);
  assert.equal(output.includes("<redacted:"), true);
  assert.equal(output.includes("1 lines from the middle of the session dropped"), true);
});

test("redactText 彻底脱敏转义 JSON、下划线粘连令牌、URL 查询参数与账密、非空白前置命令、短 Bearer 与跨行 JSON", () => {
  const edgeSecrets = [
    "embedded_secret_value_12345",
    "bbsdk_hidden_token_12345",
    "bbrt_hidden_refresh_67890",
    "query_secret_98765",
    "ak_secret_54321",
    "frag_secret_11223",
    "superpass123",
    "onlypass456",
    "console_secret_999",
    "arg_secret_888",
    "part_one_secret\npart_two_secret",
    "abc1234",
    "q9x",
  ];

  const raw = [
    'body="{\\"api_key\\":\\"embedded_secret_value_12345\\"}"',
    "prefix_bbsdk_hidden_token_12345",
    "tag_bbrt_hidden_refresh_67890",
    "GET https://hub.botbod.invalid/cb?token=query_secret_98765&api_key=ak_secret_54321#access_token=frag_secret_11223",
    ">botbod_hub=https://admin:superpass123@hub.invalid",
    "http://:onlypass456@hub.invalid/register",
    'send("device_token=console_secret_999",ok)',
    "set(botbod_token=arg_secret_888,1)",
    '{"password": "part_one_secret\npart_two_secret"}',
    "Authorization: Bearer abc1234",
    "Authorization: Bearer q9x",
  ].join("\n");

  const masked = redactText(raw);
  for (const s of [...edgeSecrets, "part_one_secret", "part_two_secret"]) {
    assert.equal(masked.includes(s), false, `plain edge secret leaked: ${s}`);
  }
  assert.equal(masked.includes("admin:<redacted:"), true);
  assert.equal(masked.includes("send(\"device_token=<redacted:"), true);
  assert.equal(masked.includes("\",ok)"), true);
  assert.equal(masked.includes(`<redacted: ${expectedFp("part_one_secret\npart_two_secret")}>`), true);
  assert.equal(masked.includes(`<redacted: ${expectedFp("abc1234")}>`), true);
  assert.equal(redactText("Authorization: Bearer z"), `Authorization: Bearer <redacted: ${expectedFp("z")}>`);

  // 压测 10 万字符未闭合引号与反斜杠串，确保线性耗时无回溯爆炸
  const start = performance.now();
  const huge = '{"api_key": "' + "a".repeat(100000);
  const hugeEscaped = 'body="{\\"api_key\\":\\"' + "\\\\".repeat(100000);
  assert.equal(redactText(huge).includes("aaaa"), false);
  assert.equal(redactText(hugeEscaped).includes("\\\\\\\\"), false);
  assert.ok(performance.now() - start < 1000, "redactText took too long on huge unclosed string");
});

test("createSessionLog 跨行拆包上下文脱敏并按来源隔离缓冲", () => {
  const fixedDate = new Date("2026-12-03T08:09:10");
  const log = createSessionLog({ now: () => fixedDate });

  // 模拟串口按行拆包接收未闭合 JSON 敏感键与后续行
  log.add("gadget", '{"wifi_password": "line1_secret_');
  log.add("page", "normal_ui_event_unmasked");
  log.add("gadget", "middle_secret_");
  log.add("gadget", 'line2_secret_tail", "api_key": "inline_second_secret"}');
  log.add("gadget", "safe_after_close");

  const out = log.text();
  for (const leaked of ["line1_secret_", "middle_secret_", "line2_secret_tail", "inline_second_secret"]) {
    assert.equal(out.includes(leaked), false, `split-line secret leaked: ${leaked}`);
  }
  assert.equal(out.includes("[page] normal_ui_event_unmasked"), true);
  assert.equal(out.includes("[gadget] safe_after_close"), true);
});

test("redactText 彻底脱敏双层转义 JSON 嵌套引号、WebSocket 账密、转义控制台参数、尖括号参数与伪造脱敏包裹", () => {
  // 1. 双层 JSON.stringify 嵌套含引号与反斜杠敏感值（9 类典型载荷）
  for (const innerVal of [
    "simple",
    'val"hidden',
    "val\\",
    'val\\"hidden',
    "val\\\\",
    'val\\\\"hidden',
    'line1\nline2"hidden',
    'a"b\\c"d\\\\e\\"f',
    '""""',
  ]) {
    const raw = JSON.stringify({ body: JSON.stringify({ api_key: innerVal, msg: "safe_ok" }) });
    const out = redactText(raw);
    assert.equal(out.includes("hidden"), false, `double-escaped leak for ${JSON.stringify(innerVal)}: ${out}`);
    assert.equal(out.includes("line1"), false, `double-escaped multiline leak: ${out}`);
    assert.equal(out.includes("simple"), false, `double-escaped simple leak: ${out}`);
    assert.equal(out.includes('\\"msg\\":\\"safe_ok\\"'), true, `non-secret sibling corrupted: ${out}`);
  }

  // 外层转义单引号对称分支
  const sqDouble = "body='{\\'api_key\\':\\'val\\\\\\'hidden\\',\\'msg\\':\\'safe_ok\\'}'";
  const sqOut = redactText(sqDouble);
  assert.equal(sqOut.includes("hidden"), false, `single-quote double-escaped leak: ${sqOut}`);
  assert.equal(sqOut.includes("\\'msg\\':\\'safe_ok\\'"), true);

  // 10 万字符双重转义反斜杠与引号压测，验证线性匹配无回溯爆炸
  const start = performance.now();
  const hugeDouble = JSON.stringify({ body: JSON.stringify({ api_key: '\\"'.repeat(25000) + "tail_secret" }) });
  const hugeOut = redactText(hugeDouble);
  assert.equal(hugeOut.includes("tail_secret"), false);
  assert.ok(performance.now() - start < 1000, "double-escaped JSON redaction took too long");

  // 2. WebSocket 协议内嵌账密（ws:// 与 wss://）
  const wsOut = redactText(">botbod_hub=wss://admin:ws_superpass123@hub.invalid/v1/bbp-lite");
  assert.equal(wsOut.includes("ws_superpass123"), false);
  assert.equal(wsOut, `>botbod_hub=wss://admin:<redacted: ${expectedFp("ws_superpass123")}>@hub.invalid/v1/bbp-lite`);
  const wsPlainOut = redactText("ws://dev:ws_plainpass@127.0.0.1:8080");
  assert.equal(wsPlainOut.includes("ws_plainpass"), false);

  // 3. CONSOLE_SET 转义引号参数与 QUERY_SECRET 尖括号值
  const consoleEsc = redactText('send("device_token=\\"console_secret_999\\"",ok)');
  assert.equal(consoleEsc.includes("console_secret_999"), false);
  assert.equal(consoleEsc, `send("device_token=\\"<redacted: ${expectedFp("console_secret_999")}>\\"",ok)`);

  const angleQuery = redactText("https://hub.invalid/cb?token=<query_secret_999>&ok=1");
  assert.equal(angleQuery.includes("query_secret_999"), false);
  assert.equal(angleQuery, `https://hub.invalid/cb?token=<redacted: ${expectedFp("query_secret_999")}>&ok=1`);

  // 4. 收紧幂等跳过：合法指纹保持幂等，伪造 <redacted: ...> 包裹必须全量脱敏
  const legitimate = redactText('{"password": "real_secret_value"}');
  assert.equal(redactText(legitimate), legitimate);
  const forgedJson = redactText('{"password": "<redacted: fake> leaked_real_password <redacted: x>"}');
  assert.equal(forgedJson.includes("leaked_real_password"), false);
  const forgedQuery = redactText("https://hub.invalid/cb?token=<redacted:fake>leaked_query_pw&ok=1");
  assert.equal(forgedQuery.includes("leaked_query_pw"), false);
  const forgedSet = redactText('set(token="<redacted: fake> leaked_set_pw")');
  assert.equal(forgedSet.includes("leaked_set_pw"), false);
});

test("redactText 精确识别认证 Bearer 凭据且不误伤普通英文日志语句", () => {
  // 正例：明确认证头/键值上下文与具凭据特征的大写 Bearer
  for (const [input, secret] of [
    ["Authorization: Bearer z", "z"],
    ["Authorization: Bearer abc1234", "abc1234"],
    ["bearer: sec1", "sec1"],
    ["Bearer TokenXYZ", "TokenXYZ"],
    ["Bearer abcdefghijkl", "abcdefghijkl"],
  ]) {
    const out = redactText(input);
    const expected = input.slice(0, input.length - secret.length) + `<redacted: ${expectedFp(secret)}>`;
    assert.equal(out, expected, `expected Bearer redaction for ${input}`);
  }

  // 合法脱敏后的 Authorization 头不再重复脱敏
  const maskedAuth = redactText("Authorization: Bearer sec1234");
  assert.equal(redactText(maskedAuth), maskedAuth);

  // 反例：普通英文日志语句不被误脱敏
  for (const prose of [
    "The bearer token check passed without errors.",
    "The bearer of the device should keep it flat.",
    "Bearer of bad news arrived early.",
    "Bearer token check passed.",
  ]) {
    assert.equal(redactText(prose), prose, `false positive redaction on prose: ${prose}`);
  }
});

test("createSessionLog 在首行尾与续行尾遇到孤立悬空反斜杠时不丢失跨行脱敏状态", () => {
  const fixedDate = new Date("2026-12-03T08:09:10");

  // 漏洞 A：首行结尾为未配对反斜杠
  const logA = createSessionLog({ now: () => fixedDate });
  logA.add("uart", '{"password": "part1_secret\\');
  logA.add("uart", 'n_part2_secret"}');
  logA.add("uart", "safe_after_a");
  const outA = logA.text();
  assert.equal(outA.includes("part1_secret"), false);
  assert.equal(outA.includes("n_part2_secret"), false);
  assert.equal(outA.includes("[uart] safe_after_a"), true);

  // 漏洞 B：三行拆包，第二行结尾孤立反斜杠转义第三行开头引号
  const logB = createSessionLog({ now: () => fixedDate });
  logB.add("uart", '{"password": "abc_sec');
  logB.add("uart", "def_sec\\");
  logB.add("uart", '"still_secret_after_escaped_quote"}');
  logB.add("uart", "safe_after_b");
  const outB = logB.text();
  for (const leaked of ["abc_sec", "def_sec", "still_secret_after_escaped_quote"]) {
    assert.equal(outB.includes(leaked), false, `split-line dangling backslash leaked: ${leaked}`);
  }
  assert.equal(outB.includes("[uart] safe_after_b"), true);

  // 偶数个反斜杠结尾不误吞下一行闭合引号
  const logEven = createSessionLog({ now: () => fixedDate });
  logEven.add("uart", '{"password": "even_sec\\\\');
  logEven.add("uart", '"}');
  logEven.add("uart", "normal_line_after_even");
  const outEven = logEven.text();
  assert.equal(outEven.includes("even_sec"), false);
  assert.equal(outEven.includes("[uart] normal_line_after_even"), true);
});

test("createSessionLog 连续多行悬空反斜杠与外层转义跨行遇 \\\\\" / \\\\' 绝不泄露明文", () => {
  const fixedDate = new Date("2026-12-03T08:09:10");

  // 1. 跨行奇数反斜杠累计（1 + 2 = 3 个反斜杠）转义第三行开头引号
  const log12 = createSessionLog({ now: () => fixedDate });
  log12.add("uart", '{"password": "abc\\');
  log12.add("uart", "\\\\");
  log12.add("uart", '"still_secret_2a"}');
  log12.add("uart", "safe_after_12");
  const out12 = log12.text();
  assert.equal(out12.includes("still_secret_2a"), false);
  assert.equal(out12.includes("[uart] safe_after_12"), true);

  // 2. 跨行偶数反斜杠累计（1 + 1 = 2 个反斜杠）在第三行开头正常闭合而不吞并后续明文日志
  const log11 = createSessionLog({ now: () => fixedDate });
  log11.add("uart", '{"password": "abc\\');
  log11.add("uart", "\\");
  log11.add("uart", '"} public_after_11');
  const out11 = log11.text();
  assert.equal(out11.includes("abc"), false);
  assert.equal(out11.includes('"} public_after_11'), true);

  // 3. 连续两行尾悬空反斜杠（1 + 文本 + 1）
  const logMid = createSessionLog({ now: () => fixedDate });
  logMid.add("uart", '{"password": "abc\\');
  logMid.add("uart", "n_mid\\");
  logMid.add("uart", '"still_secret_2b"}');
  logMid.add("uart", "safe_after_mid");
  const outMid = logMid.text();
  for (const leaked of ["abc", "n_mid", "still_secret_2b"]) {
    assert.equal(outMid.includes(leaked), false, `leaked: ${leaked}`);
  }
  assert.equal(outMid.includes("[uart] safe_after_mid"), true);

  // 4. 外层转义跨行场景 A：首行尾 2 个反斜杠 + 续行普通双引号
  const logEscA = createSessionLog({ now: () => fixedDate });
  logEscA.add("uart", 'body="{\\"api_key\\":\\"part1\\\\');
  logEscA.add("uart", '"secret_after_two_backslashes\\"}"');
  logEscA.add("uart", "safe_after_esc_a");
  const outEscA = logEscA.text();
  assert.equal(outEscA.includes("part1"), false);
  assert.equal(outEscA.includes("secret_after_two_backslashes"), false);
  assert.equal(outEscA.includes('\\"}"'), true);
  assert.equal(outEscA.includes("[uart] safe_after_esc_a"), true);

  // 5. 外层转义跨行场景 B：首行尾 1 个反斜杠 + 续行 \"
  const logEscB = createSessionLog({ now: () => fixedDate });
  logEscB.add("uart", 'body="{\\"api_key\\":\\"part1\\');
  logEscB.add("uart", '\\"secret_after_1plus1_backslashes\\"}"');
  const outEscB = logEscB.text();
  assert.equal(outEscB.includes("part1"), false);
  assert.equal(outEscB.includes("secret_after_1plus1_backslashes"), false);
  assert.equal(outEscB.includes('\\"}"'), true);

  // 6. 外层转义单引号对称分支：首行尾 2 个反斜杠 + 续行单引号
  const logEscSq = createSessionLog({ now: () => fixedDate });
  logEscSq.add("uart", "body='{\\'api_key\\':\\'part1\\\\");
  logEscSq.add("uart", "'secret_after_sq_two_bs\\'}'");
  const outEscSq = logEscSq.text();
  assert.equal(outEscSq.includes("part1"), false);
  assert.equal(outEscSq.includes("secret_after_sq_two_bs"), false);
  assert.equal(outEscSq.includes("\\'}'"), true);

  // 7. 外层转义三行累计（1 + 2 + 1 = 4 个反斜杠 + 裸引号）
  const logEsc4 = createSessionLog({ now: () => fixedDate });
  logEsc4.add("uart", 'body="{\\"api_key\\":\\"part1\\');
  logEsc4.add("uart", "\\\\");
  logEsc4.add("uart", '\\"secret_1plus2plus1\\"}"');
  const outEsc4 = logEsc4.text();
  assert.equal(outEsc4.includes("part1"), false);
  assert.equal(outEsc4.includes("secret_1plus2plus1"), false);
  assert.equal(outEsc4.includes('\\"}"'), true);

  // 8. 外层转义 5 个反斜杠 + 引号（2 + 3 = 4 + 1）准确闭合
  const logEsc5 = createSessionLog({ now: () => fixedDate });
  logEsc5.add("uart", 'body="{\\"api_key\\":\\"part1\\\\');
  logEsc5.add("uart", '\\\\\\"}" safe_tail');
  const outEsc5 = logEsc5.text();
  assert.equal(outEsc5.includes("part1"), false);
  assert.equal(outEsc5.includes('\\"}" safe_tail'), true);
});

test("redactText 彻底脱敏控制台转义引号、带空格伪造 <redacted: fake> 后缀与引号包裹 Bearer 凭据", () => {
  // 1. 控制台单层转义引号（双引号与单引号对称）
  const escDq = redactText('send(device_token="pass\\"hidden_secret", ok)');
  assert.equal(escDq.includes("hidden_secret"), false);
  assert.equal(escDq, `send(device_token="<redacted: ${expectedFp('pass\\"hidden_secret')}>", ok)`);
  assert.equal(redactText(escDq), escDq);

  const escSq = redactText("send(device_token='pass\\'hidden_secret', ok)");
  assert.equal(escSq.includes("hidden_secret"), false);
  assert.equal(escSq, `send(device_token='<redacted: ${expectedFp("pass\\'hidden_secret")}>', ok)`);
  assert.equal(redactText(escSq), escSq);

  // 2. 带空格伪造 <redacted: fake> 后缀在四条规则下均全量脱敏
  for (const [input, leaked] of [
    ["https://hub.invalid/cb?token=<redacted: fake>leaked_query_pw&ok=1", "leaked_query_pw"],
    ["set(token=<redacted: fake>leaked_set_pw,ok)", "leaked_set_pw"],
    ['send("device_token=<redacted: fake>leaked_pw",ok)', "leaked_pw"],
    ["Authorization: Bearer <redacted: fake>leaked_bearer_tok", "leaked_bearer_tok"],
    ["Authorization: Bearer <redacted: fake><x>leaked_multi_angle", "leaked_multi_angle"],
    ["Bearer <redacted: fake>leaked_standalone", "leaked_standalone"],
  ]) {
    const out = redactText(input);
    assert.equal(out.includes(leaked), false, `forged redacted prefix leaked ${leaked}: ${out}`);
    assert.equal(out.includes("fake"), false, `forged fake tag leaked: ${out}`);
    assert.equal(redactText(out), out, `not idempotent after redaction: ${out}`);
  }

  // 3. 单双引号及转义引号包裹的 Bearer 凭据全量脱敏且保持幂等
  for (const [input, secret] of [
    ['Authorization: Bearer "secret_quoted_123"', "secret_quoted_123"],
    ["Authorization: Bearer 'secret_sq_123'", "secret_sq_123"],
    ['Authorization: Bearer "my_secret_tok"', "my_secret_tok"],
    ['Bearer "MySecretToken123"', "MySecretToken123"],
    ['bearer="secret_eq_123"', "secret_eq_123"],
    ['send("Authorization: Bearer \\"secret_esc_bearer\\"", ok)', "secret_esc_bearer"],
  ]) {
    const out = redactText(input);
    assert.equal(out.includes(secret), false, `quoted bearer leaked ${secret}: ${out}`);
    assert.equal(out.includes(`<redacted: ${expectedFp(secret)}>`), true, `missing fingerprint for ${input}: ${out}`);
    assert.equal(redactText(out), out, `quoted bearer not idempotent: ${out}`);
  }

  // 4. 常规 10 万字符线性压测（含转义引号、伪造尖括号与双层转义）
  const start = performance.now();
  const hugeEsc = 'send(device_token="' + '\\"'.repeat(50000) + 'tail_secret", ok)';
  const hugeBearer = 'Authorization: Bearer "' + '\\"'.repeat(50000) + 'tail_bearer"';
  const hugeQuery = "https://hub.invalid/cb?token=<redacted:" + " ".repeat(50000) + ">tail_query&ok=1";
  const hugeUnclosed = "https://hub.invalid/cb?token=<" + "a".repeat(100000) + "&ok=1";
  assert.equal(redactText(hugeEsc).includes("tail_secret"), false);
  assert.equal(redactText(hugeBearer).includes("tail_bearer"), false);
  assert.equal(redactText(hugeQuery).includes("tail_query"), false);
  assert.equal(redactText(hugeUnclosed).includes("aaaa"), false);
  assert.ok(performance.now() - start < 1000, "linear regex stress test exceeded budget");
});

test("redactText 彻底脱敏嵌套尖括号、含特殊符号伪造标签及双层转义非敏感键引号凭据，并保持合法指纹幂等", () => {
  // 1. <<...>>、<>...、>... 与嵌套双层伪造前缀在四条规则下全量脱敏且保持幂等
  for (const [input, leakedList] of [
    ["https://hub.invalid/cb?token=<<leaked_lt2&ok=1", ["leaked_lt2"]],
    ["https://hub.invalid/cb?token=<>leaked_ltgt&ok=1", ["leaked_ltgt"]],
    ["https://hub.invalid/cb?token=>leaked_gt&ok=1", ["leaked_gt"]],
    ["https://hub.invalid/cb?token=<<my_super_secret>>&ok=1", ["my_super_secret"]],
    ["https://hub.invalid/cb?token=<<a>>leaked_q&ok=1", ["leaked_q"]],
    ["set(password=<<leaked_set_lt2, 1)", ["leaked_set_lt2"]],
    ["set(token=<<my_super_secret>>, ok)", ["my_super_secret"]],
    ["set(token=<<a>>leaked_set, ok)", ["leaked_set"]],
    ["Authorization: Bearer <<leaked_bearer_lt2", ["leaked_bearer_lt2"]],
    ["Authorization: Bearer <>leaked_bearer_ltgt", ["leaked_bearer_ltgt"]],
    ["Authorization: Bearer <<my_super_secret>>", ["my_super_secret"]],
    ["Bearer <<MySecretToken>>", ["MySecretToken"]],
    ["Bearer <<a>>leaked_sb", ["leaked_sb"]],
    ["Authorization: Bearer <<redacted: fake>>leaked_secret", ["fake", "leaked_secret"]],
    ["Authorization: Bearer <<<redacted: fake>>>leaked_3lt", ["fake", "leaked_3lt"]],
    ["Authorization: Bearer <redacted: <fake>>leaked_inner_lt", ["fake", "leaked_inner_lt"]],
  ]) {
    const out = redactText(input);
    for (const leaked of leakedList) {
      assert.equal(out.includes(leaked), false, `nested/angle secret leaked ${leaked} for ${input}: ${out}`);
    }
    assert.equal(redactText(out), out, `not idempotent for ${input}: ${out}`);
  }

  // 2. 伪造 <redacted: ...> 内含 ; # () " \ 与空格组合时绝不提前截断
  for (const [input, leaked] of [
    ["Authorization: Bearer <redacted: fake;x>leaked_bearer_semi", "leaked_bearer_semi"],
    ["Authorization: Bearer <redacted: fake#1>leaked_bearer_hash", "leaked_bearer_hash"],
    ["Authorization: Bearer <redacted: fake(1)>leaked_bearer_paren", "leaked_bearer_paren"],
    ['Authorization: Bearer <redacted: "fake">leaked_bearer_quote', "leaked_bearer_quote"],
    ["Authorization: Bearer <redacted: fake\\1>leaked_bearer_bs", "leaked_bearer_bs"],
    ["Bearer <redacted: fake;x>leaked_sb_semi", "leaked_sb_semi"],
    ["set(token=<redacted: fake#1>leaked_set_hash, ok)", "leaked_set_hash"],
    ["set(token=<redacted: fake;1>leaked_set_semi, ok)", "leaked_set_semi"],
    ['https://hub.invalid/cb?token=<redacted: fake"1>leaked_query_q&ok=1', "leaked_query_q"],
    ["https://hub.invalid/cb?token=<redacted: fake\\1>leaked_query_bs&ok=1", "leaked_query_bs"],
  ]) {
    const out = redactText(input);
    assert.equal(out.includes(leaked), false, `forged special-char tag leaked ${leaked}: ${out}`);
    assert.equal(out.includes("fake"), false, `forged tag content leaked for ${input}: ${out}`);
    assert.equal(redactText(out), out, `not idempotent for forged tag ${input}: ${out}`);
  }

  // 3. 合法指纹接空格正常日志保持 100% 幂等；接非分隔符后缀必须连同整个值脱敏
  for (const safeLine of [
    "Authorization: Bearer <redacted: 10 chars, sha256 01234567> failed with 401",
    "Bearer <redacted: 10 chars, sha256 01234567> failed with 401",
    "https://hub.invalid/cb?token=<redacted: 10 chars, sha256 01234567>&ok=1",
    "set(token=<redacted: 10 chars, sha256 01234567>, ok)",
    "https://hub.invalid/cb?token=<redacted: none>&ok=1",
  ]) {
    assert.equal(redactText(safeLine), safeLine, `legitimate redacted line modified: ${safeLine}`);
  }
  const suffixAuth = redactText("Authorization: Bearer <redacted: 10 chars, sha256 01234567>leaked_suffix");
  assert.equal(suffixAuth.includes("leaked_suffix"), false);
  assert.equal(redactText(suffixAuth), suffixAuth);

  // 4. 双层转义非敏感键内嵌套带引号的 Bearer 与控制台赋值全量脱敏且不破坏外层结构
  for (const [input, secret, preserved] of [
    [
      JSON.stringify({ outer: JSON.stringify({ msg: 'Authorization: Bearer "sec_2x_bearer"', safe: "ok" }) }),
      "sec_2x_bearer",
      '\\"safe\\":\\"ok\\"',
    ],
    [
      JSON.stringify({ outer: JSON.stringify({ msg: 'Bearer "sec_2x_standalone"', safe: "ok" }) }),
      "sec_2x_standalone",
      '\\"safe\\":\\"ok\\"',
    ],
    [
      JSON.stringify({ outer: JSON.stringify({ msg: 'send(device_token="sec_2x_set", ok)' }) }),
      "sec_2x_set",
      ", ok)",
    ],
    [
      "outer='{\\'msg\\':\\'Authorization: Bearer \\\\\\'sec_2x_sq\\\\\\'\\',\\'safe\\':\\'ok\\'}'",
      "sec_2x_sq",
      "\\'safe\\':\\'ok\\'",
    ],
    [
      "outer='{\\'msg\\':\\'send(device_token=\\\\\\'sec_2x_set_sq\\\\\\', ok)\\'}'",
      "sec_2x_set_sq",
      ", ok)",
    ],
    [
      JSON.stringify({ outer: JSON.stringify({ msg: 'Authorization: Bearer "sec\\"inner\\\\tail"', safe: "ok" }) }),
      "inner",
      '\\"safe\\":\\"ok\\"',
    ],
  ]) {
    const out = redactText(input);
    assert.equal(out.includes(secret), false, `double-escaped nested secret leaked ${secret}: ${out}`);
    assert.equal(out.includes(preserved), true, `preserved sibling corrupted for ${input}: ${out}`);
    assert.equal(redactText(out), out, `double-escaped redaction not idempotent: ${out}`);
  }
  assert.equal(
    redactText(JSON.stringify({ outer: JSON.stringify({ msg: 'Authorization: Bearer "sec_2x_bearer"' }) })).includes(
      `<redacted: ${expectedFp("sec_2x_bearer")}>`,
    ),
    true,
  );
  assert.equal(
    redactText(JSON.stringify({ outer: JSON.stringify({ msg: 'send(device_token="sec_2x_set", ok)' }) })).includes(
      `<redacted: ${expectedFp("sec_2x_set")}>`,
    ),
    true,
  );

  // 5. 10 万字符嵌套尖括号与双层转义线性耗时压测
  const start = performance.now();
  const hugeNestedForged =
    "Authorization: Bearer " + "<".repeat(50000) + "redacted: fake" + ">".repeat(50000) + "tail_secret";
  const hugeNestedPlain =
    "https://hub.invalid/cb?token=" + "<".repeat(50000) + ">".repeat(50000) + "tail_plain&ok=1";
  const huge2xBearer = JSON.stringify({
    outer: JSON.stringify({ msg: 'Authorization: Bearer "' + '\\"'.repeat(25000) + 'tail_2x_bearer"' }),
  });
  const huge2xSet = JSON.stringify({
    outer: JSON.stringify({ msg: 'send(device_token="' + '\\"'.repeat(25000) + 'tail_2x_set", ok)' }),
  });
  assert.equal(redactText(hugeNestedForged).includes("tail_secret"), false);
  assert.equal(redactText(hugeNestedForged).includes("fake"), false);
  assert.equal(redactText(hugeNestedPlain).includes("tail_plain"), false);
  assert.equal(redactText(huge2xBearer).includes("tail_2x_bearer"), false);
  assert.equal(redactText(huge2xSet).includes("tail_2x_set"), false);
  assert.ok(performance.now() - start < 1000, "nested angle and 2x escaped stress test exceeded budget");
});

test("redactText 彻底封堵未闭合 <redacted:、通用单层/嵌套尖括号含特殊符与空格、Bearer >...，并防跨参数误吞", () => {
  // 1. 评审员 5 第 5 节全部 17 项载荷与挑战员 5 第 6 节全部 14 项载荷（含幂等性及结构保留验证）
  const unclosedAndAngleCases = [
    ["Authorization: Bearer <redacted: fake leaked_no_gt", ["leaked_no_gt", "fake"], null],
    ["Bearer <redacted: fake leaked_no_gt", ["leaked_no_gt", "fake"], null],
    ["set(token=<redacted: fake leaked_no_gt, ok)", ["leaked_no_gt", "fake"], ", ok)"],
    ["https://hub.invalid/cb?token=<redacted: fake%20x&ok=1", ["fake%20x"], "&ok=1"],
    ["https://hub.invalid/cb?token=<redacted: fake leaked_q_nospace&ok=1", ["leaked_q_nospace", "fake"], "&ok=1"],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567", ["01234567"], null],
    ["Authorization: Bearer <<redacted: fake leaked_no_gt", ["leaked_no_gt", "fake"], null],
    ["Authorization: Bearer <a,b>leaked_comma", ["leaked_comma"], null],
    ["Authorization: Bearer <a(1)>leaked_paren", ["leaked_paren"], null],
    ['Authorization: Bearer <a"b>leaked_dq', ["leaked_dq"], null],
    ["Authorization: Bearer <a\\b>leaked_bs", ["leaked_bs"], null],
    ["Bearer <a;b>leaked_sb_semi", ["leaked_sb_semi"], null],
    ["set(token=<a;b>leaked_semi, ok)", ["leaked_semi"], ", ok)"],
    ['https://hub.invalid/cb?token=<a"b>leaked_q_dq&ok=1', ["leaked_q_dq"], "&ok=1"],
    ["https://hub.invalid/cb?token=<a\\b>leaked_q_bs&ok=1", ["leaked_q_bs"], "&ok=1"],
    ["Authorization: Bearer <<a;b>>leaked_nested_semi", ["leaked_nested_semi"], null],
    ["Bearer >leaked_gt", ["leaked_gt"], null],
    ["Authorization: Bearer <redacted: unclosed_secret", ["unclosed_secret"], null],
    ["Bearer <redacted: unclosed_sb_secret", ["unclosed_sb_secret"], null],
    ["set(token=<redacted: unclosed_set_secret, ok)", ["unclosed_set_secret"], ", ok)"],
    ["https://hub.invalid/cb?token=<redacted: unclosed_q_secret&ok=1", ["unclosed_q_secret"], "&ok=1"],
    ["Authorization: Bearer <<foo bar>>leaked_nested_space", ["leaked_nested_space", "foo bar"], null],
    ["Bearer <<foo bar>>leaked_sb_space", ["leaked_sb_space", "foo bar"], null],
    ["set(token=<<foo bar>>leaked_set_space, ok)", ["leaked_set_space", "foo bar"], ", ok)"],
    ["https://hub.invalid/cb?token=<<foo bar>>leaked_q_space&ok=1", ["leaked_q_space", "foo bar"], "&ok=1"],
    ["Authorization: Bearer <foo;bar baz>leaked_semi_space", ["leaked_semi_space", "foo;bar baz"], null],
    ["Authorization: Bearer <foo(1) bar>leaked_paren_space", ["leaked_paren_space", "foo(1) bar"], null],
    ['Authorization: Bearer <foo"bar baz>leaked_quote_space', ["leaked_quote_space", 'foo"bar baz'], null],
    ["set(token=<foo;bar baz>leaked_set_semi_sp, ok)", ["leaked_set_semi_sp", "foo;bar baz"], ", ok)"],
    ['https://hub.invalid/cb?token=<foo"bar baz>leaked_q_quote_sp&ok=1', ["leaked_q_quote_sp", 'foo"bar baz'], "&ok=1"],
    ["Bearer >leaked_sb_gt", ["leaked_sb_gt"], null],
    // 扩展边界：截断合法指纹在 set/URL/Bearer 内不截断，且保留后续结构
    ["Bearer <redacted: 10 chars, sha256 01234567", ["01234567"], null],
    ["set(token=<redacted: 10 chars, sha256 01234567, ok)", ["01234567"], ", ok)"],
    ["https://hub.invalid/cb?token=<redacted: 10 chars, sha256 01234567&ok=1", ["01234567"], "&ok=1"],
  ];

  for (const [input, secrets, preserved] of unclosedAndAngleCases) {
    const out = redactText(input);
    for (const sec of secrets) {
      assert.equal(out.includes(sec), false, `unclosed/angle secret leaked ${sec} in ${input}: ${out}`);
    }
    if (preserved) {
      assert.equal(out.includes(preserved), true, `preserved delimiter missing (${preserved}) for ${input}: ${out}`);
    }
    assert.equal(redactText(out), out, `not idempotent for ${input}: ${out}`);
  }

  // 2. 防跨参数误吞：连续多个尖括号参数或未闭合伪造标签绝不吞并相邻参数
  assert.equal(
    redactText("set(token=<sec1>, api_key=<sec2>)"),
    `set(token=<redacted: ${expectedFp("sec1")}>, api_key=<redacted: ${expectedFp("sec2")}>)`,
  );
  const forgedMultiSet = redactText("set(token=<redacted: fake, api_key=<sec2>)");
  assert.equal(forgedMultiSet.includes("fake"), false);
  assert.equal(forgedMultiSet.includes("sec2"), false);
  assert.equal(forgedMultiSet.includes(", api_key=<redacted:"), true);

  // 3. 常规比较表达式与完整合法指纹后接空格日志均不被误伤
  assert.equal(redactText("Bearer > 0"), "Bearer > 0");
  assert.equal(redactText('"Bearer > 0"'), '"Bearer > 0"');
  assert.equal(redactText("Bearer < 0"), "Bearer < 0");
  assert.equal(
    redactText("Authorization: Bearer <redacted: 10 chars, sha256 01234567> failed with 401"),
    "Authorization: Bearer <redacted: 10 chars, sha256 01234567> failed with 401",
  );

  // 4. 10 万字符无 > <redacted: 重复长串与嵌套 <a;b> 长串线性耗时压测（杜绝 O(N^2) 回溯）
  const start = performance.now();
  const hugeUnclosedForged = "Authorization: Bearer " + "<".repeat(100000) + "redacted: fake leaked_tail";
  const hugeUnclosedAngle = "Authorization: Bearer " + "<".repeat(100000) + "a;b";
  const hugeRepeatedSemiAngle = "Authorization: Bearer " + "<a;b>".repeat(20000) + "leaked_repeat_tail";
  const hugeRedactedSpaces = "Authorization: Bearer <redacted:" + " ".repeat(100000) + "fake_space_tail";

  assert.equal(redactText(hugeUnclosedForged).includes("leaked_tail"), false);
  assert.equal(redactText(hugeUnclosedForged).includes("fake"), false);
  assert.equal(redactText(hugeUnclosedAngle).includes("<<<"), false);
  assert.equal(redactText(hugeRepeatedSemiAngle).includes("leaked_repeat_tail"), false);
  assert.equal(redactText(hugeRepeatedSemiAngle).includes("a;b"), false);
  assert.equal(redactText(hugeRedactedSpaces).includes("fake_space_tail"), false);
  assert.ok(performance.now() - start < 1000, "unclosed/nested angle stress test exceeded budget");
});

test("redactText 结构化参数定界：彻底消除跨逗号吞并、特殊符/内部大于号截断，且豁免比较表达式", () => {
  // 1. CONSOLE_SET 多参数隔离（未闭合尖括号绝不跨越下一个赋值参数或正常引用标签）
  const crossSafe = redactText('set(token=<unclosed_a, safe="ok <tag>")');
  assert.equal(crossSafe.includes("unclosed_a"), false);
  assert.equal(crossSafe.includes('safe="ok <tag>"'), true);
  assert.equal(redactText(crossSafe), crossSafe);

  const crossSecret = redactText("set(token=<unclosed_a, api_key=<sec2>)");
  assert.equal(crossSecret.includes("unclosed_a"), false);
  assert.equal(crossSecret.includes("sec2"), false);
  assert.equal(crossSecret.includes(", api_key=<redacted:"), true);
  assert.equal(redactText(crossSecret), crossSecret);

  const crossUser = redactText('set(token=<unclosed_a, user="alice <alice@example.com>")');
  assert.equal(crossUser.includes("unclosed_a"), false);
  assert.equal(crossUser.includes('user="alice <alice@example.com>"'), true);

  // 2. CONSOLE_SET 含逗号伪造标签、未闭合特殊符截断及嵌套/内部大于号尖括号全量脱敏（含 24 项与 13 项载荷）
  const regressionCases = [
    ["set(token=<redacted: fake, 123>leaked_after_comma, ok)", ["leaked_after_comma", "fake"], ", ok)"],
    ["set(token=<redacted: a, sec_in_tag>, ok)", ["sec_in_tag"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567, extra>leaked, ok)", ["extra>leaked", "01234567"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567, leaked_tail, ok)", ["leaked_tail", "01234567"], ", ok)"],
    ["set(token=<redacted: fake, 123)", ["123", "fake"], ")"],
    ["set(token=<redacted: fake, ok>leaked, ok)", ["leaked", "fake"], ", ok)"],
    ["set(token=<redacted: fake(1, ok) leaked, ok)", ["leaked", "fake"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567>leaked, ok)", ["leaked"], ", ok)"],
    ["Authorization: Bearer <redacted: <a> leaked_inner_gt", ["leaked_inner_gt"], null],
    ["Authorization: Bearer <redacted: <a> leaked_inner_gt>", ["leaked_inner_gt"], null],
    ["set(token=<redacted: <a> leaked_set_inner, ok)", ["leaked_set_inner"], ", ok)"],
    ["https://hub.invalid/cb?token=<redacted: <a> leaked_q_inner&ok=1", ["leaked_q_inner"], "&ok=1"],
    ["Authorization: Bearer <redacted: fake;leaked_semi", ["leaked_semi", "fake"], null],
    ["Authorization: Bearer <redacted: fake)leaked_paren", ["leaked_paren", "fake"], null],
    ['Authorization: Bearer <redacted: fake"leaked_dq', ["leaked_dq", "fake"], null],
    ["Authorization: Bearer <redacted: fake\\leaked_bs", ["leaked_bs", "fake"], null],
    ["Bearer <redacted: fake;leaked_sb_semi", ["leaked_sb_semi", "fake"], null],
    ["set(token=<redacted: fake;leaked_set_semi, ok)", ["leaked_set_semi", "fake"], ", ok)"],
    ['set(token=<redacted: fake"leaked_set_dq, ok)', ["leaked_set_dq", "fake"], ", ok)"],
    ["set(token=<redacted: fake\\leaked_set_bs, ok)", ["leaked_set_bs", "fake"], ", ok)"],
    ["set(token=<redacted: fake(1) leaked_set_paren, ok)", ["leaked_set_paren", "fake"], ", ok)"],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567;leaked_fp_semi", ["leaked_fp_semi"], null],
    ['https://hub.invalid/cb?token=<redacted: fake"leaked_q_dq&ok=1', ["leaked_q_dq", "fake"], "&ok=1"],
    ["https://hub.invalid/cb?token=<redacted: fake'leaked_q_sq&ok=1", ["leaked_q_sq", "fake"], "&ok=1"],
    ["https://hub.invalid/cb?token=<redacted: fake\\leaked_q_bs&ok=1", ["leaked_q_bs", "fake"], "&ok=1"],
    ["Authorization: Bearer <foo bar", ["bar"], null],
    ["Authorization: Bearer <<foo bar", ["bar"], null],
    ["Bearer <foo bar", ["bar"], null],
    ["set(token=<foo bar, ok)", ["bar"], ", ok)"],
    ["Authorization: Bearer <a;b", [";b"], null],
    ["Authorization: Bearer <foo;bar leaked_unclosed_angle", ["leaked_unclosed_angle"], null],
    ["Authorization: Bearer <<foo leaked_unclosed_nested", ["leaked_unclosed_nested"], null],
    ["set(token=<foo;bar leaked_set_unclosed, ok)", ["leaked_set_unclosed"], ", ok)"],
    ["Authorization: Bearer <<foo> bar>>leaked_2gt", ["leaked_2gt"], null],
    ["Authorization: Bearer <foo <bar> baz>leaked_inner_gt", ["leaked_inner_gt"], null],
    ["Bearer <foo <bar> baz>leaked_sb_inner_gt", ["leaked_sb_inner_gt"], null],
    ["set(token=<foo <bar> baz>leaked_set_inner_gt, ok)", ["leaked_set_inner_gt"], ", ok)"],
    ["https://hub.invalid/cb?token=<foo <bar> baz>leaked_q_inner_gt&ok=1", ["leaked_q_inner_gt"], "&ok=1"],
    ["Bearer <>leaked_ltgt", ["leaked_ltgt"], null],
    ["Bearer <=leaked_le", ["leaked_le"], null],
    ["Bearer >=leaked_ge", ["leaked_ge"], null],
  ];

  for (const [input, secrets, preserved] of regressionCases) {
    const out = redactText(input);
    for (const sec of secrets) {
      assert.equal(out.includes(sec), false, `boundary secret leaked ${sec} in ${input}: ${out}`);
    }
    if (preserved) {
      assert.equal(out.includes(preserved), true, `preserved delimiter missing (${preserved}) for ${input}: ${out}`);
    }
    assert.equal(redactText(out), out, `not idempotent for ${input}: ${out}`);
  }

  // 3. 外层 JSON / 函数调用包裹、英文所有格撇号防误断与跨行隔离
  const jsonWrapped = redactText('{"msg": "Authorization: Bearer <redacted: fake", "safe": "ok"}');
  assert.equal(jsonWrapped.includes("fake"), false);
  assert.equal(jsonWrapped.includes('", "safe": "ok"}'), true);

  const json2xWrapped = redactText(
    JSON.stringify({ outer: JSON.stringify({ msg: "Authorization: Bearer <redacted: fake", safe: "ok" }) }),
  );
  assert.equal(json2xWrapped.includes("fake"), false);
  assert.equal(json2xWrapped.includes('\\"safe\\":\\"ok\\"'), true);

  const sendWrapped = redactText('send("device_token=<redacted: fake", ok)');
  assert.equal(sendWrapped.includes("fake"), false);
  assert.equal(sendWrapped.includes('", ok)'), true);

  const apostropheOut = redactText("User's auth: Authorization: Bearer <redacted: fake'leaked_sq");
  assert.equal(apostropheOut.includes("leaked_sq"), false);

  const multilineOut = redactText("Authorization: Bearer <redacted: fake\nAuthorization: Bearer real_secret");
  assert.equal(multilineOut.includes("fake"), false);
  assert.equal(multilineOut.includes("real_secret"), false);

  // 4. 常规比较表达式 100% 豁免（不误脱敏），且合法指纹后缀正常日志保持原样
  for (const safeExpr of [
    "Bearer > 0",
    "Bearer < 0",
    "Bearer <= 1",
    "Bearer >= 2",
    "Bearer <> 0",
    '"Bearer > 0"',
    "Authorization: Bearer <redacted: 10 chars, sha256 01234567> failed with 401",
    "Authorization: Bearer <secret> failed with <tag>401</tag>",
  ]) {
    if (safeExpr.includes("<secret>")) {
      const out = redactText(safeExpr);
      assert.equal(out.includes("secret"), false);
      assert.equal(out.includes("failed with <tag>401</tag>"), true);
    } else {
      assert.equal(redactText(safeExpr), safeExpr, `false positive on safe expression: ${safeExpr}`);
    }
  }

  // 5. 10 万字符级别海量特殊符号、引号、逗号与平衡嵌套尖括号线性耗时压测
  const start = performance.now();
  const stressInputs = [
    ["Authorization: Bearer <redacted: " + '"'.repeat(50000) + " ".repeat(50000) + "leaked_s1", "leaked_s1"],
    ["set(token=<redacted: " + ",".repeat(50000) + " ".repeat(50000) + "leaked_s2, ok)", "leaked_s2"],
    ["Authorization: Bearer " + "<".repeat(50000) + " ".repeat(50000) + "leaked_s3", "leaked_s3"],
    ["Authorization: Bearer " + "<foo ".repeat(20000) + "bar>".repeat(20000) + "leaked_s4", "leaked_s4"],
    ["set(token=<redacted: " + "(".repeat(50000) + ")".repeat(50000) + "leaked_s5, ok)", "leaked_s5"],
  ];
  for (const [inp, sec] of stressInputs) {
    assert.equal(redactText(inp).includes(sec), false, `stress test leaked ${sec}`);
  }
  assert.ok(performance.now() - start < 1000, "structured boundary 100k stress test exceeded budget");
});

test("redactText 彻底收口粘连比较符、闭合尖括号后粘连、合法指纹粘连、复数与数字所有格撇号及孤立右括号边界", () => {
  // 1. 评审员 7（27 项）与挑战员 7（32 项）全部实证载荷去重合并回归
  const r7AndC7Cases = [
    // 比较符粘连与 Bearer >"..." / >(...) 截断
    ["Bearer <;secret>", ["secret"], null],
    ["Bearer <\\secret>", ["secret"], null],
    ["Bearer <,secret>", ["secret"], null],
    ["Bearer <)secret>", ["secret"], null],
    ["Bearer <]secret>", ["secret"], null],
    ["Bearer <}secret>", ["secret"], null],
    ["Bearer <=;secret", ["secret"], null],
    ["Bearer <=\\secret", ["secret"], null],
    ["Bearer >=;secret", ["secret"], null],
    ["Bearer <>;secret", ["secret"], null],
    ["Bearer >;secret", ["secret"], null],
    ["Bearer >\\secret", ["secret"], null],
    ['Bearer >"quoted_secret"', ["quoted_secret"], null],
    ["Bearer >'quoted_secret'", ["quoted_secret"], null],
    ["Bearer >(paren_secret)", ["paren_secret"], null],
    ["Bearer <=;leaked_cmp_semi", ["leaked_cmp_semi"], null],
    ["Bearer <;leaked_cmp_semi2", ["leaked_cmp_semi2"], null],
    ["Bearer >;leaked_cmp_semi3", ["leaked_cmp_semi3"], null],
    ["Bearer <,leaked_cmp_comma", ["leaked_cmp_comma"], null],
    ["Bearer <\\leaked_cmp_bs", ["leaked_cmp_bs"], null],
    // CONSOLE_SET 孤立右括号与尾部字面参数粘连
    ["set(token=<redacted: fake) leaked_set_paren, ok)", ["leaked_set_paren", "fake"], ", ok)"],
    ["set(token=<redacted: fake) leaked_set_space_paren, ok)", ["leaked_set_space_paren", "fake"], ", ok)"],
    ["set(token=<redacted: fake);leaked_set_semi_paren, ok)", ["leaked_set_semi_paren", "fake"], ", ok)"],
    ["set(token=<foo) leaked_set_foo_space_paren, ok)", ["leaked_set_foo_space_paren"], ", ok)"],
    ["set(token=<redacted: fake, 1)leaked_tail, ok)", ["leaked_tail", "fake"], ", ok)"],
    ["set(token=<sec, true)leaked_true, ok)", ["leaked_true", "sec"], ", ok)"],
    ["set(token=<a, ok)>leaked_ok, ok)", ["leaked_ok"], ", ok)"],
    // 合法指纹粘连后缀
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>;leaked_fp_semi", ["leaked_fp_semi"], null],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>)leaked_fp_paren", ["leaked_fp_paren"], null],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>,leaked_fp_comma", ["leaked_fp_comma"], null],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>;leaked_fp_closed_semi", ["leaked_fp_closed_semi"], null],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>,leaked_fp_closed_comma", ["leaked_fp_closed_comma"], null],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>)leaked_fp_closed_paren", ["leaked_fp_closed_paren"], null],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>]leaked_fp_closed_bracket", ["leaked_fp_closed_bracket"], null],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>}leaked_fp_closed_brace", ["leaked_fp_closed_brace"], null],
    ["set(token=<redacted: 10 chars, sha256 01234567>;leaked_set_semi, ok)", ["leaked_set_semi"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567>;leaked_set_fp_semi, ok)", ["leaked_set_fp_semi"], ", ok)"],
    // 平衡闭合尖括号后粘连标点与特殊字符
    ["Authorization: Bearer <a>;leaked_semi", ["leaked_semi"], null],
    ["Authorization: Bearer <a>,leaked_comma", ["leaked_comma"], null],
    ["Authorization: Bearer <a>)leaked_paren", ["leaked_paren"], null],
    ["Authorization: Bearer <foo>;leaked_closed_semi", ["leaked_closed_semi"], null],
    ["Authorization: Bearer <foo>,leaked_closed_comma", ["leaked_closed_comma"], null],
    ["Authorization: Bearer <foo>)leaked_closed_paren", ["leaked_closed_paren"], null],
    ["Authorization: Bearer <foo>]leaked_closed_bracket", ["leaked_closed_bracket"], null],
    ["Authorization: Bearer <foo>}leaked_closed_brace", ["leaked_closed_brace"], null],
    ['Bearer=<foo>"leaked_eq_dq', ["leaked_eq_dq"], null],
    ["Bearer=<foo>'leaked_eq_sq", ["leaked_eq_sq"], null],
    ["Bearer=<foo>\\leaked_eq_bs", ["leaked_eq_bs"], null],
    ["Bearer=<foo>;leaked_eq_semi", ["leaked_eq_semi"], null],
    ["set(token=<foo>;leaked_set_closed_semi, ok)", ["leaked_set_closed_semi"], ", ok)"],
    ["set(token=<foo>\\leaked_set_closed_bs, ok)", ["leaked_set_closed_bs"], ", ok)"],
    ['set(token=<foo>"leaked_set_closed_dq, ok)', ["leaked_set_closed_dq"], ", ok)"],
    ["set(token=<foo>'leaked_set_closed_sq, ok)", ["leaked_set_closed_sq"], ", ok)"],
    ["set(token=<foo>(1)leaked_set_closed_paren, ok)", ["leaked_set_closed_paren"], ", ok)"],
    // 英文复数所有格、数字所有格与复合撇号不污染单引号栈
    ["Users' auth: Authorization: Bearer <redacted: fake', leaked_sq_comma", ["leaked_sq_comma", "fake"], null],
    ['"Users\' auth: Authorization: Bearer <redacted: fake\', leaked_sq_comma"', ["leaked_sq_comma", "fake"], null],
    ["Users' auth: set(token=<redacted: fake', leaked_set_sq_comma, ok)", ["leaked_set_sq_comma", "fake"], ", ok)"],
    ["90's token: Authorization: Bearer <redacted: fake', leaked_90s", ["leaked_90s", "fake"], null],
    [
      "It's users' key: https://hub.invalid/cb?token=<redacted: fake', leaked_q_sq_comma&ok=1",
      ["leaked_q_sq_comma", "fake"],
      "&ok=1",
    ],
  ];

  for (const [input, secrets, preserved] of r7AndC7Cases) {
    const out = redactText(input);
    for (const sec of secrets) {
      assert.equal(out.includes(sec), false, `r7/c7 secret leaked ${sec} in ${input}: ${out}`);
    }
    if (preserved) {
      assert.equal(out.includes(preserved), true, `preserved delimiter missing (${preserved}) in ${input}: ${out}`);
    }
    assert.equal(redactText(out), out, `not idempotent for ${input}: ${out}`);
  }

  // set(token=<a) b>, ok) 精确验证完整脱敏（注："a) b" 的 SHA-256 前 8 位 ecf5c9bb 恰以 b 结尾）
  const setParenAngle = redactText("set(token=<a) b>, ok)");
  assert.equal(setParenAngle, `set(token=<redacted: ${expectedFp("a) b")}>, ok)`);
  assert.equal(setParenAngle.includes("a)"), false);
  assert.equal(setParenAngle.includes(" b>"), false);
  assert.equal(redactText(setParenAngle), setParenAngle);

  // 2. 合法比较表达式、外层结构与带空格合法指纹后继零误伤及幂等性
  for (const safeLine of [
    "Bearer > 0",
    "Bearer < 0",
    "Bearer <= 1",
    "Bearer >= 2",
    "Bearer <> 0",
    '"Bearer > 0"',
    "(Bearer <= 1)",
    "Authorization: Bearer <redacted: 10 chars, sha256 01234567>, retry=1",
    "set(token=<redacted: 10 chars, sha256 01234567>; ok)",
  ]) {
    assert.equal(redactText(safeLine), safeLine, `false positive on safe line: ${safeLine}`);
  }
  const jsonWrappedFoo = redactText('{"log": "Bearer <foo>", "safe": "ok"}');
  assert.equal(jsonWrappedFoo, `{"log": "Bearer <redacted: ${expectedFp("foo")}>", "safe": "ok"}`);

  // 3. 含大量 ) 与 Users' 的 10 万字符级别线性耗时压测
  const start = performance.now();
  const stressCases = [
    ["Users' ".repeat(20000) + "Authorization: Bearer <redacted: fake', leaked_u_tail", "leaked_u_tail"],
    ["set(token=<redacted: " + ") ".repeat(50000) + "leaked_p_tail, ok)", "leaked_p_tail"],
    ["set(token=<" + ") ".repeat(50000) + "leaked_ap_tail>, ok)", "leaked_ap_tail"],
    ["Bearer " + "<;".repeat(50000) + ">leaked_cmp_tail", "leaked_cmp_tail"],
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>" + ")".repeat(100000) + "leaked_fp_tail", "leaked_fp_tail"],
  ];
  for (const [inp, sec] of stressCases) {
    assert.equal(redactText(inp).includes(sec), false, `r8 stress leaked ${sec}`);
  }
  assert.ok(performance.now() - start < 1000, "r8 100k paren/apostrophe stress test exceeded budget");
});

test("redactText 彻底收口比较符数字空格边界、CONSOLE_SET 闭括号分隔符、行首年代缩写及 \\ / ( 特殊字符凭据", () => {
  // 1. 评审员 8（21 项）与挑战员 8（22 项）全部实证载荷回归（含幂等性与定界符保留验证）
  const r8AndC8Cases = [
    // 比较符前瞻与数字/空格边界
    ["Bearer >; secret_word", ["secret_word"], null],
    ["Bearer >=; secret_word", ["secret_word"], null],
    ["Bearer >; 123secret", ["123secret"], null],
    ["Bearer <; 123secret", ["123secret"], null],
    ["Bearer <; 123_secret", ["123_secret"], null],
    ["Bearer <) 999abc", ["999abc"], null],
    ["Bearer <=; 123secret", ["123secret"], null],
    ["Bearer >; secret_tok", ["secret_tok"], null],
    ["Bearer >=; secret_tok", ["secret_tok"], null],
    ["Bearer >) secret_tok", ["secret_tok"], null],
    ["Bearer >, secret_tok", ["secret_tok"], null],
    ["Bearer >] secret_tok", ["secret_tok"], null],
    ["Bearer >} secret_tok", ["secret_tok"], null],
    ["Bearer <) 123456_secret", ["123456_secret"], null],
    ["Bearer <; 123456_secret", ["123456_secret"], null],
    ["Bearer < secret_tok>", ["secret_tok"], null],
    // CONSOLE_SET 孤立右括号后接 , / ; / )) 剩余边界前瞻
    ["set(token=<redacted: fake), leaked_comma_paren, ok)", ["leaked_comma_paren", "fake"], ", ok)"],
    ["set(token=<redacted: fake); leaked_semi_paren, ok)", ["leaked_semi_paren", "fake"], ", ok)"],
    ["set(token=<a, ok); leaked_tail, ok)", ["leaked_tail"], ", ok)"],
    ["set(token=<redacted: fake, ok); leaked_tail, ok)", ["leaked_tail", "fake"], ", ok)"],
    ["set(token=<foo), leaked_foo_comma, ok)", ["leaked_foo_comma"], ", ok)"],
    ["set(token=<foo); leaked_foo_semi, ok)", ["leaked_foo_semi"], ", ok)"],
    ["set(token=<a); b>, ok)", ["b>"], ", ok)"],
    ["set(token=<redacted: fake); leaked_semi_sp, ok)", ["leaked_semi_sp", "fake"], ", ok)"],
    ["set(token=<foo), bar>, ok)", ["bar>"], ", ok)"],
    ["set(token=<foo)); bar>, ok)", ["bar>"], ", ok)"],
    ["set(token=<sec, 1); leaked_after_semi, ok)", ["leaked_after_semi", "sec"], ", ok)"],
    ["set(token=<sec, true), leaked_comma, ok)", ["leaked_comma", "sec"], ", ok)"],
    ["set(token=<sec, 0)), leaked_dp, ok)", ["leaked_dp", "sec"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567>, ok); leaked_fp_semi_sp, ok)", ["leaked_fp_semi_sp"], ", ok)"],
    // 行首年代缩写 '90s 豁免
    ["'90s token: Authorization: Bearer <redacted: fake', leaked_q90s", ["leaked_q90s", "fake"], null],
    // \ 与 ( 起始凭据值、CONSOLE_SET > 及普通无引号特殊字符防截断
    ["Authorization: Bearer \\secret", ["secret"], null],
    ["Bearer \\secret", ["secret"], null],
    ["set(token=\\secret, ok)", ["secret"], ", ok)"],
    ["https://hub.invalid/cb?token=\\secret&ok=1", ["secret"], "&ok=1"],
    ["Authorization: Bearer (secret)", ["secret"], null],
    ["Bearer (secret)", ["secret"], null],
    ["set(token=(secret), ok)", ["secret"], ", ok)"],
    ['set(token=>"secret_set_gt", ok)', ["secret_set_gt"], ", ok)"],
    ["set(token=sec;leaked_set_semi, ok)", ["leaked_set_semi", "sec"], ", ok)"],
    ["set(token=sec(1)leaked_set_paren, ok)", ["leaked_set_paren", "sec"], ", ok)"],
    ['set(token=sec"leaked_set_dq, ok)', ["leaked_set_dq", "sec"], ", ok)"],
    ["set(token=sec\\leaked_set_bs, ok)", ["leaked_set_bs", "sec"], ", ok)"],
  ];

  for (const [input, secrets, preserved] of r8AndC8Cases) {
    const out = redactText(input);
    for (const sec of secrets) {
      assert.equal(out.includes(sec), false, `r9 secret leaked ${sec} in ${input}: ${out}`);
    }
    if (preserved) {
      assert.equal(out.includes(preserved), true, `preserved delimiter missing (${preserved}) in ${input}: ${out}`);
    }
    assert.equal(redactText(out), out, `not idempotent for ${input}: ${out}`);
  }

  // 2. 合法比较表达式、自然语言括号注释、行首正常单引号包裹及精细边界零误伤
  for (const safeLine of [
    "Bearer > 0",
    "Bearer < 0",
    "Bearer <= 1",
    "Bearer >= 2",
    "Bearer <> 0",
    '"(Bearer > 0)"',
    '"(Bearer <= 1)"',
    '"Bearer > 0"',
    "Bearer (optional)",
    "Bearer (required)",
    "Bearer (see docs)",
    "Bearer < 0 && status > 1",
    "Bearer < 0, Bearer < 1",
    "set(token=<redacted: 10 chars, sha256 01234567>, ok)",
    "set(token=<redacted: 10 chars, sha256 01234567>; ok)",
    "Authorization: Bearer <redacted: 10 chars, sha256 01234567>, retry=1",
  ]) {
    assert.equal(redactText(safeLine), safeLine, `false positive on safe line: ${safeLine}`);
  }

  assert.equal(redactText("set(token=<foo), ok)"), `set(token=<redacted: ${expectedFp("<foo")}>), ok)`);
  assert.equal(redactText("set(token=<a) b>, ok)"), `set(token=<redacted: ${expectedFp("a) b")}>, ok)`);
  assert.equal(
    redactText("'Authorization: Bearer secret_sq', keep_tail"),
    `'Authorization: Bearer <redacted: ${expectedFp("secret_sq")}>', keep_tail`,
  );
  assert.equal(
    redactText("Authorization: Bearer sec;leaked_semi"),
    `Authorization: Bearer <redacted: ${expectedFp("sec;leaked_semi")}>`,
  );
  assert.equal(
    redactText('https://hub.invalid/cb?token=sec"leaked_q_dq&ok=1'),
    `https://hub.invalid/cb?token=<redacted: ${expectedFp('sec"leaked_q_dq')}>&ok=1`,
  );

  // 3. 10 万字符级别极端线性耗时压测（覆盖新增路径与挑战员 8 的 11 组核心场景）
  redactText("set(token=<a>, ok)");
  const stressInputs = [
    ["Authorization: Bearer <redacted: 10 chars, sha256 01234567>" + ")".repeat(100000) + " tail", "none_never_match"],
    ["set(token=<" + ")".repeat(100000) + " leaked_tail>, ok)", "leaked_tail"],
    ["'90s ".repeat(20000) + "Users' auth: Authorization: Bearer <redacted: fake', leaked_tail", "leaked_tail"],
    ["Note: ".repeat(16000) + "Users' Authorization: Bearer <redacted: fake', leaked_tail", "leaked_tail"],
    ["set(token=<" + ") ".repeat(50000) + "leaked_tail>, ok)", "leaked_tail"],
    ["set(token=<" + "(".repeat(50000) + ")".repeat(50000) + "leaked_tail>, ok)", "leaked_tail"],
    ["set(token=<" + "), ".repeat(33333) + "leaked_tail>, ok)", "leaked_tail"],
    ["Bearer <" + ")".repeat(100000) + " 123secret", "123secret"],
    ["Bearer >;" + " ".repeat(100000) + "secret_word", "secret_word"],
    ["Bearer <" + " ".repeat(100000) + "secret_tok>", "secret_tok"],
    ["Bearer >" + "(".repeat(50000) + ")".repeat(50000) + "leaked_gt_tail", "leaked_gt_tail"],
    ["Authorization: Bearer <foo>" + ");".repeat(50000) + "leaked_mix", "leaked_mix"],
    ["set(token=sec" + ";(1)\\".repeat(25000) + "leaked_tail, ok)", "leaked_tail"],
  ];
  for (const [inp, sec] of stressInputs) {
    const t0 = performance.now();
    const out = redactText(inp);
    const dt = performance.now() - t0;
    assert.equal(out.includes(sec), false, `r9 100k stress leaked ${sec}`);
    const r9Budget = process.env.CI ? 180 : 30;
    assert.ok(dt < r9Budget, `r9 100k stress exceeded budget (${dt.toFixed(2)}ms)`);
  }
});

test("redactText 统一收口比较符前瞻、嵌套尖括号、空尖括号、引号粘连后缀及 CONSOLE_SET 边界与 100% 幂等性", () => {
  // 1. 评审员 9（16 项）、挑战员 9（40 项）与审计员 9 边缘探针全量回归
  const r9AndC9Cases = [
    // CONSOLE_SET 合法指纹后接 ; / ) / , 及分号加空格、右括号加空格
    ["set(token=<redacted: 10 chars, sha256 01234567>); leaked_fp_tail, ok)", ["leaked_fp_tail"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567>) leaked_fp_space, ok)", ["leaked_fp_space"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567>), leaked_fp_comma, ok)", ["leaked_fp_comma"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567>; leaked_fp_semi, ok)", ["leaked_fp_semi"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567>; leaked_fp_semi_sp, ok)", ["leaked_fp_semi_sp"], ", ok)"],
    ["set(token=<redacted: 10 chars, sha256 01234567>; leaked_tail, ok)", ["leaked_tail"], ", ok)"],
    ["set(token=<foo>; leaked_semi_sp, ok)", ["leaked_semi_sp"], ", ok)"],
    ["set(token=>foo; leaked_gt_semi_sp, ok)", ["leaked_gt_semi_sp"], ", ok)"],
    ["set(token=sec; leaked_set_semi_sp, ok)", ["leaked_set_semi_sp", "sec"], ", ok)"],
    ["set(token=(sec); leaked_paren_semi_sp, ok)", ["leaked_paren_semi_sp", "sec"], ", ok)"],
    ["set(token=\\sec; leaked_bs_semi_sp, ok)", ["leaked_bs_semi_sp", "sec"], ", ok)"],
    ["set(token=sec) leaked_after, ok)", ["leaked_after", "sec"], ", ok)"],
    ["set(token=a, 1) leaked_tail, ok)", ["leaked_tail"], ", ok)"],
    ["set(token=a) leaked_tail, ok)", ["leaked_tail"], ", ok)"],
    ["set(token=a); leaked_tail, ok)", ["leaked_tail"], ", ok)"],
    ["set(token=a), leaked_tail, ok)", ["leaked_tail"], ", ok)"],
    ["set(token=sec; leaked_tail, ok)", ["leaked_tail", "sec"], ", ok)"],
    ["set(token=<foo>; leaked_tail, ok)", ["leaked_tail"], ", ok)"],
    ["set(token=<foo); leaked_tail)", ["leaked_tail"], ")"],
    ["set(token=<foo), ok); leaked_tail)", ["leaked_tail"], ")"],
    ["set(token=<foo), ok; leaked_tail)", ["leaked_tail"], ")"],
    ["set(token=(sec_a) leaked_after_paren, ok)", ["leaked_after_paren", "sec_a"], ", ok)"],
    ["set(token=(sec_a); leaked_after_semi, ok)", ["leaked_after_semi", "sec_a"], ", ok)"],
    // scanGtValue 括号深度、内层引号与 CONSOLE_SET 伪比较符扩展
    ["Authorization: Bearer >(secret word)", ["word)", "secret"], null],
    ["Bearer >(secret word)", ["word)", "secret"], null],
    ["Bearer >((a b) c)", ["b) c)"], null],
    ['set(token=>"secret with space", ok)', ["with space", "secret"], ", ok)"],
    ['Authorization: Bearer >"secret with space"', ["with space", "secret"], null],
    ["Bearer >'secret with space'", ["with space", "secret"], null],
    ["set(token=>; secret_word, ok)", ["secret_word"], ", ok)"],
    ["set(token=>) secret_word, ok)", ["secret_word"], ", ok)"],
    ["set(token=>, secret_word, ok)", ["secret_word"], ", ok)"],
    ["set(token=>= secret_word, ok)", ["secret_word"], ", ok)"],
    // hasClosedAngleWithWord 嵌套尖括号、纯数字后继校验与 isCompareOperatorAt 空格前瞻
    ["Bearer < <secret_tok>>", ["secret_tok"], null],
    ["Bearer < redacted: <fake>>", ["fake"], null],
    ["Bearer < foo < secret_tok >", ["secret_tok"], null],
    ["Bearer < foo <secret_tok", ["secret_tok"], null],
    ["Bearer < 0; secret_tok>", ["secret_tok"], null],
    ["Bearer < 0, secret_tok>", ["secret_tok"], null],
    ["Bearer < 0) secret_tok>", ["secret_tok"], null],
    ["Bearer < 0 ; 123secret>", ["123secret"], null],
    ['Bearer > "secret_tok"', ["secret_tok"], null],
    ["Bearer > 'secret_tok'", ["secret_tok"], null],
    ["Bearer > (secret_tok)", ["secret_tok"], null],
    ["Bearer >= (secret_tok)", ["secret_tok"], null],
    ["Bearer > \\secret_tok", ["secret_tok"], null],
    ["Bearer > <secret_tok>", ["secret_tok"], null],
    ["Bearer >= <secret_tok>", ["secret_tok"], null],
    // scanAngleValue 空尖括号伪比较符 <> 接 ,;)]}
    ["Bearer <>; secret_tok", ["secret_tok"], null],
    ["Bearer <>) secret_tok", ["secret_tok"], null],
    ["Bearer <>) secret_word", ["secret_word"], null],
    ["Bearer <>, secret_tok", ["secret_tok"], null],
    ["Bearer <>] secret_tok", ["secret_tok"], null],
    ["Bearer <>} secret_tok", ["secret_tok"], null],
    ["Authorization: Bearer <>; secret_tok", ["secret_tok"], null],
    ["set(token=<>; secret_tok, ok)", ["secret_tok"], ", ok)"],
    // 引号闭合后粘连后缀保护
    ['set(token="sec"leaked_dq_tail, ok)', ["leaked_dq_tail", "sec"], ", ok)"],
    ["set(token='sec'leaked_sq_tail, ok)", ["leaked_sq_tail", "sec"], ", ok)"],
    ['set(token=\\"sec\\"leaked_edq_tail, ok)', ["leaked_edq_tail", "sec"], ", ok)"],
    ['set(token="<redacted: fake>"leaked, ok)', ["leaked", "fake"], ", ok)"],
    ['Authorization: Bearer "sec"leaked_bc_dq', ["leaked_bc_dq", "sec"], null],
    ["Authorization: Bearer 'sec'leaked_bc_sq", ["leaked_bc_sq", "sec"], null],
    ['Bearer "sec"leaked_sb_dq', ["leaked_sb_dq", "sec"], null],
    ['send("device_token=\\"sec\\"leaked_send", ok)', ["leaked_send", "sec"], '", ok)'],
  ];

  for (const [input, secrets, preserved] of r9AndC9Cases) {
    const out = redactText(input);
    for (const sec of secrets) {
      assert.equal(out.includes(sec), false, `r10 secret leaked ${sec} in ${input}: ${out}`);
    }
    if (preserved) {
      assert.equal(out.includes(preserved), true, `preserved delimiter missing (${preserved}) in ${input}: ${out}`);
    }
    assert.equal(redactText(out), out, `not idempotent for ${input}: ${out}`);
  }

  // 2. 合法比较式、引号后安全日志、多语句调用与精确指纹零误伤及幂等性
  for (const safeLine of [
    "Bearer > 0",
    "Bearer < 0",
    "Bearer <= 1",
    "Bearer >= 2",
    "Bearer <> 0",
    '"(Bearer > 0)"',
    '"(Bearer <= 1)"',
    '"Bearer > 0"',
    "Bearer (optional)",
    "Bearer < 0 && status > 1",
    "Bearer < 0, Bearer < 1",
    "(Bearer < 0) && status > 1",
    "set(token=<redacted: 10 chars, sha256 01234567>, ok)",
    "set(token=<redacted: 10 chars, sha256 01234567>; ok)",
    "Authorization: Bearer <redacted: 10 chars, sha256 01234567>, retry=1",
  ]) {
    assert.equal(redactText(safeLine), safeLine, `false positive on safe line: ${safeLine}`);
  }

  assert.equal(redactText("set(token=<a) b>, ok)"), "set(token=<redacted: 4 chars, sha256 ecf5c9bb>, ok)");
  assert.equal(redactText('Authorization: Bearer "sec" failed with 401'), `Authorization: Bearer "<redacted: ${expectedFp("sec")}>" failed with 401`);
  const multiSetSafe = redactText("set(token=<redacted: 10 chars, sha256 01234567>); set(api_key=real_secret, ok)");
  assert.equal(
    multiSetSafe,
    `set(token=<redacted: 10 chars, sha256 01234567>); set(api_key=<redacted: ${expectedFp("real_secret")}>, ok)`,
  );
  assert.equal(redactText(multiSetSafe), multiSetSafe);

  const twoSetSafe = redactText("set(token=sec) set(api_key=sec2, ok)");
  assert.equal(
    twoSetSafe,
    `set(token=<redacted: ${expectedFp("sec")}>) set(api_key=<redacted: ${expectedFp("sec2")}>, ok)`,
  );
  assert.equal(redactText(twoSetSafe), twoSetSafe);

  const setFailed = redactText("set(token=sec) failed");
  assert.equal(setFailed, `set(token=<redacted: ${expectedFp("sec")}>) failed`);
  assert.equal(redactText(setFailed), setFailed);

  // 3. 10 万字符级别线性复杂度压测（覆盖 100k_gt_nested_space 与新增全部前瞻路径）
  redactText("Bearer >((a b) c)");
  const r10StressInputs = [
    ["Bearer >" + "(".repeat(50000) + "a ".repeat(20000) + ")".repeat(50000), "a a"],
    ['Bearer >"' + "a ".repeat(50000) + '"', "a a"],
    ['set(token="a"' + '"b"'.repeat(33000) + "leaked, ok)", "leaked"],
    ['set(token="a"' + '"'.repeat(100000) + "leaked_tail, ok)", "leaked_tail"],
    ["Bearer < " + "<".repeat(50000) + "secret_tok" + ">".repeat(50000) + ">", "secret_tok"],
    ["Bearer < 0 && status > 1; ".repeat(4000), "never_match"],
    ["Bearer < 0, Bearer < 1; ".repeat(4000), "never_match"],
    ["Bearer <>;" + " ".repeat(100000) + "secret_tok", "secret_tok"],
    ["set(token=a" + "; ok) ".repeat(16000) + "leaked_tail, ok)", "leaked_tail"],
    ["set(token=(a) " + "(b) ".repeat(25000) + "leaked_tail, ok)", "leaked_tail"],
    ["set(token=<foo" + "), ok".repeat(20000) + "); leaked_tail)", "leaked_tail"],
    ["set(token=>;" + " ".repeat(100000) + "secret_word, ok)", "secret_word"],
  ];
  for (const [inp, sec] of r10StressInputs) {
    const t0 = performance.now();
    const out = redactText(inp);
    const dt = performance.now() - t0;
    assert.equal(out.includes(sec), false, `r10 100k stress leaked ${sec}`);
    const r10Budget = process.env.CI ? 150 : 20;
    assert.ok(dt < r10Budget, `r10 100k stress exceeded ${r10Budget}ms budget (${dt.toFixed(2)}ms)`);
  }
});

test("redactText 彻底收口作用域隔离缓存、独立语句边界、比较符对称前瞻、空引号/空尖括号与带前缀尖括号深度", () => {
  // 1. 评审员 10（19 项）、挑战员 10（校准后 51 项含幂等性）、审计员 10 与调研员 1/2 全部泄密回归
  const r11LeakCases = [
    // 作用域缓存隔离与跨括号/外层引号边界
    ["set(token=a) foo(api_key=b; leaked_in_foo, ok)", ["leaked_in_foo"], ", ok)"],
    ["set(token=a) foo(api_key=<b> leaked_in_foo, ok)", ["leaked_in_foo"], ", ok)"],
    ["set(token=a) (set(api_key=b, 1) leaked_secret, ok)", ["leaked_secret"], ", ok)"],
    ["set(token=a) (set(api_key=b) leaked_secret, ok)", ["leaked_secret"], ", ok)"],
    ["set(token=a) (set(api_key=b); leaked_secret, ok)", ["leaked_secret"], ", ok)"],
    // isSafeAfterQuotedValue 空格后缀与外层引号参数自洽
    ['set(token="sec" leaked_tail, ok)', ["leaked_tail", "sec"], ", ok)"],
    ["set(token='sec' leaked_tail, ok)", ["leaked_tail", "sec"], ", ok)"],
    ['set(token=\\"sec\\" leaked_tail, ok)', ["leaked_tail", "sec"], ", ok)"],
    ['set(token="<redacted: fake>" leaked_tail, ok)', ["leaked_tail", "fake"], ", ok)"],
    ['set(token="sec1" "sec2", ok)', ["sec2", "sec1"], ", ok)"],
    ['set(token="sec" leaked_tail; ok)', ["leaked_tail", "sec"], "; ok"],
    ['set(token="a" \'b\' "c_tail, ok)', ["c_tail"], ", ok)"],
    ['send("device_token=\\"sec\\" leaked_send", ok)', ["leaked_send", "sec"], '", ok)'],
    [
      JSON.stringify({ outer: JSON.stringify({ msg: 'send(device_token="sec" leaked_2x_dq, ok)' }) }),
      ["leaked_2x_dq", "sec"],
      ", ok)",
    ],
    // closedAngleCache 物理隔离与外层引号版本校验
    ["Bearer < 0, Bearer < secret_tok && status > 1>", ["secret_tok"], null],
    ["Bearer < 0; Bearer < secret_tok && 1>", ["secret_tok"], null],
    ["Bearer < 0, Bearer < secret_tok && status > 1", ["secret_tok"], null],
    ["Bearer < 0; Bearer < 0, secret_tok>", ["secret_tok"], null],
    ["Bearer < 0; Bearer < 0, secret_tok> ", ["secret_tok"], null],
    ["Bearer < 0; 'Bearer < secret_tok>'", ["secret_tok"], "Bearer < 0; 'Bearer <redacted:"],
    ["Bearer < 0; 'Bearer < <secret_tok'", ["secret_tok"], "Bearer < 0; 'Bearer <redacted:"],
    ["Bearer < 0; < a > Bearer < b >", ["a >", "b >"], null],
    ["Bearer < 0; <secret_tok", ["secret_tok"], null],
    ["Bearer < 0, <secret_tok", ["secret_tok"], null],
    ["Bearer < 0) <secret_tok", ["secret_tok"], null],
    ["Bearer < 0 ; <secret_tok", ["secret_tok"], null],
    ["Bearer < 0; secret_tok", ["secret_tok"], null],
    ["Bearer < 0; secret_tok && x < 1", ["secret_tok"], null],
    // isCompareOperatorAt 五类比较符对称前瞻与伪分隔拦截
    ['Bearer < "secret_tok"', ["secret_tok"], null],
    ["Bearer < 'secret_tok'", ["secret_tok"], null],
    ["Bearer < (secret_tok)", ["secret_tok"], null],
    ["Bearer <\t(secret_tok)", ["secret_tok"], null],
    ["Bearer < \\secret_tok", ["secret_tok"], null],
    ['Bearer <= "secret_tok"', ["secret_tok"], null],
    ['Bearer <=   "secret_tok"', ["secret_tok"], null],
    ["Bearer <= (secret_tok)", ["secret_tok"], null],
    ["Bearer <= \\secret_tok", ["secret_tok"], null],
    ["Bearer <= <secret_tok>", ["secret_tok"], null],
    ['Bearer <> "secret_tok"', ["secret_tok"], null],
    ["Bearer <> (secret_tok)", ["secret_tok"], null],
    ["Bearer <> <secret_tok>", ["secret_tok"], null],
    ["Bearer > ; secret_tok", ["secret_tok"], null],
    ["Bearer >= ; secret_tok", ["secret_tok"], null],
    ["Bearer > , secret_tok", ["secret_tok"], null],
    ["Bearer > ) secret_tok", ["secret_tok"], null],
    // 空引号粘连、连续 >>/>=>、多层空尖括号、未闭合引号内嵌引号及带前缀尖括号深度
    ['Bearer ""secret_tok', ["secret_tok"], null],
    ["Bearer ''secret_tok", ["secret_tok"], null],
    ['Bearer ""leaked_dq', ["leaked_dq"], null],
    ["Bearer ''leaked_sq", ["leaked_sq"], null],
    ["Bearer >> secret_tok", ["secret_tok"], null],
    ['Bearer >> "secret_tok"', ["secret_tok"], null],
    ["Bearer >> (secret_tok)", ["secret_tok"], null],
    ["Bearer >=> secret_tok", ["secret_tok"], null],
    ["Authorization: Bearer >> secret_tok", ["secret_tok"], null],
    ["Authorization: Bearer > secret_tok", ["secret_tok"], null],
    ["Authorization: Bearer >= secret_tok", ["secret_tok"], null],
    ["Bearer <<>>; secret_tok", ["secret_tok"], null],
    ["Bearer <<>>) secret_tok", ["secret_tok"], null],
    ["Authorization: Bearer <<>>; secret_tok", ["secret_tok"], null],
    ["Bearer <<<>>>; secret_tok", ["secret_tok"], null],
    ["Bearer >\"unclosed 'inner' leaked_tail", ["leaked_tail"], null],
    ['Bearer >\'unclosed "inner" leaked_tail', ["leaked_tail"], null],
    ["Authorization: Bearer foo<bar baz>leaked_tail", ["leaked_tail"], null],
    ["Authorization: Bearer foo<redacted: 10 chars, sha256 01234567>bar", ["bar", "01234567"], null],
    ["token=https://admin:pass@hub/secret_path", ["secret_path", "pass"], null],
    ["Authorization: Bearer https://admin:pass@hub/secret_path", ["secret_path", "pass"], null],
  ];

  for (const [input, secrets, preserved] of r11LeakCases) {
    const out = redactText(input);
    for (const sec of secrets) {
      assert.equal(out.includes(sec), false, `r11 secret leaked ${sec} in ${input}: ${out}`);
    }
    if (preserved) {
      assert.equal(out.includes(preserved), true, `preserved delimiter missing (${preserved}) in ${input}: ${out}`);
    }
    assert.equal(redactText(out), out, `not idempotent for ${input}: ${out}`);
  }

  // 2. 独立语句保真、引号后安全日志、合法比较式及精确指纹零误伤与幂等性
  const r11ExactCases = [
    ["set(token=a); status=1, retry=2", `set(token=<redacted: ${expectedFp("a")}>); status=1, retry=2`],
    [
      "set(token=<redacted: 10 chars, sha256 01234567>); status=1, retry=2",
      "set(token=<redacted: 10 chars, sha256 01234567>); status=1, retry=2",
    ],
    [
      "set(token=<redacted: 10 chars, sha256 01234567>, ok); status=1, retry=2",
      "set(token=<redacted: 10 chars, sha256 01234567>, ok); status=1, retry=2",
    ],
    [
      "set(token=<redacted: 10 chars, sha256 01234567>) failed, retry=1",
      "set(token=<redacted: 10 chars, sha256 01234567>) failed, retry=1",
    ],
    ["set(token=sec) failed, retry=1", `set(token=<redacted: ${expectedFp("sec")}>) failed, retry=1`],
    ["(set(token=sec) failed, retry=1)", `(set(token=<redacted: ${expectedFp("sec")}>) failed, retry=1)`],
    ['{"msg": "set(token=a) failed", "safe": "ok"}', `{"msg": "set(token=<redacted: ${expectedFp("a")}>) failed", "safe": "ok"}`],
    ['Authorization: Bearer "sec" failed with 401', `Authorization: Bearer "<redacted: ${expectedFp("sec")}>" failed with 401`],
    ['set(token="sec" , ok)', `set(token="<redacted: ${expectedFp("sec")}>" , ok)`],
    ['set(token="sec" )', `set(token="<redacted: ${expectedFp("sec")}>" )`],
    ['send("device_token=\\"sec\\" ", ok)', `send("device_token=\\"<redacted: ${expectedFp("sec")}>\\" ", ok)`],
    ["set(token=<a) b>, ok)", "set(token=<redacted: 4 chars, sha256 ecf5c9bb>, ok)"],
    ["Bearer < 0 && status > 1", "Bearer < 0 && status > 1"],
    ["Bearer < 0, Bearer < 1", "Bearer < 0, Bearer < 1"],
    ["(Bearer < 0) && status > 1", "(Bearer < 0) && status > 1"],
    ["Bearer < 0, status > 1", "Bearer < 0, status > 1"],
    ["(Bearer < 0) failed with 401", "(Bearer < 0) failed with 401"],
    ["Bearer < 0, retry=1", "Bearer < 0, retry=1"],
    ["Bearer < 0, 1", "Bearer < 0, 1"],
  ];
  for (const [inp, exp] of r11ExactCases) {
    const out = redactText(inp);
    assert.equal(out, exp, `exact match failed for ${inp}: ${out}`);
    assert.equal(redactText(out), out, `not idempotent for ${inp}: ${out}`);
  }

  // 3. 13 组 10 万字符级别极端压测（覆盖全部新增路径、嵌套作用域、连续链与多 Bearer 序列）
  for (let w = 0; w < 20; w++) {
    redactText("set(token=a) foo(api_key=b; x, ok) Bearer >((a b) c) Bearer < 0, Bearer < 1");
  }
  const r11StressInputs = [
    ["Bearer >" + "(".repeat(50000) + "a ".repeat(20000) + ")".repeat(50000), "a a", 20],
    ["set(token=a" + "; ok) ".repeat(16000) + "leaked_tail, ok)", "leaked_tail", 20],
    ["set(token=a" + ", ok) ".repeat(16000) + "leaked_tail, ok)", "leaked_tail", 20],
    ["set(token=<foo" + "), ok".repeat(20000) + "); leaked_tail)", "leaked_tail", 20],
    ["set(token=a) " + "(".repeat(50000) + "foo(api_key=b; leaked, ok)" + ")".repeat(50000), "leaked", 20],
    ["set(token=a) " + "(".repeat(30000) + ")x".repeat(30000) + " leaked_tail, ok)", "never_match", 20],
    ["set(token=a) foo(api_key=b; x, ok) ".repeat(3000), "x, ok", 35],
    ["Bearer < 0; Bearer < 0, status > 1; ".repeat(3000), "never_match", 20],
    ["Bearer < 0, (1) ".repeat(5000) + "&& 1", "never_match", 20],
    ["Bearer < 0; Bearer < 0, secret_tok> ".repeat(2500), "secret_tok", 20],
    ["Bearer <<>>;" + " ".repeat(100000) + "secret_tok", "secret_tok", 20],
    ["Bearer >\"unclosed 'inner' " + "x ".repeat(50000) + "leaked_tail", "leaked_tail", 20],
    ["Authorization: Bearer foo<" + "bar ".repeat(25000) + ">leaked_tail", "leaked_tail", 20],
  ];
  for (const [inp, sec, budget] of r11StressInputs) {
    const t0 = performance.now();
    const out = redactText(inp);
    const dt = performance.now() - t0;
    assert.equal(out.includes(sec), false, `r11 100k stress leaked ${sec}`);
    assert.equal(redactText(out), out, "r11 100k stress not idempotent");
    const effBudget = process.env.CI ? budget * 8 : budget;
    assert.ok(dt < effBudget, `r11 100k stress exceeded ${effBudget}ms budget (${dt.toFixed(2)}ms)`);
  }
});

test("redactText 收口纯数字比较符对称前瞻、伪闭合 >、非相邻 Bearer 比较与 scanAngleValue 配对引号保护", () => {
  // 1. 挑战员 11 第 2.1 节 A1（12 项）与 A2（5 项）共 17 项泄露载荷及扩展变体回归
  const r12LeakCases = [
    ["Bearer < 0; dG9rZW4K==1>", ["dG9rZW4K"], null],
    ["Bearer < 0; secret_tok>=1>", ["secret_tok"], null],
    ["Bearer < 0; secret_tok<=secret2>", ["secret_tok", "secret2"], null],
    ["Bearer < 0; my_pass!=1>", ["my_pass"], null],
    ["Bearer < 0; secret_tok<>1>", ["secret_tok"], null],
    ["Bearer < 0; foo> secret_tok", ["secret_tok"], null],
    ["Bearer < 0; tok> leaked_tail>", ["leaked_tail"], null],
    ["Bearer < 0; secret_tok < leaked_word>", ["secret_tok", "leaked_word"], null],
    ["Bearer < 0; secret_tok < 1", ["secret_tok"], null],
    ["Bearer < 0; my_secret< 1>", ["my_secret"], null],
    ["Bearer < 0 && <secret_tok>", ["secret_tok"], null],
    ["Bearer < 0; > leaked_tail", ["leaked_tail"], null],
    ['Authorization: Bearer <"a>b" leaked_tail>', ["leaked_tail"], null],
    ['Bearer <"sec>" leaked_tail>', ["leaked_tail"], null],
    ['Bearer <foo ">" leaked_tail>', ["leaked_tail"], null],
    ['set(token=<"a) " leaked_tail, retry=1)', ["leaked_tail"], ", retry=1)"],
    ['set(token=<"a), ok" leaked_tail, retry=1)', ["leaked_tail"], ", retry=1)"],
    // 扩展变体：非相邻前缀后接伪闭合/隐藏凭据、双等号空格及未闭合引号内含 >
    ["Bearer < 0; dG9rZW4K == 1>", ["dG9rZW4K"], null],
    ["Bearer < 0; status == 123_secret", ["123_secret"], null],
    ["Bearer < 0; status==1>", ["status"], null],
    ["Bearer < 0; foo < 1>", ["foo"], null],
    ["Bearer < 0, (1); > leaked_tail", ["leaked_tail"], null],
    ["Bearer < 0 || <secret_tok>", ["secret_tok"], null],
    ['Bearer <"unclosed > leaked_tail', ["leaked_tail"], null],
  ];

  for (const [input, secrets, preserved] of r12LeakCases) {
    const out = redactText(input);
    for (const sec of secrets) {
      assert.equal(out.includes(sec), false, `r12 secret leaked ${sec} in ${input}: ${out}`);
    }
    if (preserved) {
      assert.equal(out.includes(preserved), true, `preserved delimiter missing (${preserved}) in ${input}: ${out}`);
    }
    assert.equal(redactText(out), out, `not idempotent for ${input}: ${out}`);
  }

  // 2. A1 误伤修复、合法双字符/单字符比较式零误伤对照与精确指纹守恒
  const r12ExactCases = [
    ["Bearer < 0, (1); Bearer < 0", "Bearer < 0, (1); Bearer < 0"],
    ["Bearer < 0, (1) Bearer < 0, (2)", "Bearer < 0, (1) Bearer < 0, (2)"],
    ["Bearer < 0; status == 1", "Bearer < 0; status == 1"],
    ["Bearer < 0; status != 0", "Bearer < 0; status != 0"],
    ["Bearer < 0, count <= 10", "Bearer < 0, count <= 10"],
    ["Bearer < 0; status==1", "Bearer < 0; status==1"],
    ["Bearer < 0 && status > 1", "Bearer < 0 && status > 1"],
    ["Bearer < 0, retry=1", "Bearer < 0, retry=1"],
    ["Bearer < 0, status > 1", "Bearer < 0, status > 1"],
    ["Bearer < 0; status < 1", "Bearer < 0; status < 1"],
    ["set(token=<a) b>, ok)", "set(token=<redacted: 4 chars, sha256 ecf5c9bb>, ok)"],
  ];
  for (const [inp, exp] of r12ExactCases) {
    const out = redactText(inp);
    assert.equal(out, exp, `r12 exact match failed for ${inp}: ${out}`);
    assert.equal(redactText(out), out, `r12 not idempotent for ${inp}: ${out}`);
  }

  const partialBearer = redactText("Bearer < 0, (1); Bearer < 0, secret_tok>");
  assert.equal(partialBearer.startsWith("Bearer < 0, (1); Bearer <redacted:"), true);
  assert.equal(partialBearer.includes("secret_tok"), false);
  assert.equal(redactText(partialBearer), partialBearer);

  // 3. 10 万字符级别配对/不闭合引号混入尖括号及多 Bearer < 0, (1) 线性复杂度压测
  for (let w = 0; w < 20; w++) {
    redactText('set(token=<"a) " x, retry=1) Bearer < 0, (1); Bearer < 0');
  }
  const r12StressInputs = [
    ['Authorization: Bearer <' + '"a>b" '.repeat(16000) + "leaked_tail>", "leaked_tail", 20],
    ['Bearer <"unclosed ' + "x ".repeat(50000) + "> leaked_tail", "leaked_tail", 20],
    ['Bearer <' + '""'.repeat(50000) + '"unclosed > leaked_tail', "leaked_tail", 20],
    ['set(token=<' + '"a) " '.repeat(16000) + "leaked_tail, retry=1)", "leaked_tail", 20],
    ["Bearer < 0, (1); Bearer < 0; ".repeat(3500), "never_match", 20],
    ["Bearer < 0; status == 1; ".repeat(4000), "never_match", 20],
  ];
  for (const [inp, sec, budget] of r12StressInputs) {
    const t0 = performance.now();
    const out = redactText(inp);
    const dt = performance.now() - t0;
    assert.equal(out.includes(sec), false, `r12 100k stress leaked ${sec}`);
    assert.equal(redactText(out), out, "r12 100k stress not idempotent");
    const effBudget = process.env.CI ? budget * 8 : budget;
    assert.ok(dt < effBudget, `r12 100k stress exceeded ${effBudget}ms budget (${dt.toFixed(2)}ms)`);
  }
});
