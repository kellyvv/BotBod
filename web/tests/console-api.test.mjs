// BotBod 统一控制台 API 客户端、CSRF 自动注入、错误处理与 WebSocket 指数退避重连测试

import assert from "node:assert/strict";
import test from "node:test";

import {
  CSRF_HEADER_NAME,
  ConsoleApiError,
  buildStreamWsUrl,
  createConsoleApi,
  createConsoleStream,
  extractCsrfFromCookie,
} from "../console-api.js";

function mockJsonResponse(body, { status = 200, headers = {} } = {}) {
  const normalized = new Map(
    Object.entries({ "content-type": "application/json", ...headers }).map(([k, v]) => [k.toLowerCase(), v]),
  );
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => normalized.get(String(k).toLowerCase()) ?? null },
    async json() { return body; },
    async text() { return JSON.stringify(body); },
  };
}

test("extractCsrfFromCookie 正确提取 botbod_csrf 与兼容 Cookie 键", () => {
  assert.equal(extractCsrfFromCookie("a=1; botbod_csrf=tok_abc%2B123; theme=light"), "tok_abc+123");
  assert.equal(extractCsrfFromCookie("bb_csrf=tok_bb_456"), "tok_bb_456");
  assert.equal(extractCsrfFromCookie("other=1"), "");
  assert.equal(extractCsrfFromCookie(""), "");
});

test("所有写操作自动附带 credentials: same-origin 与 X-BotBod-CSRF 头并严格对齐后端契约", async () => {
  const calls = [];
  const cookieStr = "botbod_csrf=cookie_csrf_01";
  const api = createConsoleApi({
    baseUrl: "https://hub.botbod.invalid",
    getCookie: () => cookieStr,
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      if (url.endsWith("/api/console/bootstrap/status")) {
        return mockJsonResponse({
          initialized: false,
          authenticated: false,
          csrf_token: "fresh_csrf_from_status",
        });
      }
      if (url.endsWith("/api/console/bootstrap/init")) {
        return mockJsonResponse(
          { ok: true, initialized: true, csrf_token: "rotated_csrf_from_init" },
        );
      }
      return mockJsonResponse({ ok: true, sdk_token: "bbsdk_minted_12345" });
    },
  });

  // 1. GET bootstrap/status 获取并缓存 CSRF 令牌
  const status = await api.getAuthStatus();
  assert.equal(status.initialized, false);
  assert.equal(calls[0].url, "https://hub.botbod.invalid/api/console/bootstrap/status");
  assert.equal(calls[0].init.method, "GET");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.equal(calls[0].init.headers[CSRF_HEADER_NAME], undefined);

  // 2. POST bootstrap/init 自动携带 admin_password 与 CSRF 头，并捕获初始化后轮转的新令牌
  await api.setupHub({ hub_name: "Home Hub", admin_password: "StrongPassword123" });
  assert.equal(calls[1].url, "https://hub.botbod.invalid/api/console/bootstrap/init");
  assert.equal(calls[1].init.method, "POST");
  assert.equal(calls[1].init.credentials, "same-origin");
  assert.equal(calls[1].init.headers[CSRF_HEADER_NAME], "fresh_csrf_from_status");
  assert.deepEqual(JSON.parse(calls[1].init.body), {
    hub_name: "Home Hub",
    admin_password: "StrongPassword123",
    network_mode: "lan",
    public_base_url: "",
  });

  // 3. 后续写请求自动使用轮转后的最新 CSRF 令牌
  await api.testBot("coze");
  assert.equal(calls[2].url, "https://hub.botbod.invalid/api/console/bots/coze/test");
  assert.equal(calls[2].init.headers[CSRF_HEADER_NAME], "rotated_csrf_from_init");

  await api.provisionDevice({ device_name: "Desk Duck", board_id: "devkit", mode: "usb_serial" });
  assert.equal(calls[3].url, "https://hub.botbod.invalid/api/console/devices/provision");
  assert.equal(calls[3].init.headers[CSRF_HEADER_NAME], "rotated_csrf_from_init");
  assert.deepEqual(JSON.parse(calls[3].init.body), {
    device_name: "Desk Duck",
    board_id: "devkit",
    mode: "usb_serial",
  });

  await api.updateNetwork({ mode: "quick_tunnel", public_base_url: "https://demo.botbod.invalid" });
  assert.equal(calls[4].url, "https://hub.botbod.invalid/api/console/network/tunnel");
  assert.equal(calls[4].init.method, "PUT");
  assert.equal(calls[4].init.headers[CSRF_HEADER_NAME], "rotated_csrf_from_init");

  // 4. 独立新实例无内存缓存时自动从 Cookie 回退提取 CSRF
  const calls2 = [];
  const apiFromCookie = createConsoleApi({
    getCookie: () => cookieStr,
    fetchImpl: async (url, init) => {
      calls2.push({ url, init });
      return mockJsonResponse({ ok: true });
    },
  });
  await apiFromCookie.deleteDevice("node 1");
  assert.equal(calls2[0].url, "/api/console/devices/node%201");
  assert.equal(calls2[0].init.method, "DELETE");
  assert.equal(calls2[0].init.headers[CSRF_HEADER_NAME], "cookie_csrf_01");
});

