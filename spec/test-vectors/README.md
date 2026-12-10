# 跨语言纯自主确定性测试向量与验证套件

本目录承载 BotBod 全自主协议族的跨语言确定性测试向量生成、逐字节校验及自动化回归套件，确保 Python 自托管中枢、C99 轻终端核、原生 ESP32-S3 固件、原生 Zephyr 蓝牙挂件与手机伴侣中继核之间保持严格的二进制与语义一致性。

## 目录结构

```text
spec/test-vectors/
├── README.md                              # 本说明文档
├── generator.py                           # 确定性向量生成（--write）与一致校验（--check）
├── vectors/                               # 实时运算生成的确定性 JSON 向量文件
│   ├── bbp_lite_primitives.json           # BBP-Lite/1.0 六组 16 种核心原语与 16 字节大端音频帧头
│   ├── bbp_lite_extensions.json           # BBP-Lite/1.0 自主设备配网与富终端扩展（语音/列表/隧道/报错）
│   ├── bbp_ble_frames.json                # BBP-BLE/1.0 自主蓝牙空口帧、HKDF 证明与 AES-GCM 会话密封
│   ├── adapter_abi_cases.json             # Adapter-ABI/1.0 清单、六接口、生命周期事件与错误码
│   ├── mcp_physical_cases.json            # MCP-Physical/1.0 六大工具与物理安全拒绝反例
│   └── audit_ledger_chain.json            # 防篡改哈希链账本多行正例与篡改/断链反例
└── tests/                                 # pytest 自动化校验套件
    ├── test_schemas_and_contracts.py
    ├── test_bbp_lite_vectors.py
    ├── test_bbp_ble_vectors.py
    ├── test_adapter_and_mcp_vectors.py
    └── test_audit_ledger_vectors.py
```

## 运行方式

```bash
# 只读核验全部确定性向量与实时计算 100% 一致
.venv/bin/python spec/test-vectors/generator.py --check

# 更新契约样本后重新生成全部向量文件
.venv/bin/python spec/test-vectors/generator.py --write

# 运行全套 spec 校验测试
.venv/bin/pytest spec -v
```
