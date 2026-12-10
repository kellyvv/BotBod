# BBP-Lite/1.0 4G 轻终端纯 C99 协议核

本目录提供面向 4G Cat.1 蜂窝模组与低功耗微控制器的 **BBP-Lite/1.0** 纯 C99 硬件无关协议核。模块完全基于零动态堆分配实现，无第三方外部依赖，可在 `-std=c99 -Wall -Wextra -Werror -pedantic` 下零警告编译。

## 核心能力

1. **控制信封编解码（`bbp_codec.h` / `bbp_json.h`）**
   - 完整实现顶层六键信封（`version: "1.0"`、`type`、`id`、`ts`、`seq`、`payload`）与 6 组共 16 种控制原语，支持任意 JSON 键顺序与安全跳过未知扩展字段。
   - 内置无堆分配流式 RFC 8259 JSON 解析游标与转义写入器：拦截截断 JSON、空串、尾随非空白字符、孤立 UTF-16 代理项、未转义控制符、深度超限（默认最大深度 `16`）及 `uint64_t` 整数溢出。
   - 运行时严格按 **UTF-8 字节数** 校验并拦截超限文本（`guide <= 4096` 字节、`actions[].label <= 191` 字节、`options[] <= 191` 字节）。
2. **16 字节大端二进制音频帧头（`bbp_audio.h`）**
   - 严格对应 `>2sBBBBHII` 网络字节序：魔数 `0x42 0x42`、版本 `1`、`end_of_stream` 与 `offline_replay` 标志位、保留位零值检查、`opus`/`lc3`/`pcm16le` 编码、四档采样率与帧长、负载上限 `16384` 字节以及整帧 `16 + payload_len` 长度断言。
3. **断网离线防丢环形队列与会话状态辅助（`bbp_queue.h` / `bbp_client.h`）**
   - 容量满时严禁覆盖旧报文，精确返回 `BBP_ERR_QUEUE_FULL` 并递增 `overflow_count`。
   - 通过 `bbp_queue_peek_for_send` 锁定待确认队头；半途断网调用 `bbp_queue_reset_in_flight` 保留原队头可按严格 FIFO 顺序重发；仅在收到确认调用 `bbp_queue_ack_head` 后弹出并回收计数与占用字节。
   - 审批构造器在超期或重放 `nonce_token` 时自动执行故障闭锁，统一归约为 `deny`。

## 内存与栈安全约定

- 协议核全库禁止调用 `malloc`/`calloc`/`realloc`/`free`。
- `bbp_envelope_t` 结构包含完整文本与载荷定长缓冲区（约 66 KiB，默认配置下为 `67184` 字节），协议核函数内部严禁在栈上分配该结构体，调用方应将其声明在静态存储区或全局缓冲区中并传递指针。
- 可通过编译宏覆盖默认缓冲尺寸，例如 `-DBBP_QUEUE_MAX_ITEM_BYTES=4608` 或调整 `BBP_TURN_TEXT_BUF_SIZE`。

## 构建与验证命令

在仓库根目录执行：

```bash
# 1. 严格 C99 编译、ASan/UBSan 内存安全单测与命令行冒烟检查
make -C firmware/bbp-lite-4g clean && make -C firmware/bbp-lite-4g test

# 2. CMake + CTest（开启 Sanitizer）
cmake -S firmware/bbp-lite-4g -B firmware/bbp-lite-4g/build/cmake -DBBP_ENABLE_SANITIZERS=ON
cmake --build firmware/bbp-lite-4g/build/cmake
ctest --test-dir firmware/bbp-lite-4g/build/cmake --output-on-failure

# 3. 主机侧 Schema 与确定性测试向量自动对拍
.venv/bin/python -m pytest firmware/bbp-lite-4g/tests -v
```

## 主机侧命令行工具（`build/bbp_cli`）

- `build/bbp_cli emit-all-primitives`：按行输出全部 16 种控制原语 JSON 示例。
- `build/bbp_cli emit-manifest` / `emit-turn-start`：生成指定参数的上行控制帧。
- `build/bbp_cli validate-envelope`：从标准输入读取 JSON 控制帧执行严格解码校验。
- `build/bbp_cli emit-audio-header` / `decode-audio-header <32位十六进制>`：打包或解包 16 字节大端音频帧头。
- `build/bbp_cli simulate-offline --capacity 3 --push 5`：模拟断网满队列溢拒与半途重连防丢重发。