test("testTts 同时兼容音频二进制 Blob 响应与后端 JSON 响应", async () => {
  const fakeBlob = { size: 128, type: "audio/wav" };
  const apiAudio = createConsoleApi({
    fetchImpl: async () => ({
      ok: true,
      status: 200,
      headers: { get: (k) => (k.toLowerCase() === "content-type" ? "audio/wav" : null) },
      async blob() { return fakeBlob; },
    }),
  });
  const res1 = await apiAudio.testTts({ text: "hello" });
  assert.equal(res1.kind, "audio");
  assert.equal(res1.blob, fakeBlob);

  const apiJson = createConsoleApi({
    fetchImpl: async () => mockJsonResponse({ ok: true, byte_length: 4096, mime_type: "audio/wav", detail: "语音合成试音通道正常" }),
  });
  const res2 = await apiJson.testTts({ text: "hello" });
  assert.equal(res2.ok, true);
  assert.equal(res2.byte_length, 4096);
});

test("错误结构化解析与 401 鉴权失效回调行为正确", async () => {
  let unauthorizedCount = 0;
  const api = createConsoleApi({
    onUnauthorized: () => { unauthorizedCount += 1; },
    fetchImpl: async (url) => {
      if (url.endsWith("/auth/login")) {
        return mockJsonResponse({ message: "管理员解锁口令不正确", code: "INVALID_PASSWORD" }, { status: 401 });
      }
      if (url.endsWith("/bots")) {
        return mockJsonResponse({ detail: "Session expired" }, { status: 401 });
      }
      if (url.endsWith("/routing")) {
        return mockJsonResponse(
          { detail: [{ loc: ["body", "voice_aliases"], msg: "invalid mapping" }] },
          { status: 422 },
        );
      }
      throw new TypeError("Failed to fetch");
    },
  });

  // 登录接口 401 不触发全局 onUnauthorized，保留错误细节
  await assert.rejects(api.login("wrong"), (err) => {
    assert.ok(err instanceof ConsoleApiError);
    assert.equal(err.status, 401);
    assert.equal(err.code, "INVALID_PASSWORD");
    assert.equal(err.message, "管理员解锁口令不正确");
    return true;
  });
  assert.equal(unauthorizedCount, 0);

  // 普通业务接口 401 触发 onUnauthorized
  await assert.rejects(api.getBots(), (err) => err.status === 401);
  assert.equal(unauthorizedCount, 1);

  // FastAPI 422 校验错误格式化
  await assert.rejects(api.updateRouting({}), (err) => {
    assert.equal(err.status, 422);
    assert.equal(err.message, "body.voice_aliases: invalid mapping");
    return true;
  });

  // 网络层异常转为 status=0 的 ConsoleApiError
  await assert.rejects(api.verifySecurityAudit(), (err) => {
    assert.equal(err.status, 0);
    assert.equal(err.code, "NETWORK_ERROR");
    return true;
  });
});

test("buildStreamWsUrl 与 createConsoleStream 断线指数退避重连及断开清理", async () => {
  assert.equal(
    buildStreamWsUrl({ locationObj: { protocol: "https:", host: "hub.botbod.invalid" } }),
    "wss://hub.botbod.invalid/api/console/stream",
  );
  assert.equal(
    buildStreamWsUrl({ baseUrl: "http://127.0.0.1:8080/" }),
    "ws://127.0.0.1:8080/api/console/stream",
  );

  const sockets = [];
  class FakeWebSocket {
    constructor(url) {
      this.url = url;
      this.listeners = new Map();
      this.closed = false;
      sockets.push(this);
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    emit(type, ev = {}) {
      for (const fn of this.listeners.get(type) ?? []) fn(ev);
    }
    close() {
      this.closed = true;
    }
  }

  const events = [];
  const statuses = [];
  const stream = createConsoleStream({
    baseUrl: "https://hub.botbod.invalid",
    WebSocketImpl: FakeWebSocket,
    minDelayMs: 15,
    maxDelayMs: 60,
    jitterRatio: 0,
    onEvent: (e) => events.push(e),
    onStatus: (s) => statuses.push(s),
  });

  stream.connect();
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0].url, "wss://hub.botbod.invalid/api/console/stream");
  sockets[0].emit("open");
  assert.equal(stream.getState(), "connected");

  sockets[0].emit("message", { data: JSON.stringify({ type: "turn", title: "智能体完成回复", summary: "你好" }) });
  assert.deepEqual(events, [{ type: "turn", title: "智能体完成回复", summary: "你好" }]);

  // 模拟断线触发指数退避重连
  sockets[0].emit("close");
  assert.equal(stream.getState(), "reconnecting");
  await new Promise((r) => setTimeout(r, 35));
  assert.equal(sockets.length, 2);

  // 二次未建连即断开，退避翻倍
  sockets[1].emit("close");
  const lastStatus = statuses[statuses.length - 1];
  assert.equal(lastStatus.attempt, 2);
  assert.equal(lastStatus.delayMs, 30);

  // 手动断开后彻底取消待触发定时器，不再新建连接
  stream.disconnect();
  assert.equal(stream.getState(), "disconnected");
  await new Promise((r) => setTimeout(r, 60));
  assert.equal(sockets.length, 2);
});

