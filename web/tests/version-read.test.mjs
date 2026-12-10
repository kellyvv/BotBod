// 写前/写后版本回读、端口关闭竞态重试与异常保护单元测试

import assert from "node:assert/strict";
import test from "node:test";

import { readGadgetVersion } from "../version-read.js";

function port(failures = 0, errorName = "InvalidStateError") {
  let controller;
  const p = {
    calls: 0, writes: [], signals: [], closes: 0,
    readable: null, writable: null,
    async open() {
      this.calls++;
      if (this.calls <= failures) {
        throw new DOMException("The port is already open.", errorName);
      }
      this.readable = new ReadableStream({ start(c) { controller = c; } });
      this.writable = new WritableStream({
        write(value) {
          p.writes.push(new TextDecoder().decode(value));
          controller.enqueue(new TextEncoder().encode("@version 1.2.3\n"));
        },
      });
    },
    async setSignals(signals) { this.signals.push(signals); },
    async close() {
      this.closes++;
      this.readable = this.writable = null;
    },
  };
  return p;
}

test("端口异步关闭过程中遭遇 InvalidStateError 时可在限时内重试成功", async () => {
  const p = port(2);
  const found = await readGadgetVersion(p, { firstAskMs: 0, timeoutMs: 3000, openRetryMs: 1 });
  assert.deepEqual(found, { version: "1.2.3", source: "answer" });
  assert.equal(p.calls, 3);
  assert.deepEqual(p.writes, ["\n>version\n"]);
  assert.equal(p.closes, 1);
  assert.deepEqual(p.signals, [{ dataTerminalReady: false, requestToSend: false }]);
});

test("权限或 I/O 失败不重试且不关闭其他持有者的串口", async () => {
  for (const name of ["SecurityError", "NetworkError"]) {
    const p = port(1, name);
    await assert.rejects(readGadgetVersion(p, { firstAskMs: 0, timeoutMs: 3000 }), /Couldn't open the port/);
    assert.equal(p.calls, 1);
    assert.equal(p.closes, 0);
    assert.equal(p.writes.length, 0);
  }
});

test("不等待被其他读取方持有的已打开端口", async () => {
  const p = port();
  await p.open();
  p.open = async () => {
    p.calls++;
    throw new DOMException("The port is already open.", "InvalidStateError");
  };
  await assert.rejects(readGadgetVersion(p, { firstAskMs: 0, timeoutMs: 3000 }), /Couldn't open the port/);
  assert.equal(p.calls, 2);
  assert.equal(p.closes, 0);
  assert.equal(p.writes.length, 0);
  await p.readable.cancel();
  await p.writable.close();
});

test("端口持续繁忙时在限定时间内失败退出", async () => {
  const p = port(Infinity);
  const started = Date.now();
  await assert.rejects(readGadgetVersion(p, { openTimeoutMs: 30, openRetryMs: 5 }), /Couldn't open the port/);
  assert.ok(p.calls > 1);
  assert.ok(Date.now() - started >= 30);
  assert.ok(Date.now() - started < 1000);
  assert.equal(p.closes, 0);
  assert.equal(p.writes.length, 0);
});
