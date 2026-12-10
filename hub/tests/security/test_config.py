"""HubConfig 配置优先级、环境变量解析、故障闭锁与脱敏输出单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

import botbod_hub
from botbod_hub.config import ConfigError, HubConfig, load_config


def test_package_root_exports() -> None:
    assert botbod_hub.__version__ == "0.1.0"
    cfg = botbod_hub.load_config(env={})
    assert cfg.http_host == "127.0.0.1"
    assert cfg.http_port == 8080


def test_config_priority_overrides_over_env_over_file(tmp_path: Path) -> None:
    cfg_file = tmp_path / "hub.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "http_host": "0.0.0.0",
                "http_port": 9001,
                "mcp_port": 9002,
                "dnd_enabled": False,
                "approval_timeout_s": 12.5,
                "camera_authorized_nodes": ["node-a", "node-b"],
                "bots": {"default": "grok-bot"},
            }
        ),
        encoding="utf-8",
    )

    env = {
        "BOTBOD_CONFIG_FILE": str(cfg_file),
        "BOTBOD_HTTP_PORT": "9101",
        "BOTBOD_DND_ENABLED": "true",
        "BOTBOD_CAMERA_AUTHORIZED_NODES": "node-c,node-d",
        "BOTBOD_MEDIA_STUB_MODE": "deterministic-v2",
        "BOTBOD_DISABLE_PUBLIC_ENDPOINTS": "1",
        "BOTBOD_OAUTH_SHARED_SECRET": "oauth-secret-xyz",
        "BOTBOD_PROVISIONING_HMAC_SECRET": "hmac-secret-123",
        "BOTBOD_OAUTH_PUBLIC_KEY": "pub-pem-placeholder",
    }

    cfg = load_config(env=env, overrides={"mcp_port": 9202})
    assert cfg.config_file == cfg_file
    assert cfg.http_host == "0.0.0.0"
    assert cfg.http_port == 9101
    assert cfg.mcp_port == 9202
    assert cfg.dnd_enabled is True
    assert cfg.approval_timeout_s == 12.5
    assert cfg.camera_authorized_nodes == frozenset({"node-c", "node-d"})
    assert cfg.media_stub_mode == "deterministic-v2"
    assert cfg.media_stub_enabled is True
    assert cfg.disable_public_endpoints is True
    assert cfg.extra_sections["bots"] == {"default": "grok-bot"}


def test_config_json_and_tls_fields(tmp_path: Path) -> None:
    cert = tmp_path / "server.crt"
    key = tmp_path / "server.key"
    ca = tmp_path / "ca.crt"
    cfg_json = tmp_path / "hub.json"
    cfg_json.write_text(
        json.dumps(
            {
                "tls_cert_path": str(cert),
                "tls_key_path": str(key),
                "tls_ca_path": str(ca),
                "camera_authorized_nodes": '["cam-01", "cam-02"]',
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(cfg_json, env={})
    assert cfg.tls_enabled is True
    assert cfg.tls_ca_path == ca
    assert cfg.camera_authorized_nodes == frozenset({"cam-01", "cam-02"})


def test_config_redacted_dict_and_repr_hide_secrets() -> None:
    cfg = load_config(
        env={
            "BOTBOD_PROVISIONING_HMAC_SECRET": "super-hmac-secret",
            "BOTBOD_OAUTH_SHARED_SECRET": "super-oauth-shared",
            "BOTBOD_OAUTH_PUBLIC_KEY": "super-oauth-pub",
        }
    )
    redacted = cfg.redacted_dict()
    assert redacted["provisioning_hmac_secret"] == "<redacted:len=17>"
    assert redacted["oauth_shared_secret"] == "<redacted:len=18>"
    assert redacted["oauth_public_key"] == "<redacted:len=15>"

    repr_str = repr(cfg)
    for raw_secret in ("super-hmac-secret", "super-oauth-shared", "super-oauth-pub"):
        assert raw_secret not in repr_str


def test_config_fail_closed_on_invalid_inputs(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.yaml", env={})

    bad_ext = tmp_path / "config.toml"
    bad_ext.write_text("a = 1", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad_ext, env={})

    non_mapping = tmp_path / "list.json"
    non_mapping.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(non_mapping, env={})

    with pytest.raises(ConfigError):
        load_config(env={"BOTBOD_APPROVAL_TIMEOUT_S": "0"})

    with pytest.raises(ConfigError):
        load_config(env={"BOTBOD_TLS_CERT_PATH": str(tmp_path / "only_cert.pem")})


def test_config_rejects_non_finite_floats_and_overflow(tmp_path: Path) -> None:
    # 1. 环境变量注入 inf / -inf / nan
    for bad_val in ("inf", "-inf", "nan", "NaN", "Infinity"):
        with pytest.raises(ConfigError):
            load_config(env={"BOTBOD_APPROVAL_TIMEOUT_S": bad_val})
        with pytest.raises(ConfigError):
            load_config(env={"BOTBOD_CARD_RATE_WINDOW_S": bad_val})

    # 2. YAML 注入 .inf / .nan
    bad_yaml = tmp_path / "nonfinite.yaml"
    bad_yaml.write_text("approval_timeout_s: .inf\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad_yaml, env={})

    bad_yaml.write_text("card_rate_window_s: .nan\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(bad_yaml, env={})

    # 3. 直接构造 HubConfig 传入非有限浮点数
    with pytest.raises(ValidationError):
        HubConfig(approval_timeout_s=float("inf"))
    with pytest.raises(ValidationError):
        HubConfig(card_rate_window_s=float("nan"))


def test_config_redacted_dict_masks_extra_sections_recursively(tmp_path: Path) -> None:
    webhook_secret = "whsec_" + "realWebhookSecret123456"
    api_key = "sk-" + "realOpenAiKey9999"
    bearer_tok = "Bearer bbdt_abcSecretToken01"
    cfg_file = tmp_path / "secrets.yaml"
    cfg_file.write_text(
        yaml.safe_dump(
            {
                "bots": {
                    "grok": {"webhook_secret": webhook_secret, "DATA_B64": "YWJjZA=="},
                },
                "adapters": {
                    "dots": {"api_key": api_key, "authorization": bearer_tok},
                },
            }
        ),
        encoding="utf-8",
    )

    base_sections = load_config(cfg_file, env={}).extra_sections
    cfg = load_config(
        cfg_file,
        env={},
        overrides={"extra_sections": {**base_sections, "p": tmp_path}},
    )
    redacted = cfg.redacted_dict()
    serialized = json.dumps(redacted, ensure_ascii=False)

    assert webhook_secret not in serialized
    assert api_key not in serialized
    assert "bbdt_abcSecretToken01" not in serialized
    assert "YWJjZA==" not in serialized
    assert "DATA_B64" not in serialized
    assert redacted["extra_sections"]["bots"]["grok"]["webhook_secret"] == "***"
    assert redacted["extra_sections"]["bots"]["grok"]["data_len"] == 4
    assert redacted["extra_sections"]["adapters"]["dots"]["api_key"] == "***"
    # 确认原 cfg.extra_sections 未被原地篡改
    assert cfg.extra_sections["bots"]["grok"]["webhook_secret"] == webhook_secret


def test_config_yaml_safe_load_blocks_malicious_tags_and_bad_nodes(tmp_path: Path) -> None:
    # 1. 恶意 YAML 标签应被 safe_load 拦截并转为 ConfigError
    evil_yaml = tmp_path / "evil.yaml"
    evil_yaml.write_text(
        'http_host: !!python/object/apply:os.system ["echo hacked"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(evil_yaml, env={})

    # 2. 整型配置拒绝浮点数截断或 .inf 溢出
    float_port_yaml = tmp_path / "float_port.yaml"
    float_port_yaml.write_text("http_port: 8080.9\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(float_port_yaml, env={})

    inf_port_yaml = tmp_path / "inf_port.yaml"
    inf_port_yaml.write_text("http_port: .inf\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(inf_port_yaml, env={})

    # 3. 授权节点数组禁止混入 null / bool / 非字符串并静默转串
    with pytest.raises(ConfigError):
        load_config(env={"BOTBOD_CAMERA_AUTHORIZED_NODES": '["node-a", null, true]'})
    with pytest.raises(ConfigError):
        load_config(env={}, overrides={"camera_authorized_nodes": ["node-a", 123]})

    # 4. 拒绝误传 JSON 对象或非节点集合字面量，同时兼容正常逗号分隔与单节点名
    for bad_nodes in ('{"a": 1}', "{bad", "null", "true", "false", "NULL", "True"):
        with pytest.raises(ConfigError):
            load_config(env={"BOTBOD_CAMERA_AUTHORIZED_NODES": bad_nodes})

    assert (
        load_config(
            env={"BOTBOD_CAMERA_AUTHORIZED_NODES": "node-a"}
        ).camera_authorized_nodes
        == frozenset({"node-a"})
    )
    assert (
        load_config(
            env={"BOTBOD_CAMERA_AUTHORIZED_NODES": "node-a, node-b"}
        ).camera_authorized_nodes
        == frozenset({"node-a", "node-b"})
    )
    assert (
        load_config(env={"BOTBOD_CAMERA_AUTHORIZED_NODES": "*"}).camera_authorized_nodes
        == frozenset({"*"})
    )