test("1.0 开源体验拼图新增控制面接口（隧道、话术、自定义 Bot、语音热切与真机试听）契约正确", async () => {
  const calls = [];
  const api = createConsoleApi({
    baseUrl: "https://hub.botbod.invalid",
    getCookie: () => "botbod_csrf=tok_1_0_csrf",
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return mockJsonResponse({ ok: true });
    },
  });

  await api.getTunnelStatus();
  assert.equal(calls[0].url, "https://hub.botbod.invalid/api/console/network/tunnel/status");
  assert.equal(calls[0].init.method, "GET");

  await api.startTunnel({ mode: "quick_tunnel" });
  assert.equal(calls[1].url, "https://hub.botbod.invalid/api/console/network/tunnel/start");
  assert.equal(calls[1].init.method, "POST");
  assert.equal(calls[1].init.headers[CSRF_HEADER_NAME], "tok_1_0_csrf");

  await api.stopTunnel({ reset_to_lan: true });
  assert.equal(calls[2].url, "https://hub.botbod.invalid/api/console/network/tunnel/stop");
  assert.equal(calls[2].init.method, "POST");

  await api.createMcpOnboarding({ target: "grok", token_mode: "static" });
  assert.equal(calls[3].url, "https://hub.botbod.invalid/api/console/mcp/onboarding");
  assert.equal(calls[3].init.method, "POST");
  assert.deepEqual(JSON.parse(calls[3].init.body), { target: "grok", token_mode: "static" });

  await api.createBot({ bot_id: "my-n8n", template_id: "generic-webhook", display_name: "My n8n" });
  assert.equal(calls[4].url, "https://hub.botbod.invalid/api/console/bots");
  assert.equal(calls[4].init.method, "POST");

  await api.deleteBot("my-n8n");
  assert.equal(calls[5].url, "https://hub.botbod.invalid/api/console/bots/my-n8n");
  assert.equal(calls[5].init.method, "DELETE");

  await api.getMedia();
  assert.equal(calls[6].url, "https://hub.botbod.invalid/api/console/media");
  assert.equal(calls[6].init.method, "GET");

  await api.testTts({ text: "测试真机", target: "device", node_id: "node-1", volume_pct: 80 });
  assert.equal(calls[7].url, "https://hub.botbod.invalid/api/console/media/test-tts");
  assert.deepEqual(JSON.parse(calls[7].init.body), {
    text: "测试真机",
    target: "device",
    node_id: "node-1",
    volume_pct: 80,
  });

  await api.getNorthbridgeRecipes();
  assert.equal(calls[8].url, "https://hub.botbod.invalid/api/console/northbridge/recipes");
  assert.equal(calls[8].init.method, "GET");

  await api.discoverLocalBots();
  assert.equal(calls[9].url, "https://hub.botbod.invalid/api/console/northbridge/discover");
  assert.equal(calls[9].init.method, "GET");

  await api.sniffBotUrl({ url: "http://127.0.0.1:18789" });
  assert.equal(calls[10].url, "https://hub.botbod.invalid/api/console/northbridge/sniff");
  assert.equal(calls[10].init.method, "POST");
  assert.equal(calls[10].init.headers[CSRF_HEADER_NAME], "tok_1_0_csrf");

  await api.greetBot("openclaw-bot", { speak_on_device: true });
  assert.equal(calls[11].url, "https://hub.botbod.invalid/api/console/bots/openclaw-bot/greet");
  assert.equal(calls[11].init.method, "POST");
  assert.equal(calls[11].init.headers[CSRF_HEADER_NAME], "tok_1_0_csrf");

  await api.getWardrobeCatalog();
  assert.equal(calls[12].url, "https://hub.botbod.invalid/api/console/wardrobe/catalog");
  assert.equal(calls[12].init.method, "GET");

  await api.getDeviceWardrobe("bb 175c/01");
  assert.equal(calls[13].url, "https://hub.botbod.invalid/api/console/devices/bb%20175c%2F01/wardrobe");
  assert.equal(calls[13].init.method, "GET");

  await api.updateDeviceWardrobe("bb-175c-01", { head: "santa", effect: "snow" });
  assert.equal(calls[14].url, "https://hub.botbod.invalid/api/console/devices/bb-175c-01/wardrobe");
  assert.equal(calls[14].init.method, "PUT");
  assert.equal(calls[14].init.headers[CSRF_HEADER_NAME], "tok_1_0_csrf");
  assert.deepEqual(JSON.parse(calls[14].init.body), { head: "santa", effect: "snow" });
});

