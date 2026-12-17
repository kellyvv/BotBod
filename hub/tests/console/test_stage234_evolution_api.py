"""第二、三、四阶段控制台演进 API 端到端集成测试（带管理员认证与 CSRF 守卫）。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from botbod_hub.app import create_app
from botbod_hub.config import HubConfig
from botbod_hub.console.bootstrap import apply_auto_bootstrap
from botbod_hub.core.models import OutboundEvent, TurnContext


class _CollabTestAdapter:
    """实现 BotAdapterProtocol 六大接口，
    用于验证受控协作经真实北桥 router.dispatch_turn + event_bus 调度。
    """

    def __init__(self, bot_id: str, reply_text: str) -> None:
        self.bot_id = bot_id
        self._reply_text = reply_text
        self._sinks: list[Any] = []
        self.received_prompts: list[str] = []

    async def health_check(self) -> dict[str, Any]:
        return {"healthy": True, "status": "ok", "latency_ms": 1.0, "detail": "ok"}

    async def dispatch_turn(self, turn_ctx: TurnContext) -> dict[str, Any]:
        self.received_prompts.append(turn_ctx.text or "")
        task_id = f"task-{turn_ctx.turn_id}"

        async def _emit() -> None:
            for sink in list(self._sinks):
                emit_fn = getattr(sink, "emit", sink)
                await emit_fn(
                    OutboundEvent.text_delta(
                        node_id=turn_ctx.node_id,
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        text=self._reply_text,
                        task_id=task_id,
                        final=True,
                        turn_id=turn_ctx.turn_id,
                    )
                )
                await emit_fn(
                    OutboundEvent.task_done(
                        node_id=turn_ctx.node_id,
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        task_id=task_id,
                        summary_text=self._reply_text,
                        turn_id=turn_ctx.turn_id,
                    )
                )

        asyncio.create_task(_emit())
        return {
            "accepted": True,
            "task_id": task_id,
            "status": "running",
            "accepted_at_ms": 1000,
        }

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        return {"task_id": task_id, "cancelled": True, "final_state": "cancelled"}

    async def submit_approval(self, approval_id: str, decision: Any) -> dict[str, Any]:
        del decision
        return {"accepted": True, "approval_id": approval_id}

    async def subscribe_events(self, sink: Any) -> None:
        self._sinks.append(sink)

    async def open_voice_stream(self, session: Any) -> dict[str, Any]:
        del session
        return {"stream_id": "vs-1", "session_id": "s-1", "active": True}


def _build_app(tmp_path: Path) -> Any:
    base_cfg = HubConfig(
        http_host="127.0.0.1",
        http_port=8080,
        mcp_port=8081,
        db_path=tmp_path / "db" / "botbod.sqlite3",
        audit_ledger_path=tmp_path / "audit" / "ledger.jsonl",
        media_stub_mode="enabled",
    )
    cfg, _ = apply_auto_bootstrap(base_cfg, auto_bootstrap=True)
    extra = dict(cfg.extra_sections or {})
    extra["console"] = {"auto_bootstrapped": True}
    cfg = cfg.model_copy(update={"extra_sections": extra})
    return create_app(cfg, mount_mcp=True, mount_console=True)


def _init_auth(client: TestClient) -> dict[str, str]:
    resp = client.post(
        "/api/console/bootstrap/init",
        json={
            "hub_name": "演进测试中枢",
            "admin_password": "safe-password-123",
            "network_mode": "lan",
            "public_base_url": "",
        },
    )
    assert resp.status_code == 200, resp.text
    return {"X-BotBod-CSRF": resp.json()["csrf_token"]}


def test_evolution_api_end_to_end_stage2_stage3_stage4(tmp_path: Path) -> None:
    """全链路验证伙伴、缓冲、主动消息、专注、构建、规则、记忆与协作 API。"""
    app = _build_app(tmp_path)
    adapter_a = _CollabTestAdapter("bot-a", "认同：已完成二三四阶段核心整改\n需要补跑回归测试")
    adapter_b = _CollabTestAdapter(
        "bot-b",
        "认同：已完成二三四阶段核心整改\n遗漏：缺少独立构建 Webhook 验签测试",
    )
    app.state.core.router.register_adapter("bot-a", adapter_a, make_default=True)
    app.state.core.router.register_adapter("bot-b", adapter_b)
    with TestClient(app) as client:
        # 未登录禁止访问
        unauth = client.get("/api/console/evolution/overview")
        assert unauth.status_code == 401

        headers = _init_auth(client)

        # 1. 伙伴身份档案更新与夜间静默设置
        r_prof = client.put(
            "/api/console/evolution/profile",
            headers=headers,
            json={
                "display_name": "桌边搭档",
                "persona_style": "简洁直白",
                "quiet_start_hour": 22,
                "quiet_end_hour": 7,
            },
        )
        assert r_prof.status_code == 200, r_prof.text
        assert r_prof.json()["profile"]["display_name"] == "桌边搭档"

        # 2. 自适应缓冲档位与夜间静默主动消息
        r_buf = client.post(
            "/api/console/evolution/playout/buffer",
            headers=headers,
            json={"node_id": "screen-1", "prebuf_ms": 120, "reason": "lan_fast"},
        )
        assert r_buf.status_code == 200, r_buf.text
        assert r_buf.json()["config"]["prebuf_ms"] == 120

        r_ntc_bad = client.post(
            "/api/console/evolution/proactive/notice",
            headers=headers,
            json={
                "node_id": "screen-1",
                "title": "非法分类",
                "summary": "应被枚举拦截",
                "category": "reminder",
            },
        )
        assert r_ntc_bad.status_code == 422

        r_ntc = client.post(
            "/api/console/evolution/proactive/notice",
            headers=headers,
            json={
                "node_id": "screen-1",
                "title": "构建失败",
                "summary": "测试超时",
                "category": "build",
                "hour_24": 23,
            },
        )
        assert r_ntc.status_code == 200, r_ntc.text
        assert r_ntc.json()["notice"]["silent_only"] is True
        assert r_ntc.json()["notice"]["wake_screen"] is False

        # 2.5 设备授权读写 API 校验
        r_grant = client.put(
            "/api/console/evolution/device-grants/screen-1",
            headers=headers,
            json={"can_speak": True, "can_approve": True, "can_handoff": True},
        )
        assert r_grant.status_code == 200, r_grant.text
        assert r_grant.json()["grant"]["can_handoff"] is True
        r_grants_list = client.get("/api/console/evolution/device-grants")
        assert r_grants_list.status_code == 200
        assert any(g["node_id"] == "screen-1" for g in r_grants_list.json()["device_grants"])

        # 3. 专注计时 + 远程构建委托 + 三事实确认 + 次日换智能体追问
        r_focus = client.post(
            "/api/console/evolution/jobs/focus",
            headers=headers,
            json={"node_id": "screen-1", "duration_sec": 1500, "purpose": "专注写代码"},
        )
        assert r_focus.status_code == 200, r_focus.text
        focus_id = r_focus.json()["focus_session"]["session_id"]
        r_focus_done = client.post(
            f"/api/console/evolution/jobs/focus/{focus_id}/complete",
            headers=headers,
        )
        assert r_focus_done.status_code == 200, r_focus_done.text

        r_watch = client.post(
            "/api/console/evolution/jobs/build-watch",
            headers=headers,
            json={
                "project": "botbod",
                "build_number": "42",
                "target_node_id": "screen-1",
                "require_confirm": False,
                "allowed_followup_bots": ["bot-a", "bot-b"],
            },
        )
        assert r_watch.status_code == 200, r_watch.text
        watch_job_id = r_watch.json()["result"]["job"]["job_id"]

        r_ingest = client.post(
            "/api/console/evolution/jobs/build-event",
            headers=headers,
            json={
                "source": "github_actions",
                "source_event_id": "gh-run-42",
                "project": "botbod",
                "build_number": "42",
                "outcome": "failed",
                "error_reason": "单元测试超时",
                "target_node_id": "screen-1",
                "watch_job_id": watch_job_id,
                "local_hour": 23,
            },
        )
        assert r_ingest.status_code == 200, r_ingest.text
        assert r_ingest.json()["ingest"]["job"]["task_fact"]["status"] == "failed"

        r_followup = client.get(
            "/api/console/evolution/jobs/followup",
            params={"query": watch_job_id, "bot_id": "bot-b", "node_id": "screen-1"},
        )
        assert r_followup.status_code == 200, r_followup.text
        assert r_followup.json()["followup"]["allowed"] is True

        r_ack = client.post(
            f"/api/console/evolution/jobs/{watch_job_id}/ack",
            headers=headers,
            json={"ack_text": "知道了", "ack_node_id": "screen-1"},
        )
        assert r_ack.status_code == 200, r_ack.text
        assert r_ack.json()["result"]["job"]["user_ack"]["acknowledged"] is True

        # 4. 长期记忆确认 + 依赖规则预演保存 + 删除记忆自动暂停依赖规则
        r_mem = client.post(
            "/api/console/evolution/memories",
            headers=headers,
            json={
                "category": "preference",
                "key_name": "night_quiet",
                "content": "晚上 22 点以后只显示不播报",
                "confirm_immediately": True,
            },
        )
        assert r_mem.status_code == 200, r_mem.text
        mem_id = r_mem.json()["memory"]["memory_id"]

        r_comp = client.post(
            "/api/console/evolution/rules/compile",
            headers=headers,
            json={
                "natural_text": (
                    "以后每次项目构建完成，成功就显示一下，失败告诉我原因，晚上别出声"
                )
            },
        )
        assert r_comp.status_code == 200, r_comp.text
        assert len(r_comp.json()["preview"]["branches"]) == 3

        r_rule = client.post(
            "/api/console/evolution/rules",
            headers=headers,
            json={
                "natural_text": "以后每次项目构建完成，成功就显示一下，失败告诉我原因，晚上别出声",
                "dependent_memory_ids": [mem_id],
            },
        )
        assert r_rule.status_code == 200, r_rule.text
        rule_id = r_rule.json()["rule"]["rule_id"]

        r_del_mem = client.delete(
            f"/api/console/evolution/memories/{mem_id}",
            headers=headers,
        )
        assert r_del_mem.status_code == 200, r_del_mem.text
        assert rule_id in r_del_mem.json()["receipt"]["paused_rule_ids"]

        # 5. 四句指令分类
        r_intent = client.post(
            "/api/console/evolution/control-intent",
            headers=headers,
            json={"utterance": "停，别念了"},
        )
        assert r_intent.status_code == 200, r_intent.text
        assert r_intent.json()["intent"]["intent"] == "stop_playout"

        # 6. 受控多智能体协作：先验证未加载智能体拒造假共识与空 approval_id 强拦截，
        #    再注入真实适配器闭环执行
        r_col_unloaded = client.post(
            "/api/console/evolution/collaborations",
            headers=headers,
            json={
                "goal": "未加载校验",
                "shared_summary": "未启用任何北桥智能体",
                "node_id": "screen-1",
                "roles": [
                    {"bot_id": "unloaded-a", "role": "总结者", "instruction": "提炼要点"},
                    {"bot_id": "unloaded-b", "role": "核查者", "instruction": "只检查遗漏"},
                ],
            },
        )
        assert r_col_unloaded.status_code == 200, r_col_unloaded.text
        assert r_col_unloaded.json()["session"]["synthesis"] is None
        unloaded_cid = r_col_unloaded.json()["session"]["collab_id"]
        unloaded_aid = r_col_unloaded.json()["session"]["approval_id"]

        # 缺失 approval_id 必须拒绝绕过
        r_col_bypass = client.post(
            f"/api/console/evolution/collaborations/{unloaded_cid}/approve",
            headers=headers,
            json={"approved": True},
        )
        assert r_col_bypass.status_code in {400, 403}, r_col_bypass.text

        r_col_miss_run = client.post(
            f"/api/console/evolution/collaborations/{unloaded_cid}/approve",
            headers=headers,
            json={"approval_id": unloaded_aid, "approved": True},
        )
        assert r_col_miss_run.status_code == 200, r_col_miss_run.text
        miss_sess = r_col_miss_run.json()["session"]
        assert miss_sess["status"] == "failed"
        assert miss_sess["synthesis"]["consensus"] == []
        assert len(miss_sess["synthesis"]["missing_roles"]) == 2

        # 验证已加载的真实北桥适配器 bot-a / bot-b 真实调度、共识与遗漏聚合、以及定向追问
        r_col = client.post(
            "/api/console/evolution/collaborations",
            headers=headers,
            json={
                "goal": "汇总版本改动并检查遗漏",
                "shared_summary": "本次更新完成二三四阶段后端",
                "node_id": "screen-1",
                "roles": [
                    {"bot_id": "bot-a", "role": "总结者", "instruction": "提炼要点"},
                    {"bot_id": "bot-b", "role": "核查者", "instruction": "只检查遗漏"},
                ],
            },
        )
        assert r_col.status_code == 200, r_col.text
        collab_id = r_col.json()["session"]["collab_id"]
        approval_id = r_col.json()["session"]["approval_id"]

        r_col_run = client.post(
            f"/api/console/evolution/collaborations/{collab_id}/approve",
            headers=headers,
            json={"approval_id": approval_id, "approved": True},
        )
        assert r_col_run.status_code == 200, r_col_run.text
        col_sess = r_col_run.json()["session"]
        assert col_sess["status"] == "completed"
        assert len(adapter_a.received_prompts) == 1
        assert len(adapter_b.received_prompts) == 1
        assert col_sess["synthesis"]["missing_roles"] == []
        assert any("二三四阶段" in x for x in col_sess["synthesis"]["consensus"])
        assert any(d.get("type") == "omission_or_gap" for d in col_sess["synthesis"]["divergences"])

        r_col_fu = client.post(
            f"/api/console/evolution/collaborations/{collab_id}/followup",
            headers=headers,
            json={"target_bot_id": "bot-b", "question": "有没有漏掉边界测试？"},
        )
        assert r_col_fu.status_code == 200, r_col_fu.text
        assert len(adapter_b.received_prompts) == 2

        # 6.5 独立验签的外部构建 Webhook（免控制台 Cookie，强制 HMAC-SHA256 验签）
        wh_payload = json.dumps(
            {
                "source": "github_actions",
                "source_event_id": "wh-ext-run-99",
                "project": "botbod",
                "build_number": "99",
                "outcome": "failed",
                "error_reason": "容器构建失败",
                "target_node_id": "screen-1",
                "local_hour": 14,
            }
        ).encode("utf-8")
        r_wh_bad = client.post(
            "/webhooks/build-events",
            content=wh_payload,
            headers={"Content-Type": "application/json", "X-BotBod-Signature": "sha256=bad"},
        )
        assert r_wh_bad.status_code == 403

        wh_secret = str(app.state.config.provisioning_hmac_secret)
        good_sig = (
            "sha256="
            + hmac.new(wh_secret.encode("utf-8"), wh_payload, hashlib.sha256).hexdigest()
        )
        r_wh_ok = client.post(
            "/webhooks/build-events",
            content=wh_payload,
            headers={"Content-Type": "application/json", "X-BotBod-Signature": good_sig},
        )
        assert r_wh_ok.status_code == 200, r_wh_ok.text
        assert r_wh_ok.json()["ingest"]["job"]["task_fact"]["status"] == "failed"

        # 7. 总览接口返回完整聚合状态
        r_ov = client.get("/api/console/evolution/overview")
        assert r_ov.status_code == 200, r_ov.text
        ov = r_ov.json()
        assert ov["ok"] is True
        assert len(ov["jobs"]) >= 2
        assert len(ov["rules"]) >= 1
        assert len(ov["collaborations"]) >= 1
