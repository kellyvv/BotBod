"""BotBod 北桥自动发现引擎：本机 CLI 代理扫描、本地端口探活与智能地址嗅探（Paste Anything）。"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from botbod_hub.i18n import t
from botbod_hub.northbridge.drivers.a2a import fetch_agent_card
from botbod_hub.northbridge.drivers.base import is_loopback_url, validate_http_url
from botbod_hub.northbridge.recipes import DRIVER_METADATA
from botbod_hub.security.net_guard import (
    DnsResolverFn,
    NetGuardError,
    default_dns_resolver,
    is_public_routable_ip,
    summarize_url_for_audit,
)
from botbod_hub.security.redaction import mask_secrets

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_IPV4_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CLOUD_STRICT_SSRF_RECIPES = frozenset({"coze-api", "coze", "gemini-direct"})
_LAN_CAPABLE_CATALOG_RECIPES = frozenset(
    {"openclaw", "openai-compatible", "open-webui", "fastgpt", "ollama"}
)
_UNSUPPORTED_CATALOG_RECIPES = frozenset(
    {
        "dify",
        "n8n",
        "a2a-agent",
        "satori",
        "telegram",
        "slack",
        "discord",
        "feishu",
        "dingtalk",
        "claude-code",
        "codex-cli",
        "gemini-cli",
        "openclaw-acp",
        "claude-channel",
        "grok-mcp",
        "chatgpt-mcp",
        "openai-dots-mcp",
        "local-companion",
        "skydive-mac",
        "generic-webhook",
        "im-socket",
        "grok-bot",
        "muse-gadget",
        "openai-dots",
        "bytedance-xiaodou",
    }
)


def _driver_short_label(driver_id: str, lang: str | None) -> str:
    key = f"northbridge.driver.{driver_id}.short_label"
    translated = t(key, lang=lang)
    if translated != key:
        return translated
    return str(DRIVER_METADATA.get(driver_id, {}).get("short_label", driver_id))


_CLI_PROBES: tuple[dict[str, Any], ...] = (
    {
        "id": "claude-code",
        "recipe_id": "claude-code",
        "driver": "acp-local",
        "binary": "claude",
        "name_key": "northbridge.discover.cli.claude-code.name",
        "desc_key": "northbridge.discover.cli.claude-code.desc",
        "prefill": {"command": "claude", "protocol_mode": "acp"},
    },
    {
        "id": "codex-cli",
        "recipe_id": "codex-cli",
        "driver": "acp-local",
        "binary": "codex",
        "name_key": "northbridge.discover.cli.codex-cli.name",
        "desc_key": "northbridge.discover.cli.codex-cli.desc",
        "prefill": {"command": "codex", "protocol_mode": "acp"},
    },
    {
        "id": "gemini-cli",
        "recipe_id": "gemini-cli",
        "driver": "acp-local",
        "binary": "gemini",
        "name_key": "northbridge.discover.cli.gemini-cli.name",
        "desc_key": "northbridge.discover.cli.gemini-cli.desc",
        "prefill": {"command": "gemini", "protocol_mode": "acp"},
    },
    {
        "id": "openclaw-acp",
        "recipe_id": "openclaw-acp",
        "driver": "acp-local",
        "binary": "openclaw",
        "name_key": "northbridge.discover.cli.openclaw-acp.name",
        "desc_key": "northbridge.discover.cli.openclaw-acp.desc",
        "prefill": {"command": "openclaw", "args": "acp", "protocol_mode": "acp"},
    },
)

_LOCAL_PORT_PROBES: tuple[dict[str, Any], ...] = (
    {
        "id": "openclaw-local",
        "recipe_id": "openclaw",
        "driver": "http-declarative",
        "name_key": "northbridge.discover.port.openclaw-local.name",
        "desc_key": "northbridge.discover.port.openclaw-local.desc",
        "base_url": "http://127.0.0.1:18789",
        "probe_paths": ("/health", "/v1/models"),
        "method": "GET",
    },
    {
        "id": "ollama-local",
        "recipe_id": "ollama",
        "driver": "http-declarative",
        "name_key": "northbridge.discover.port.ollama-local.name",
        "desc_key": "northbridge.discover.port.ollama-local.desc",
        "base_url": "http://127.0.0.1:11434",
        "probe_paths": ("/api/tags", "/v1/models"),
        "method": "GET",
    },
    {
        "id": "open-webui-local",
        "recipe_id": "open-webui",
        "driver": "http-declarative",
        "name_key": "northbridge.discover.port.open-webui-local.name",
        "desc_key": "northbridge.discover.port.open-webui-local.desc",
        "base_url": "http://127.0.0.1:3000",
        "probe_paths": ("/api/config",),
        "method": "GET",
    },
    {
        "id": "n8n-local",
        "recipe_id": "n8n",
        "driver": "http-declarative",
        "name_key": "northbridge.discover.port.n8n-local.name",
        "desc_key": "northbridge.discover.port.n8n-local.desc",
        "base_url": "http://127.0.0.1:5678",
        "probe_paths": ("/healthz",),
        "method": "GET",
    },
    {
        "id": "satori-local",
        "recipe_id": "satori",
        "driver": "im-gateway",
        "name_key": "northbridge.discover.port.satori-local.name",
        "desc_key": "northbridge.discover.port.satori-local.desc",
        "base_url": "http://127.0.0.1:5140",
        "probe_paths": ("/v1/login.get",),
        "method": "POST",
    },
)


def _slugify_bot_id(name: str, fallback: str = "custom-bot") -> str:
    """将任意智能体名称规范化为合法的 3..64 位小写连字符 bot_id。"""
    cleaned = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    if len(cleaned) < 3:
        cleaned = fallback
    return cleaned[:64]


def _extract_models_from_payload(parsed: Any) -> list[str]:
    """从 /v1/models 或 Ollama /api/tags 响应中提取模型名称列表。"""
    models: list[str] = []
    if not isinstance(parsed, Mapping):
        return models
    raw_data = parsed.get("data")
    if isinstance(raw_data, Sequence) and not isinstance(raw_data, (str, bytes)):
        for item in raw_data[:20]:
            if isinstance(item, Mapping) and item.get("id"):
                models.append(str(item["id"]))
    raw_models = parsed.get("models")
    if isinstance(raw_models, Sequence) and not isinstance(raw_models, (str, bytes)):
        for item in raw_models[:20]:
            if isinstance(item, Mapping) and (item.get("name") or item.get("model")):
                models.append(str(item.get("name") or item.get("model")))
    # 去重保序
    seen: set[str] = set()
    unique: list[str] = []
    for m in models:
        if m not in seen:
            seen.add(m)
            unique.append(m)
    return unique


@dataclass
class DiscoveredBotCandidate:
    """自动发现到的即用型本机或局域网 Bot 候选卡片。"""

    id: str
    recipe_id: str
    driver: str
    kind: str  # "cli" | "local_service"
    display_name: str
    description: str
    detected_detail: str
    suggested_bot_id: str
    prefill: dict[str, Any] = field(default_factory=dict)
    models: list[str] = field(default_factory=list)

    def to_dict(self, *, lang: str | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "recipe_id": self.recipe_id,
            "driver": self.driver,
            "driver_label": _driver_short_label(self.driver, lang),
            "kind": self.kind,
            "display_name": self.display_name,
            "description": self.description,
            "detected_detail": self.detected_detail,
            "suggested_bot_id": self.suggested_bot_id,
            "prefill": dict(self.prefill),
            "models": list(self.models),
        }


async def discover_local_bots(
    *,
    which_fn: Callable[[str], str | None] | None = None,
    http_client: httpx.AsyncClient | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    port_probes: Sequence[Mapping[str, Any]] | None = None,
    probe_timeout_s: float = 0.45,
    lang: str | None = None,
) -> dict[str, Any]:
    """静默并发扫描本机已安装的自主 CLI 代理与本地常用 Bot 服务端口。"""
    finder = which_fn or shutil.which
    candidates: list[DiscoveredBotCandidate] = []

    # 1. 本机 CLI 代理发现（毫秒级，零网络开销）
    for item in _CLI_PROBES:
        found_path = finder(str(item["binary"]))
        if found_path:
            candidates.append(
                DiscoveredBotCandidate(
                    id=str(item["id"]),
                    recipe_id=str(item["recipe_id"]),
                    driver=str(item["driver"]),
                    kind="cli",
                    display_name=t(str(item["name_key"]), lang=lang),
                    description=t(str(item["desc_key"]), lang=lang),
                    detected_detail=t(
                        "northbridge.discover.cli.detail", lang=lang, path=found_path
                    ),
                    suggested_bot_id=str(item["recipe_id"]),
                    prefill=dict(item["prefill"]),
                )
            )

    # 2. 本机常见服务端口并发短超时探活
    active_probes = list(port_probes) if port_probes is not None else list(_LOCAL_PORT_PROBES)
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        transport=http_transport,
        timeout=httpx.Timeout(probe_timeout_s, connect=probe_timeout_s),
        trust_env=False,
    )

    def _matches_local_service_signature(
        recipe_id: str, resp: httpx.Response, parsed: Any
    ) -> bool:
        """按状态码与响应特征严格判定本机服务身份，彻底杜绝 404/无关端口误报。"""
        if (
            resp.status_code == 404
            or resp.status_code >= 500
            or (resp.status_code >= 400 and resp.status_code not in {401, 403})
        ):
            return False
        body_low = (resp.text or "").lower()
        if recipe_id == "ollama":
            return resp.status_code == 200 and isinstance(parsed, Mapping) and (
                isinstance(parsed.get("models"), list) or isinstance(parsed.get("data"), list)
            )
        if recipe_id == "openclaw":
            if resp.status_code in {401, 403}:
                return "openclaw" in body_low or "unauthorized" in body_low
            return resp.status_code == 200 and (
                "openclaw" in body_low
                or (isinstance(parsed, Mapping) and isinstance(parsed.get("data"), list))
            )
        if recipe_id == "open-webui":
            if resp.status_code != 200 or not isinstance(parsed, Mapping):
                return False
            return any(k in parsed for k in ("name", "version", "default_models", "features")) and (
                "open webui" in body_low or "default_models" in parsed or "features" in parsed
            )
        if recipe_id == "n8n":
            return resp.status_code == 200 and (
                (isinstance(parsed, Mapping) and str(parsed.get("status") or "").lower() == "ok")
                or "n8n" in body_low
            )
        if recipe_id == "satori":
            if resp.status_code in {200, 401}:
                return (
                    isinstance(parsed, Mapping)
                    and any(k in parsed for k in ("platform", "self_id", "user", "status"))
                ) or "satori" in body_low
            return False
        return resp.status_code == 200

    async def _probe_one(spec: Mapping[str, Any]) -> DiscoveredBotCandidate | None:
        base_url = str(spec["base_url"]).rstrip("/")
        method = str(spec.get("method") or "GET").upper()
        recipe_id = str(spec["recipe_id"])
        for path in spec.get("probe_paths") or ("/health",):
            url = f"{base_url}{path}"
            try:
                if method == "POST":
                    resp = await client.post(url, json={}, timeout=probe_timeout_s)
                else:
                    resp = await client.get(url, timeout=probe_timeout_s)
            except Exception:  # noqa: BLE001
                continue
            parsed: Any = None
            try:
                parsed = resp.json()
            except Exception:  # noqa: BLE001
                parsed = None
            if not _matches_local_service_signature(recipe_id, resp, parsed):
                continue

            models = _extract_models_from_payload(parsed)
            # 若 OpenClaw 通过 /health 命中，顺带探测 /v1/models 预填智能体/模型列表
            if recipe_id == "openclaw" and not models and path != "/v1/models":
                try:
                    r_m = await client.get(f"{base_url}/v1/models", timeout=probe_timeout_s)
                    if r_m.status_code == 200:
                        models = _extract_models_from_payload(r_m.json())
                except Exception:  # noqa: BLE001
                    pass

            detail = t(
                "northbridge.discover.port.detail_online",
                lang=lang,
                base_url=base_url,
                status=resp.status_code,
            )
            if models:
                detail = t(
                    "northbridge.discover.port.detail_models",
                    lang=lang,
                    base_url=base_url,
                    count=len(models),
                )

            prefill: dict[str, Any] = {"base_url": base_url}
            if recipe_id == "satori":
                prefill = {"satori_base_url": base_url, "provider": "satori"}
            elif recipe_id == "n8n":
                prefill = {"webhook_url": f"{base_url}/webhook/botbod"}
            elif models:
                prefill["model"] = models[0]

            disp_name = (
                t(str(spec["name_key"]), lang=lang)
                if spec.get("name_key")
                else str(spec.get("display_name") or recipe_id)
            )
            desc_text = (
                t(str(spec["desc_key"]), lang=lang)
                if spec.get("desc_key")
                else str(spec.get("description") or "")
            )
            return DiscoveredBotCandidate(
                id=str(spec["id"]),
                recipe_id=recipe_id,
                driver=str(spec["driver"]),
                kind="local_service",
                display_name=disp_name,
                description=desc_text,
                detected_detail=detail,
                suggested_bot_id=recipe_id,
                prefill=prefill,
                models=models,
            )
        return None

    try:
        results = await asyncio.gather(*(_probe_one(spec) for spec in active_probes))
        for res in results:
            if res is not None:
                candidates.append(res)
    finally:
        if owns_client:
            await client.aclose()

    return {
        "ok": True,
        "count": len(candidates),
        "candidates": [c.to_dict(lang=lang) for c in candidates],
    }


async def sniff_bot_url(
    url: str,
    *,
    api_key: str = "",
    http_client: httpx.AsyncClient | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 3.5,
    lang: str | None = None,
) -> dict[str, Any]:
    """智能地址嗅探（Paste Anything）：贴任意 URL 自动探测协议、配方、模型与预填配置。"""
    normalized = validate_http_url(url, field_name="url", lang=lang)
    parsed_url = urlsplit(normalized)
    host_label = parsed_url.hostname or "remote"
    path_lower = (parsed_url.path or "").lower()

    headers: dict[str, str] = {"Accept": "application/json"}
    clean_key = (api_key or "").strip()
    if clean_key:
        headers["Authorization"] = (
            clean_key if clean_key.lower().startswith("bearer ") else f"Bearer {clean_key}"
        )

    # 快捷路径识别：以 /mcp 结尾直接提示双向 MCP 连接器方向
    if path_lower.endswith("/mcp") or path_lower.endswith("/mcp/channel"):
        return {
            "ok": True,
            "detected": True,
            "protocol": "mcp",
            "recipe_id": "grok-mcp",
            "driver": "mcp-bidirectional",
            "driver_label": _driver_short_label("mcp-bidirectional", lang),
            "display_name": t("northbridge.sniff.mcp.name", lang=lang),
            "suggested_bot_id": "mcp-connector",
            "confidence": "high",
            "summary": t("northbridge.sniff.mcp.summary", lang=lang),
            "prefill": {"client_kind": "mcp_connector"},
            "models": [],
        }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        transport=http_transport,
        timeout=httpx.Timeout(timeout_s, connect=timeout_s),
        trust_env=not is_loopback_url(normalized),
    )

    # 推导基础根地址（即使用户粘贴了 /v1/chat/completions 或 /.well-known/agent-card.json 也可探测）
    root_url = normalized
    if "/.well-known/" in root_url.lower():
        idx_wk = root_url.lower().index("/.well-known/")
        root_url = root_url[:idx_wk].rstrip("/")
    else:
        for suffix in ("/v1/chat/completions", "/v1/responses", "/v1/chat-messages", "/v1"):
            if root_url.lower().endswith(suffix):
                root_url = root_url[: -len(suffix)].rstrip("/")
                break

    try:
        # 1. 优先探测 A2A Agent Card (/.well-known/agent-card.json)
        card = await fetch_agent_card(
            normalized if path_lower.endswith(".json") else root_url,
            client=client,
            headers=headers,
            timeout_s=timeout_s,
        )
        if card is not None:
            mode_str = t(
                "northbridge.sniff.a2a.streaming"
                if card.streaming
                else "northbridge.sniff.a2a.sync",
                lang=lang,
            )
            return {
                "ok": True,
                "detected": True,
                "protocol": "a2a",
                "recipe_id": "a2a-agent",
                "driver": "a2a",
                "driver_label": _driver_short_label("a2a", lang),
                "display_name": card.name,
                "suggested_bot_id": _slugify_bot_id(card.name, "a2a-agent"),
                "confidence": "high",
                "summary": t(
                    "northbridge.sniff.a2a.summary",
                    lang=lang,
                    name=card.name,
                    version=card.version,
                    skills=len(card.skills),
                    mode=mode_str,
                ),
                "prefill": {
                    "agent_url": root_url,
                    "prefer_streaming": card.streaming,
                    **({"api_key": clean_key} if clean_key else {}),
                },
                "agent_card": card.to_summary_dict(),
                "models": [],
            }

        # 2. 探测 Ollama (/api/tags)
        try:
            r_ollama = await client.get(f"{root_url}/api/tags", timeout=timeout_s)
            if r_ollama.status_code == 200:
                tags_json = r_ollama.json()
                if isinstance(tags_json, Mapping) and isinstance(tags_json.get("models"), list):
                    models = _extract_models_from_payload(tags_json)
                    return {
                        "ok": True,
                        "detected": True,
                        "protocol": "ollama",
                        "recipe_id": "ollama",
                        "driver": "http-declarative",
                        "driver_label": _driver_short_label("http-declarative", lang),
                        "display_name": f"Ollama ({host_label})",
                        "suggested_bot_id": "ollama-bot",
                        "confidence": "high",
                        "summary": t(
                            "northbridge.sniff.ollama.summary", lang=lang, count=len(models)
                        ),
                        "prefill": {
                            "base_url": root_url,
                            "model": models[0] if models else "qwen2.5:7b",
                        },
                        "models": models,
                    }
        except Exception:  # noqa: BLE001
            pass

        # 3. 探测 OpenClaw / OpenResponses / OpenAI 兼容接口（/v1/models + /health）
        openclaw_hit = False
        try:
            r_health = await client.get(f"{root_url}/health", headers=headers, timeout=timeout_s)
            if r_health.status_code == 200 and "openclaw" in r_health.text.lower():
                openclaw_hit = True
        except Exception:  # noqa: BLE001
            pass

        models_found: list[str] = []
        openai_detected = False
        openai_auth_required = False
        try:
            r_models = await client.get(f"{root_url}/v1/models", headers=headers, timeout=timeout_s)
            if r_models.status_code == 200:
                m_json = r_models.json()
                if isinstance(m_json, Mapping) and (
                    isinstance(m_json.get("data"), list) or m_json.get("object") == "list"
                ):
                    models_found = _extract_models_from_payload(m_json)
                    openai_detected = True
                    if any("openclaw" in m.lower() for m in models_found):
                        openclaw_hit = True
            elif r_models.status_code in {401, 403}:
                body_low = r_models.text.lower()
                if any(
                    k in body_low for k in ("api key", "unauthorized", "bearer", "openai", "token")
                ):
                    openai_detected = True
                    openai_auth_required = True
        except Exception:  # noqa: BLE001
            pass

        # 检查是否明确支持 /v1/responses（绝不把泛化 CORS 204/200 或通用 405 误判为 Responses）
        responses_supported = openclaw_hit or path_lower.endswith("/v1/responses")
        if not responses_supported and openai_detected:
            try:
                r_resp_probe = await client.get(
                    f"{root_url}/v1/responses", headers=headers, timeout=min(2.0, timeout_s)
                )
                allow_hdr = (r_resp_probe.headers.get("allow") or "").upper()
                if r_resp_probe.status_code == 405 and "POST" in allow_hdr:
                    # 再用不存在路径排除全局通配 405 路由
                    r_ctrl = await client.get(
                        f"{root_url}/v1/__botbod_nonexistent__",
                        headers=headers,
                        timeout=min(1.5, timeout_s),
                    )
                    if r_ctrl.status_code == 404:
                        responses_supported = True
            except Exception:  # noqa: BLE001
                pass

        if openclaw_hit:
            return {
                "ok": True,
                "detected": True,
                "protocol": "openclaw",
                "recipe_id": "openclaw",
                "driver": "http-declarative",
                "driver_label": _driver_short_label("http-declarative", lang),
                "display_name": t("northbridge.sniff.openclaw.name", lang=lang),
                "suggested_bot_id": "openclaw-bot",
                "confidence": "high",
                "summary": t(
                    "northbridge.sniff.openclaw.summary", lang=lang, count=len(models_found)
                ),
                "prefill": {
                    "base_url": root_url,
                    "model": models_found[0] if models_found else "openclaw/default",
                    **({"token": clean_key} if clean_key else {}),
                },
                "models": models_found,
            }

        if openai_detected:
            preset = "openai-responses" if responses_supported else "openai-chat"
            return {
                "ok": True,
                "detected": True,
                "protocol": preset,
                "recipe_id": "openai-compatible",
                "driver": "http-declarative",
                "driver_label": _driver_short_label("http-declarative", lang),
                "display_name": t("northbridge.sniff.openai.name", lang=lang, host=host_label),
                "suggested_bot_id": _slugify_bot_id(host_label, "openai-bot"),
                "confidence": "high",
                "summary": (
                    t("northbridge.sniff.openai.summary_auth", lang=lang)
                    if openai_auth_required
                    else t(
                        "northbridge.sniff.openai.summary_models",
                        lang=lang,
                        count=len(models_found),
                    )
                ),
                "prefill": {
                    "base_url": root_url,
                    "preset": preset,
                    "model": models_found[0] if models_found else "gpt-4o-mini",
                    **({"api_key": clean_key} if clean_key else {}),
                },
                "models": models_found,
            }

        # 3.5 探测 Open WebUI (/api/config)
        try:
            r_owui = await client.get(f"{root_url}/api/config", headers=headers, timeout=timeout_s)
            if r_owui.status_code == 200:
                ow_json = r_owui.json()
                ow_low = r_owui.text.lower()
                if isinstance(ow_json, Mapping) and (
                    "open webui" in ow_low
                    or "default_models" in ow_json
                    or ("features" in ow_json and "name" in ow_json)
                ):
                    default_models = str(ow_json.get("default_models") or "").strip()
                    first_model = (
                        default_models.split(",")[0].strip() if default_models else "llama3.2"
                    )
                    return {
                        "ok": True,
                        "detected": True,
                        "protocol": "open-webui",
                        "recipe_id": "open-webui",
                        "driver": "http-declarative",
                        "driver_label": _driver_short_label("http-declarative", lang),
                        "display_name": f"Open WebUI ({host_label})",
                        "suggested_bot_id": "open-webui-bot",
                        "confidence": "high",
                        "summary": t("northbridge.sniff.open_webui.summary", lang=lang),
                        "prefill": {
                            "base_url": root_url,
                            "model": first_model,
                            **({"api_key": clean_key} if clean_key else {}),
                        },
                        "models": [first_model] if default_models else [],
                    }
        except Exception:  # noqa: BLE001
            pass

        # 4. 探测 Dify (/v1/parameters)
        try:
            r_dify = await client.get(
                f"{root_url}/v1/parameters", headers=headers, timeout=timeout_s
            )
            if r_dify.status_code == 200:
                d_json = r_dify.json()
                if isinstance(d_json, Mapping) and (
                    "opening_statement" in d_json
                    or "user_input_form" in d_json
                    or "suggested_questions" in d_json
                ):
                    return {
                        "ok": True,
                        "detected": True,
                        "protocol": "dify",
                        "recipe_id": "dify",
                        "driver": "http-declarative",
                        "driver_label": _driver_short_label("http-declarative", lang),
                        "display_name": t(
                            "northbridge.sniff.dify.name", lang=lang, host=host_label
                        ),
                        "suggested_bot_id": "dify-bot",
                        "confidence": "high",
                        "summary": t("northbridge.sniff.dify.summary", lang=lang),
                        "prefill": {
                            "base_url": root_url,
                            **({"api_key": clean_key} if clean_key else {}),
                        },
                        "models": [],
                    }
            elif r_dify.status_code == 401 and "dify" in (
                r_dify.text.lower() + " " + host_label.lower()
            ):
                return {
                    "ok": True,
                    "detected": True,
                    "protocol": "dify",
                    "recipe_id": "dify",
                    "driver": "http-declarative",
                    "driver_label": _driver_short_label("http-declarative", lang),
                    "display_name": t("northbridge.sniff.dify.name_generic", lang=lang),
                    "suggested_bot_id": "dify-bot",
                    "confidence": "medium",
                    "summary": t("northbridge.sniff.dify.summary_auth", lang=lang),
                    "prefill": {
                        "base_url": root_url,
                        **({"api_key": clean_key} if clean_key else {}),
                    },
                    "models": [],
                }
        except Exception:  # noqa: BLE001
            pass

        # 5. 探测 Satori (/v1/login.get)
        try:
            r_sat = await client.post(
                f"{root_url}/v1/login.get", headers=headers, json={}, timeout=timeout_s
            )
            if r_sat.status_code in {200, 401}:
                sat_low = r_sat.text.lower()
                if "platform" in sat_low or "self_id" in sat_low or "satori" in sat_low:
                    return {
                        "ok": True,
                        "detected": True,
                        "protocol": "satori",
                        "recipe_id": "satori",
                        "driver": "im-gateway",
                        "driver_label": _driver_short_label("im-gateway", lang),
                        "display_name": t(
                            "northbridge.sniff.satori.name", lang=lang, host=host_label
                        ),
                        "suggested_bot_id": "satori-bot",
                        "confidence": "high",
                        "summary": t("northbridge.sniff.satori.summary", lang=lang),
                        "prefill": {
                            "satori_base_url": root_url,
                            "provider": "satori",
                            **({"satori_token": clean_key} if clean_key else {}),
                        },
                        "models": [],
                    }
        except Exception:  # noqa: BLE001
            pass

        # 6. 识别 n8n 路径特征或兜底降级为自定义 Webhook / 声明式 HTTP 配方
        is_n8n = "/webhook" in path_lower or "n8n" in host_label.lower()
        return {
            "ok": True,
            "detected": is_n8n,
            "protocol": "n8n" if is_n8n else "webhook",
            "recipe_id": "n8n",
            "driver": "http-declarative",
            "driver_label": _driver_short_label("http-declarative", lang),
            "display_name": t(
                "northbridge.sniff.n8n.name" if is_n8n else "northbridge.sniff.webhook.name",
                lang=lang,
                host=host_label,
            ),
            "suggested_bot_id": "n8n-bot" if is_n8n else _slugify_bot_id(host_label, "http-bot"),
            "confidence": "medium" if is_n8n else "fallback",
            "summary": t(
                "northbridge.sniff.n8n.summary"
                if is_n8n
                else "northbridge.sniff.webhook.summary",
                lang=lang,
            ),
            "prefill": {
                "webhook_url": normalized,
                **({"auth_token": clean_key} if clean_key else {}),
            },
            "models": [],
        }
    finally:
        if owns_client:
            await client.aclose()


def _is_unconditionally_blocked_ip(ip_text: str) -> bool:
    """判定 IP（含 IPv6 映射/隧道解包）是否命中元数据、链路本地、保留或 CGNAT 禁区。"""
    try:
        addr = ipaddress.ip_address(ip_text.strip())
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _is_unconditionally_blocked_ip(str(addr.ipv4_mapped))
        if addr.sixtofour is not None and _is_unconditionally_blocked_ip(str(addr.sixtofour)):
            return True
        if addr.teredo is not None:
            srv, cli = addr.teredo
            if _is_unconditionally_blocked_ip(str(srv)) or _is_unconditionally_blocked_ip(
                str(cli)
            ):
                return True
    if isinstance(addr, ipaddress.IPv4Address):
        if addr in _CGNAT_NET or addr in _IPV4_BENCHMARK_NET:
            return True
    return bool(
        addr.is_link_local or addr.is_unspecified or addr.is_multicast or addr.is_reserved
    )


def _join_catalog_url(base_url: str, path: str) -> str:
    clean_base = base_url.rstrip("/")
    clean_path = "/" + path.lstrip("/")
    if clean_base.lower().endswith("/v1") and clean_path.lower().startswith("/v1/"):
        return clean_base + clean_path[3:]
    return clean_base + clean_path


async def validate_remote_catalog_url(
    raw_url: str,
    *,
    allow_private_lan: bool,
    dns_resolver: DnsResolverFn | None = None,
    skip_live_dns_for_mock: bool = False,
) -> tuple[str, list[str]]:
    """对北桥远端助手/模型拉取地址执行防 SSRF 安全校验并返回归一化地址与解析 IP 列表。"""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        raise NetGuardError("SSRF_INVALID_URL", "URL 必须为非空字符串")
    if len(cleaned) > 2048:
        raise NetGuardError("SSRF_INVALID_URL", "URL 长度超出 2048 字符上限")
    if "\\" in cleaned or any(ord(ch) <= 0x20 or ord(ch) >= 0x7F for ch in cleaned):
        raise NetGuardError(
            "SSRF_INVALID_URL",
            "URL 包含非法空白、反斜杠或控制字符",
            safe_url_summary=summarize_url_for_audit(cleaned),
        )

    parsed = urlsplit(cleaned)
    summary = summarize_url_for_audit(cleaned)
    scheme = parsed.scheme.lower()
    allowed_schemes = {"http", "https"} if allow_private_lan else {"https"}
    if scheme not in allowed_schemes:
        allowed_desc = "/".join(sorted(allowed_schemes))
        raise NetGuardError(
            "SSRF_SCHEME_BLOCKED",
            f"当前服务仅允许 {allowed_desc} 协议，已拒绝: {scheme or '<empty>'}",
            safe_url_summary=summary,
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise NetGuardError(
            "SSRF_CREDENTIALS_BLOCKED",
            "URL 禁止内嵌用户名或密码凭据",
            safe_url_summary=summary,
        )
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise NetGuardError(
            "SSRF_PORT_BLOCKED",
            "URL 端口格式非法",
            safe_url_summary=summary,
        ) from exc
    if not allow_private_lan and port != 443:
        raise NetGuardError(
            "SSRF_PORT_BLOCKED",
            f"云端接口仅允许默认 443 端口，已拒绝端口: {port}",
            safe_url_summary=summary,
        )

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or len(host) > 253:
        raise NetGuardError(
            "SSRF_INVALID_HOST",
            "URL 主机名缺失或过长",
            safe_url_summary=summary,
        )

    if not allow_private_lan and (
        host in {"localhost", "localhost.localdomain"}
        or host.endswith((".local", ".localhost", ".lan", ".internal"))
    ):
        raise NetGuardError(
            "SSRF_PRIVATE_IP_BLOCKED",
            f"云端接口禁止访问本机或内网主机名: {host}",
            safe_url_summary=summary,
        )

    # 1. 若 host 为 IP 字面量，直接执行地址段裁决
    try:
        ipaddress.ip_address(host)
    except ValueError:
        is_ip_literal = False
    else:
        is_ip_literal = True

    if is_ip_literal:
        if _is_unconditionally_blocked_ip(host):
            raise NetGuardError(
                "SSRF_PRIVATE_IP_BLOCKED",
                f"禁止访问云元数据、链路本地或保留地址: {host}",
                safe_url_summary=summary,
            )
        if not allow_private_lan and not is_public_routable_ip(host):
            raise NetGuardError(
                "SSRF_PRIVATE_IP_BLOCKED",
                f"云端接口禁止访问非公网 IP 地址: {host}",
                safe_url_summary=summary,
            )
        return cleaned, [host]

    # 2. 域名全量 DNS 解析与 IP 白名单核验（测试注入 MockTransport 且未提供解析器时跳过外网查询）
    if dns_resolver is None and skip_live_dns_for_mock:
        if not allow_private_lan and "." not in host:
            raise NetGuardError(
                "SSRF_PRIVATE_IP_BLOCKED",
                f"云端接口禁止访问内网短主机名: {host}",
                safe_url_summary=summary,
            )
        return cleaned, []

    resolve_fn = dns_resolver or default_dns_resolver
    try:
        ips = await resolve_fn(host, port)
    except OSError as exc:
        raise NetGuardError(
            "SSRF_DNS_FAILED",
            f"域名解析失败: {host}",
            safe_url_summary=summary,
        ) from exc

    if not ips:
        raise NetGuardError(
            "SSRF_DNS_EMPTY",
            f"域名解析结果为空: {host}",
            safe_url_summary=summary,
        )

    for ip_str in ips:
        if _is_unconditionally_blocked_ip(ip_str):
            raise NetGuardError(
                "SSRF_PRIVATE_IP_BLOCKED",
                f"域名 {host} 解析到受限元数据/链路本地地址，已拦截",
                safe_url_summary=summary,
            )
        if not allow_private_lan and not is_public_routable_ip(ip_str):
            raise NetGuardError(
                "SSRF_PRIVATE_IP_BLOCKED",
                f"域名 {host} 解析到非公网地址，已按防 SSRF 策略拦截",
                safe_url_summary=summary,
            )
    return cleaned, ips


def _sanitize_remote_error(text: str, secrets: Sequence[str]) -> str:
    safe = mask_secrets(str(text or ""))
    for sec in secrets:
        if sec and len(sec) >= 4 and sec in safe:
            safe = safe.replace(sec, "***")
    return safe[:240]


class _PinnedIpAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """防 DNS 重绑定网络后端：仅允许向已核验通过的固定 IP 列表建立 TCP 连接。"""

    def __init__(
        self,
        *,
        allowed_host: str,
        allowed_port: int,
        pinned_ips: Sequence[str],
        delegate: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._allowed_host = allowed_host.strip().lower().rstrip(".")
        self._allowed_port = int(allowed_port)
        self._pinned_ips = tuple(ip.strip() for ip in pinned_ips if ip and ip.strip())
        self._delegate = delegate or httpcore._backends.auto.AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        clean_host = (host or "").strip().lower().rstrip(".")
        if clean_host.startswith("[") and clean_host.endswith("]"):
            clean_host = clean_host[1:-1]
        if int(port) != self._allowed_port or (
            clean_host != self._allowed_host and clean_host not in self._pinned_ips
        ):
            raise NetGuardError(
                "SSRF_UNVERIFIED_HOST",
                f"拒绝连接到未经防 SSRF 校验的目标地址: {clean_host}:{port}",
            )
        if not self._pinned_ips:
            raise NetGuardError(
                "SSRF_DNS_EMPTY",
                f"缺少已核验的可连 IP 地址: {self._allowed_host}",
            )

        last_exc: Exception | None = None
        for ip_addr in self._pinned_ips:
            try:
                return await self._delegate.connect_tcp(
                    host=ip_addr,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise NetGuardError("SSRF_SCHEME_BLOCKED", "防 SSRF 远端拉取禁止使用 Unix 域套接字")

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


def _build_pinned_transport(
    *,
    validated_base: str,
    pinned_ips: Sequence[str],
    network_backend: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncHTTPTransport:
    """构造将 TCP 建连锁定至已核验 IP 列表的 httpx 传输层（保留原域名 SNI 与 Host 头）。"""
    parsed = urlsplit(validated_base)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    transport = httpx.AsyncHTTPTransport()
    transport._pool._network_backend = _PinnedIpAsyncNetworkBackend(
        allowed_host=host,
        allowed_port=port,
        pinned_ips=pinned_ips,
        delegate=network_backend,
    )
    return transport


def _parse_json_response(resp: httpx.Response) -> Any:
    """安全解析远端响应 JSON；空响应返回空字典，非法 JSON 抛出 ValueError。"""
    if not resp.content:
        return {}
    return resp.json()


def _check_coze_business_error(
    payload: Any,
    *,
    recipe_id: str,
    workspaces: list[dict[str, str]],
    secrets_to_mask: Sequence[str],
    lang: str | None,
) -> dict[str, Any] | None:
    """检测 Coze HTTP 200 响应体内的非零业务码，避免把鉴权或权限失败误报为空列表。"""
    if not isinstance(payload, Mapping):
        return None
    raw_code = payload.get("code")
    if isinstance(raw_code, bool) or not isinstance(raw_code, int) or raw_code == 0:
        return None
    raw_msg = str(payload.get("msg") or payload.get("message") or "").strip()
    safe_msg = _sanitize_remote_error(raw_msg or f"code={raw_code}", secrets_to_mask)
    low = raw_msg.lower()
    is_auth_err = raw_code in {401, 403, 4100, 4101, 700012006} or any(
        kw in low
        for kw in (
            "token",
            "unauthorized",
            "auth",
            "permission",
            "forbidden",
            "invalid bearer",
            "access denied",
        )
    )
    if is_auth_err:
        return {
            "ok": False,
            "supported": True,
            "code": "AUTH_FAILED",
            "recipe_id": recipe_id,
            "target_field": "coze_bot_id",
            "count": 0,
            "items": [],
            "workspaces": workspaces,
            "detail": t(
                "northbridge.remote_list.auth_failed",
                lang=lang,
                status=raw_code,
            ),
        }
    return {
        "ok": False,
        "supported": True,
        "code": "UPSTREAM_API_ERROR",
        "recipe_id": recipe_id,
        "target_field": "coze_bot_id",
        "count": 0,
        "items": [],
        "workspaces": workspaces,
        "detail": t(
            "northbridge.remote_list.api_error",
            lang=lang,
            code=raw_code,
            error=safe_msg,
        ),
    }


async def list_remote_assistants(
    *,
    recipe_id: str = "",
    base_url: str = "",
    api_key: str = "",
    workspace_id: str = "",
    http_client: httpx.AsyncClient | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    dns_resolver: DnsResolverFn | None = None,
    network_backend: httpcore.AsyncNetworkBackend | None = None,
    timeout_s: float = 8.0,
    lang: str | None = None,
) -> dict[str, Any]:
    """根据当前凭据受控拉取账号下已有助手或模型列表（内置防 SSRF 与防重定向绕过）。"""
    clean_recipe = (recipe_id or "").strip().lower()
    clean_key = (api_key or "").strip()
    clean_ws = (workspace_id or "").strip()
    clean_base = (base_url or "").strip().rstrip("/")
    parsed_host = (urlsplit(clean_base).hostname or "").strip().lower() if clean_base else ""

    # 自动归类模式：coze / gemini / ollama / openai-models / unsupported
    if clean_recipe in {"coze-api", "coze"} or (
        not clean_recipe and (parsed_host.endswith("coze.cn") or parsed_host.endswith("coze.com"))
    ):
        mode = "coze"
        if not clean_base:
            clean_base = "https://api.coze.cn"
        allow_private_lan = False
    elif clean_recipe == "gemini-direct" or (
        not clean_recipe and parsed_host == "generativelanguage.googleapis.com"
    ):
        mode = "gemini"
        if not clean_base:
            clean_base = "https://generativelanguage.googleapis.com/v1beta"
        allow_private_lan = False
    elif clean_recipe == "ollama":
        mode = "ollama"
        if not clean_base:
            clean_base = "http://127.0.0.1:11434"
        allow_private_lan = True
    elif clean_recipe in _LAN_CAPABLE_CATALOG_RECIPES or (
        clean_recipe not in _UNSUPPORTED_CATALOG_RECIPES and bool(clean_base)
    ):
        mode = "openai_models"
        if not clean_base and clean_recipe == "openclaw":
            clean_base = "http://127.0.0.1:18789"
        allow_private_lan = True
    else:
        return {
            "ok": True,
            "supported": False,
            "recipe_id": clean_recipe or None,
            "target_field": None,
            "count": 0,
            "items": [],
            "workspaces": [],
            "detail": t("northbridge.remote_list.unsupported", lang=lang),
        }

    if not clean_base:
        return {
            "ok": False,
            "supported": True,
            "code": "MISSING_URL",
            "recipe_id": clean_recipe or mode,
            "target_field": "coze_bot_id" if mode == "coze" else "model",
            "count": 0,
            "items": [],
            "workspaces": [],
            "detail": t("northbridge.remote_list.missing_url", lang=lang),
        }

    if mode in {"coze", "gemini"} and not clean_key:
        return {
            "ok": False,
            "supported": True,
            "code": "MISSING_CREDENTIALS",
            "recipe_id": clean_recipe or mode,
            "target_field": "coze_bot_id" if mode == "coze" else "model",
            "count": 0,
            "items": [],
            "workspaces": [],
            "detail": t("northbridge.remote_list.missing_key", lang=lang),
        }

    # 先执行严格防 SSRF URL 与 DNS 校验（注入 network_backend 时同样须走 DNS 解析锁定 IP）
    skip_live_dns = (
        (http_client is not None or http_transport is not None) and network_backend is None
    )
    try:
        validated_base, resolved_ips = await validate_remote_catalog_url(
            clean_base,
            allow_private_lan=allow_private_lan,
            dns_resolver=dns_resolver,
            skip_live_dns_for_mock=skip_live_dns,
        )
    except NetGuardError as exc:
        raise NetGuardError(
            exc.code,
            t("northbridge.remote_list.ssrf_blocked", lang=lang, reason=exc.message),
            safe_url_summary=exc.safe_url_summary,
        ) from exc

    owns_client = http_client is None
    effective_transport = http_transport
    if owns_client and effective_transport is None:
        effective_transport = _build_pinned_transport(
            validated_base=validated_base,
            pinned_ips=resolved_ips,
            network_backend=network_backend,
        )
    client = http_client or httpx.AsyncClient(
        transport=effective_transport,
        timeout=httpx.Timeout(timeout_s, connect=min(5.0, timeout_s)),
        trust_env=False,
        follow_redirects=False,
    )
    secrets_to_mask = [clean_key] if clean_key else []
    headers: dict[str, str] = {"Accept": "application/json"}
    if clean_key and mode != "gemini":
        headers["Authorization"] = (
            clean_key if clean_key.lower().startswith("bearer ") else f"Bearer {clean_key}"
        )
    elif clean_key and mode == "gemini":
        headers["x-goog-api-key"] = clean_key

    async def _safe_get(
        url: str, *, params: Mapping[str, Any] | None = None
    ) -> httpx.Response:
        resp = await client.get(
            url,
            params=params,
            headers=headers,
            timeout=timeout_s,
            follow_redirects=False,
        )
        if resp.status_code in _REDIRECT_STATUSES:
            raise NetGuardError(
                "SSRF_REDIRECT_BLOCKED",
                t(
                    "northbridge.remote_list.redirect_blocked",
                    lang=lang,
                    status=resp.status_code,
                ),
                safe_url_summary=summarize_url_for_audit(url),
            )
        return resp

    try:
        if mode == "coze":
            workspaces: list[dict[str, str]] = []
            if clean_ws:
                workspaces.append({"id": clean_ws, "name": clean_ws})
            else:
                ws_url = _join_catalog_url(validated_base, "/v1/workspaces")
                r_ws = await _safe_get(ws_url, params={"page_num": 1, "page_size": 20})
                if r_ws.status_code in {401, 403}:
                    return {
                        "ok": False,
                        "supported": True,
                        "code": "AUTH_FAILED",
                        "recipe_id": clean_recipe or "coze-api",
                        "target_field": "coze_bot_id",
                        "count": 0,
                        "items": [],
                        "workspaces": [],
                        "detail": t(
                            "northbridge.remote_list.auth_failed",
                            lang=lang,
                            status=r_ws.status_code,
                        ),
                    }
                if r_ws.status_code >= 400:
                    return {
                        "ok": False,
                        "supported": True,
                        "code": "UPSTREAM_HTTP_ERROR",
                        "recipe_id": clean_recipe or "coze-api",
                        "target_field": "coze_bot_id",
                        "count": 0,
                        "items": [],
                        "workspaces": [],
                        "detail": t(
                            "northbridge.remote_list.http_error",
                            lang=lang,
                            status=r_ws.status_code,
                        ),
                    }
                ws_payload = _parse_json_response(r_ws)
                if not isinstance(ws_payload, Mapping):
                    return {
                        "ok": False,
                        "supported": True,
                        "code": "UPSTREAM_INVALID_RESPONSE",
                        "recipe_id": clean_recipe or "coze-api",
                        "target_field": "coze_bot_id",
                        "count": 0,
                        "items": [],
                        "workspaces": [],
                        "detail": t("northbridge.remote_list.invalid_response", lang=lang),
                    }
                coze_ws_err = _check_coze_business_error(
                    ws_payload,
                    recipe_id=clean_recipe or "coze-api",
                    workspaces=[],
                    secrets_to_mask=secrets_to_mask,
                    lang=lang,
                )
                if coze_ws_err is not None:
                    return coze_ws_err
                raw_ws_data = ws_payload.get("data")
                ws_data = raw_ws_data if isinstance(raw_ws_data, Mapping) else {}
                raw_ws_list = (
                    ws_data.get("workspaces")
                    or ws_data.get("items")
                    or ws_payload.get("workspaces")
                    or []
                )
                if isinstance(raw_ws_list, Sequence) and not isinstance(raw_ws_list, (str, bytes)):
                    for item in raw_ws_list[:10]:
                        if not isinstance(item, Mapping):
                            continue
                        wid = str(item.get("id") or item.get("space_id") or "").strip()
                        if not wid:
                            continue
                        wname = str(item.get("name") or item.get("space_name") or wid).strip()
                        workspaces.append({"id": wid, "name": wname})

            items: list[dict[str, Any]] = []
            seen_bot_ids: set[str] = set()
            first_ws_error: dict[str, Any] | None = None
            any_ws_succeeded = False
            for ws in workspaces[:5]:
                wid = ws["id"]
                wname = ws["name"]
                bots_url = _join_catalog_url(validated_base, "/v1/space/published_bots_list")
                r_bots = await _safe_get(
                    bots_url,
                    params={"space_id": wid, "page_index": 1, "page_size": 50},
                )
                if r_bots.status_code in {401, 403}:
                    return {
                        "ok": False,
                        "supported": True,
                        "code": "AUTH_FAILED",
                        "recipe_id": clean_recipe or "coze-api",
                        "target_field": "coze_bot_id",
                        "count": 0,
                        "items": [],
                        "workspaces": workspaces,
                        "detail": t(
                            "northbridge.remote_list.auth_failed",
                            lang=lang,
                            status=r_bots.status_code,
                        ),
                    }
                # 若旧路径 404，兼容探测 Coze 新版 /v1/bots?workspace_id=...
                if r_bots.status_code == 404:
                    alt_url = _join_catalog_url(validated_base, "/v1/bots")
                    r_bots = await _safe_get(
                        alt_url,
                        params={"workspace_id": wid, "page_num": 1, "page_size": 50},
                    )
                    if r_bots.status_code in {401, 403}:
                        return {
                            "ok": False,
                            "supported": True,
                            "code": "AUTH_FAILED",
                            "recipe_id": clean_recipe or "coze-api",
                            "target_field": "coze_bot_id",
                            "count": 0,
                            "items": [],
                            "workspaces": workspaces,
                            "detail": t(
                                "northbridge.remote_list.auth_failed",
                                lang=lang,
                                status=r_bots.status_code,
                            ),
                        }
                if r_bots.status_code >= 400:
                    if first_ws_error is None:
                        first_ws_error = {
                            "ok": False,
                            "supported": True,
                            "code": "UPSTREAM_HTTP_ERROR",
                            "recipe_id": clean_recipe or "coze-api",
                            "target_field": "coze_bot_id",
                            "count": 0,
                            "items": [],
                            "workspaces": workspaces,
                            "detail": t(
                                "northbridge.remote_list.http_error",
                                lang=lang,
                                status=r_bots.status_code,
                            ),
                        }
                    continue
                b_payload = _parse_json_response(r_bots)
                coze_bot_err = _check_coze_business_error(
                    b_payload,
                    recipe_id=clean_recipe or "coze-api",
                    workspaces=workspaces,
                    secrets_to_mask=secrets_to_mask,
                    lang=lang,
                )
                if coze_bot_err is not None:
                    if coze_bot_err["code"] == "AUTH_FAILED":
                        return coze_bot_err
                    if first_ws_error is None:
                        first_ws_error = coze_bot_err
                    continue
                any_ws_succeeded = True
                raw_b_data = b_payload.get("data") if isinstance(b_payload, Mapping) else None
                b_data = raw_b_data if isinstance(raw_b_data, Mapping) else {}
                raw_bots = (
                    b_data.get("space_bots")
                    or b_data.get("items")
                    or b_data.get("bots")
                    or []
                )
                if isinstance(raw_bots, Sequence) and not isinstance(raw_bots, (str, bytes)):
                    for b in raw_bots[:50]:
                        if not isinstance(b, Mapping):
                            continue
                        bid = str(b.get("bot_id") or b.get("id") or "").strip()
                        if not bid or bid in seen_bot_ids:
                            continue
                        seen_bot_ids.add(bid)
                        bname = str(b.get("bot_name") or b.get("name") or bid).strip()
                        bdesc = str(b.get("description") or "").strip()[:160]
                        items.append(
                            {
                                "id": bid,
                                "name": bname,
                                "description": bdesc,
                                "kind": "assistant",
                                "target_field": "coze_bot_id",
                                "workspace_id": wid,
                                "workspace_name": wname,
                                "suggested_bot_id": _slugify_bot_id(bname or bid, "coze-bot"),
                            }
                        )
            if not items and not any_ws_succeeded and first_ws_error is not None:
                return first_ws_error
            detail_msg = (
                t("northbridge.remote_list.found_assistants", lang=lang, count=len(items))
                if items
                else t("northbridge.remote_list.empty", lang=lang)
            )
            return {
                "ok": True,
                "supported": True,
                "recipe_id": clean_recipe or "coze-api",
                "target_field": "coze_bot_id",
                "count": len(items),
                "items": items,
                "workspaces": workspaces,
                "detail": detail_msg,
            }

        if mode == "gemini":
            models_url = _join_catalog_url(validated_base, "/models")
            r_gem = await _safe_get(models_url)
            if r_gem.status_code in {401, 403}:
                return {
                    "ok": False,
                    "supported": True,
                    "code": "AUTH_FAILED",
                    "recipe_id": clean_recipe or "gemini-direct",
                    "target_field": "model",
                    "count": 0,
                    "items": [],
                    "workspaces": [],
                    "detail": t(
                        "northbridge.remote_list.auth_failed",
                        lang=lang,
                        status=r_gem.status_code,
                    ),
                }
            if r_gem.status_code >= 400:
                return {
                    "ok": False,
                    "supported": True,
                    "code": "UPSTREAM_HTTP_ERROR",
                    "recipe_id": clean_recipe or "gemini-direct",
                    "target_field": "model",
                    "count": 0,
                    "items": [],
                    "workspaces": [],
                    "detail": t(
                        "northbridge.remote_list.http_error",
                        lang=lang,
                        status=r_gem.status_code,
                    ),
                }
            g_payload = r_gem.json() if r_gem.content else {}
            raw_models = g_payload.get("models") if isinstance(g_payload, Mapping) else []
            items = []
            seen_ids: set[str] = set()
            if isinstance(raw_models, Sequence) and not isinstance(raw_models, (str, bytes)):
                for item in raw_models[:50]:
                    if not isinstance(item, Mapping):
                        continue
                    methods = item.get("supportedGenerationMethods") or []
                    if (
                        isinstance(methods, Sequence)
                        and methods
                        and "generateContent" not in methods
                    ):
                        continue
                    raw_name = str(item.get("name") or "").strip()
                    mid = raw_name[7:] if raw_name.startswith("models/") else raw_name
                    if not mid or mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                    items.append(
                        {
                            "id": mid,
                            "name": str(item.get("displayName") or mid).strip(),
                            "description": str(item.get("description") or "").strip()[:160],
                            "kind": "model",
                            "target_field": "model",
                            "suggested_bot_id": _slugify_bot_id(mid, "gemini-bot"),
                        }
                    )
            return {
                "ok": True,
                "supported": True,
                "recipe_id": clean_recipe or "gemini-direct",
                "target_field": "model",
                "count": len(items),
                "items": items,
                "workspaces": [],
                "detail": (
                    t("northbridge.remote_list.found_models", lang=lang, count=len(items))
                    if items
                    else t("northbridge.remote_list.empty", lang=lang)
                ),
            }

        if mode == "ollama":
            tags_url = _join_catalog_url(validated_base, "/api/tags")
            r_ol = await _safe_get(tags_url)
            if r_ol.status_code == 404:
                r_ol = await _safe_get(_join_catalog_url(validated_base, "/v1/models"))
            if r_ol.status_code >= 400:
                return {
                    "ok": False,
                    "supported": True,
                    "code": "UPSTREAM_HTTP_ERROR",
                    "recipe_id": "ollama",
                    "target_field": "model",
                    "count": 0,
                    "items": [],
                    "workspaces": [],
                    "detail": t(
                        "northbridge.remote_list.http_error",
                        lang=lang,
                        status=r_ol.status_code,
                    ),
                }
            parsed_ol = r_ol.json() if r_ol.content else {}
            model_names = _extract_models_from_payload(parsed_ol)
            items = [
                {
                    "id": m,
                    "name": m,
                    "description": "",
                    "kind": "model",
                    "target_field": "model",
                    "suggested_bot_id": _slugify_bot_id(m, "ollama-bot"),
                }
                for m in model_names[:50]
            ]
            return {
                "ok": True,
                "supported": True,
                "recipe_id": "ollama",
                "target_field": "model",
                "count": len(items),
                "items": items,
                "workspaces": [],
                "detail": (
                    t("northbridge.remote_list.found_models", lang=lang, count=len(items))
                    if items
                    else t("northbridge.remote_list.empty", lang=lang)
                ),
            }

        # 默认：OpenClaw / OpenAI 兼容服务（/v1/models）
        models_url = _join_catalog_url(validated_base, "/v1/models")
        r_m = await _safe_get(models_url)
        if r_m.status_code in {401, 403}:
            return {
                "ok": False,
                "supported": True,
                "code": "AUTH_FAILED",
                "recipe_id": clean_recipe or "openai-compatible",
                "target_field": "model",
                "count": 0,
                "items": [],
                "workspaces": [],
                "detail": t(
                    "northbridge.remote_list.auth_failed",
                    lang=lang,
                    status=r_m.status_code,
                ),
            }
        if r_m.status_code >= 400:
            return {
                "ok": False,
                "supported": True,
                "code": "UPSTREAM_HTTP_ERROR",
                "recipe_id": clean_recipe or "openai-compatible",
                "target_field": "model",
                "count": 0,
                "items": [],
                "workspaces": [],
                "detail": t(
                    "northbridge.remote_list.http_error",
                    lang=lang,
                    status=r_m.status_code,
                ),
            }
        m_payload = r_m.json() if r_m.content else {}
        raw_data = m_payload.get("data") if isinstance(m_payload, Mapping) else None
        items = []
        seen_ids = set()
        if isinstance(raw_data, Sequence) and not isinstance(raw_data, (str, bytes)):
            for entry in raw_data[:50]:
                if not isinstance(entry, Mapping):
                    continue
                mid = str(entry.get("id") or "").strip()
                if not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)
                mname = str(entry.get("name") or entry.get("display_name") or mid).strip()
                owned = str(entry.get("owned_by") or "").strip()
                desc = str(entry.get("description") or owned).strip()[:160]
                is_assistant = clean_recipe == "openclaw" or "openclaw" in mid.lower()
                items.append(
                    {
                        "id": mid,
                        "name": mname,
                        "description": desc,
                        "kind": "assistant" if is_assistant else "model",
                        "target_field": "model",
                        "suggested_bot_id": _slugify_bot_id(
                            mname or mid, clean_recipe or "openai-bot"
                        ),
                    }
                )
        if not items:
            for mid in _extract_models_from_payload(m_payload):
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                items.append(
                    {
                        "id": mid,
                        "name": mid,
                        "description": "",
                        "kind": "assistant" if clean_recipe == "openclaw" else "model",
                        "target_field": "model",
                        "suggested_bot_id": _slugify_bot_id(mid, clean_recipe or "openai-bot"),
                    }
                )
        return {
            "ok": True,
            "supported": True,
            "recipe_id": clean_recipe or "openai-compatible",
            "target_field": "model",
            "count": len(items),
            "items": items,
            "workspaces": [],
            "detail": (
                t("northbridge.remote_list.found_models", lang=lang, count=len(items))
                if items
                else t("northbridge.remote_list.empty", lang=lang)
            ),
        }
    except NetGuardError:
        raise
    except ValueError:
        return {
            "ok": False,
            "supported": True,
            "code": "UPSTREAM_INVALID_RESPONSE",
            "recipe_id": clean_recipe or mode,
            "target_field": "coze_bot_id" if mode == "coze" else "model",
            "count": 0,
            "items": [],
            "workspaces": [],
            "detail": t("northbridge.remote_list.invalid_response", lang=lang),
        }
    except httpx.HTTPError as exc:
        safe_err = _sanitize_remote_error(str(exc), secrets_to_mask)
        return {
            "ok": False,
            "supported": True,
            "code": "NETWORK_ERROR",
            "recipe_id": clean_recipe or mode,
            "target_field": "coze_bot_id" if mode == "coze" else "model",
            "count": 0,
            "items": [],
            "workspaces": [],
            "detail": t("northbridge.remote_list.network_error", lang=lang, error=safe_err),
        }
    finally:
        if owns_client:
            await client.aclose()


__all__ = [
    "DiscoveredBotCandidate",
    "discover_local_bots",
    "list_remote_assistants",
    "sniff_bot_url",
    "validate_remote_catalog_url",
]