test("buildStreamWsUrl 与 createConsoleStream 支持 lang 查询参数及无断连在线切语 set_lang", () => {
  assert.equal(
    buildStreamWsUrl({ baseUrl: "https://hub.botbod.invalid", lang: "en" }),
    "wss://hub.botbod.invalid/api/console/stream?lang=en",
  );
  assert.equal(
    buildStreamWsUrl({ baseUrl: "http://127.0.0.1:8080", lang: "zh-CN" }),
    "ws://127.0.0.1:8080/api/console/stream?lang=zh-CN",
  );

  const sockets = [];
  class FakeLangSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this.sent = [];
      this.listeners = new Map();
      sockets.push(this);
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    emit(type, ev = {}) {
      for (const fn of this.listeners.get(type) ?? []) fn(ev);
    }
    send(payload) {
      this.sent.push(JSON.parse(payload));
    }
    close() {}
  }

  let activeLang = "zh-CN";
  const stream = createConsoleStream({
    baseUrl: "http://127.0.0.1:8080",
    WebSocketImpl: FakeLangSocket,
    getLanguage: () => activeLang,
  });

  stream.connect();
  assert.equal(sockets.length, 1);
  assert.equal(sockets[0].url, "ws://127.0.0.1:8080/api/console/stream?lang=zh-CN");
  sockets[0].emit("open");
  assert.deepEqual(sockets[0].sent, [{ type: "set_lang", lang: "zh-CN" }]);

  activeLang = "en";
  assert.equal(stream.setLang("en"), true);
  assert.equal(sockets.length, 1, "切语不得断开重建 WebSocket");
  assert.deepEqual(sockets[0].sent[1], { type: "set_lang", lang: "en" });
  stream.disconnect();
});

test("第二/三/四阶段演进接口自动携带 CSRF 与语言头并正确编码路径参数", async () => {
  const calls = [];
  const api = createConsoleApi({
    baseUrl: "https://hub.botbod.invalid",
    getCookie: () => "botbod_csrf=evo_csrf_99",
    getLanguage: () => "zh-CN",
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return mockJsonResponse({ ok: true });
    },
  });

  await api.getEvolutionOverview();
  assert.equal(calls[0].url, "https://hub.botbod.invalid/api/console/evolution/overview");
  assert.equal(calls[0].init.method, "GET");

  await api.setPlayoutBuffer({ node_id: "screen-1", prebuf_ms: 120 });
  assert.equal(calls[1].url, "https://hub.botbod.invalid/api/console/evolution/playout/buffer");
  assert.equal(calls[1].init.method, "POST");
  assert.equal(calls[1].init.headers[CSRF_HEADER_NAME], "evo_csrf_99");

  await api.toggleRule("rule/1", "pause");
  assert.equal(
    calls[2].url,
    "https://hub.botbod.invalid/api/console/evolution/rules/rule%2F1/toggle?action=pause",
  );
  assert.equal(calls[2].init.headers[CSRF_HEADER_NAME], "evo_csrf_99");

  await api.queryJobFollowup({ query: "build 42", bot_id: "bot-b", node_id: "screen-1" });
  assert.equal(
    calls[3].url,
    "https://hub.botbod.invalid/api/console/evolution/jobs/followup?query=build+42&bot_id=bot-b&node_id=screen-1",
  );

  await api.deleteLongMemory("mem_01");
  assert.equal(calls[4].url, "https://hub.botbod.invalid/api/console/evolution/memories/mem_01");
  assert.equal(calls[4].init.method, "DELETE");
  assert.equal(calls[4].init.headers[CSRF_HEADER_NAME], "evo_csrf_99");
});
