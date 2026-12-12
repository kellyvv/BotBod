"""BotBod 北桥自动发现引擎：本机 CLI 代理扫描、本地端口探活与智能地址嗅探（Paste Anything）。"""

from __future__ import annotations

import asyncio
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from botbod_hub.i18n import t
from botbod_hub.northbridge.drivers.a2a import fetch_agent_card
from botbod_hub.northbridge.drivers.base import is_loopback_url, validate_http_url
from botbod_hub.northbridge.recipes import DRIVER_METADATA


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


__all__ = [
    "DiscoveredBotCandidate",
    "discover_local_bots",
    "sniff_bot_url",
]
