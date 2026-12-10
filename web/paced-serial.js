// Web Serial 串口分片限速模块
// 针对无硬件流控的 USB 转串口芯片（如 SenseCAP Watcher 上的 CH342），
// 记录打开端口时的波特率，在写流时按 chunk 切片并在每次写入后按 factor 倍传输时长暂停等待，随后即时释放流锁。

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function installPacedSerial(SerialPortClass) {
  const proto = SerialPortClass.prototype;
  const writable = Object.getOwnPropertyDescriptor(proto, "writable");
  const open = proto.open;
  const baudRates = new WeakMap();
  const paced = new WeakMap();
  let pacing = null;

  proto.open = function (options) {
    baudRates.set(this, options.baudRate);
    return open.call(this, options);
  };

  Object.defineProperty(proto, "writable", {
    configurable: true,
    get() {
      const real = writable.get.call(this);
      if (!pacing || !real) return real;
      let stream = paced.get(real);
      if (!stream) {
        const port = this;
        const withWriter = async (fn) => {
          const writer = real.getWriter();
          try {
            await fn(writer);
          } finally {
            writer.releaseLock();
          }
        };
        stream = new WritableStream({
          write: (data) =>
            withWriter(async (writer) => {
              const { chunk: size, factor } = pacing;
              const bytes = new Uint8Array(data);
              for (let i = 0; i < bytes.length; i += size) {
                const chunk = bytes.slice(i, i + size);
                await writer.write(chunk);
                await sleep(Math.ceil((chunk.length * 10 * 1000 * factor) / (baudRates.get(port) || 115200)));
              }
            }),
          close: () => withWriter((writer) => writer.close()),
          abort: (reason) => real.abort(reason),
        });
        paced.set(real, stream);
      }
      return stream;
    },
  });

  return {
    set(settings) {
      pacing = settings ? { chunk: settings.chunk, factor: settings.factor } : null;
    },
  };
}
