"""BotBod M2-5 六大物理工具契约、官方测试向量对拍与安全拒绝边界测试。"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from mcp_test_helpers import (
    DeviceResponderScript,
    TokenMintFactory,
    build_isolated_config,
    open_mcp_asgi_session,
    register_virtual_device,
    run_virtual_device_responder,
)

from botbod_hub.core.hub_core import HubCore
from botbod_hub.mcp_server import create_mcp_app, load_mcp_contracts


def _load_mcp_vectors() -> dict[str, Any]:
    here = Path(__file__).resolve()
    for parent in (here, *here.parents):
        cand = parent / "spec" / "test-vectors" / "vectors" / "mcp_physical_cases.json"
        if cand.is_file():
            return json.loads(cand.read_text(encoding="utf-8"))
    raise FileNotFoundError("未找到 spec/test-vectors/vectors/mcp_physical_cases.json")


async def test_replay_official_mcp_physical_vectors(tmp_path: Path) -> None:
    """加载 mcp_physical_cases.json 回放全部合法向量并用 outputSchema 校验真实返回。"""
    vectors = _load_mcp_vectors()
    contracts = load_mcp_contracts()
    factory = TokenMintFactory(algorithm="HS256")
    node_id = "esp32-desk-01"
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        camera_authorized_nodes=(node_id,),
        approval_timeout_s=0.2,
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(
            core,
            node_id,
            display_name="桌面小鸭一号",
            model_id="esp32s3-round-lcd",
            has_camera=True,
            camera_authorized=True,
            sensors=("temperature_c", "ambient_lux"),
        )
        mcp_app = create_mcp_app(core)
        # 对 botbod_capture_snapshot 的 require_fresh_confirm 向量予以确认通过
        script = DeviceResponderScript(approval_decision="approve")
        async with run_virtual_device_responder(core, node_id=node_id, script=script):
            async with mcp_app.router.lifespan_context(mcp_app):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    for case in vectors["valid_tool_cases"]:
                        tool_name = case["tool"]
                        inp = dict(case["input"])
                        # 向量中 60s 阻塞超时已在专门单测验证，此处聚焦合法返回对拍
                        if tool_name == "botbod_ask_approval":
                            # 先跳过长 60s 阻塞，在单独测试用短超时；此处快速放行或用默认超时
                            continue
                        res = await sess.call_tool(tool_name, inp)
                        assert res.is_error is False, f"{tool_name} 向量执行失败: {res.content}"
                        assert isinstance(res.structured_content, dict)
                        contracts.tools[tool_name].output_validator.validate(res.structured_content)

                    # 验证 negative_cases 中的 open_mic 注入向量被真实阻断
                    open_mic_inp = dict(vectors["negative_cases"]["botbod_speak_with_open_mic"])
                    bad_res = await sess.call_tool("botbod_speak", open_mic_inp)
                    assert bad_res.is_error is True
                    assert isinstance(bad_res.structured_content, dict)
                    assert bad_res.structured_content["code"] == "MIC_REMOTE_ACTIVATION_FORBIDDEN"
                    contracts.error_validator.validate(bad_res.structured_content)
    finally:
        await core.shutdown()


async def test_unknown_tool_and_schema_validation_rejections(tmp_path: Path) -> None:
    """TC-F16-L2-03/04 与禁区防绕过：未知工具、缺必填 title、listen_after/嵌套 open_mic 拦截。"""
    contracts = load_mcp_contracts()
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        node_id = "node-schema-01"
        await register_virtual_device(core, node_id)
        mcp_app = create_mcp_app(core)
        sub = core.subscribe_events(node_id=node_id)

        async with mcp_app.router.lifespan_context(mcp_app):
            async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                # 1. 未知工具名 botbod_delete_system 返回标准错误，且不破坏后续工具调用
                res_unk = await sess.call_tool("botbod_delete_system", {"force": True})
                assert res_unk.is_error is True
                res_list = await sess.call_tool("botbod_list_devices", {})
                assert res_list.is_error is False

                # 2. botbod_show_card 缺失 title -> isError=True 且消息指明缺失 title
                res_missing_title = await sess.call_tool("botbod_show_card", {"body": "缺少标题"})
                assert res_missing_title.is_error is True
                assert "title" in res_missing_title.content[0].text.lower()
                assert isinstance(res_missing_title.structured_content, dict)
                contracts.error_validator.validate(res_missing_title.structured_content)

                # 3. botbod_speak 夹带 open_mic / listen_after 绝不被 Pydantic extra=ignore 吞掉
                for forbidden_key in ("open_mic", "listen_after", "enable_mic"):
                    res_mic = await sess.call_tool(
                        "botbod_speak",
                        {"node_id": node_id, "text": "违规试探", forbidden_key: True},
                    )
                    assert res_mic.is_error is True
                    assert res_mic.structured_content is not None
                    assert res_mic.structured_content["code"] == "MIC_REMOTE_ACTIVATION_FORBIDDEN"
                    contracts.error_validator.validate(res_mic.structured_content)

        assert sub.qsize == 0, "所有 Schema 与禁区拦截不得向设备投递任何事件"
        sub.close()
        assert core.ledger.verify().passed is True
    finally:
        await core.shutdown()


async def test_list_devices_speak_and_show_card_contract_adapters_and_dnd_rate_limit(
    tmp_path: Path,
) -> None:
    """验证 list_devices 脱敏、speak 缺省节点/音量限幅/DND、show_card displayed/truncated/限流。"""
    contracts = load_mcp_contracts()
    factory = TokenMintFactory(algorithm="HS256")
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        max_volume_pct=75,
        card_rate_limit_per_min=2,
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        node_id = "node-card-speak-01"
        await register_virtual_device(
            core,
            node_id,
            screen_width=240,
            screen_height=240,
            lan_ipv4="10.10.99.2",
            network_ssid="HiddenCorpWLAN",
        )
        mcp_app = create_mcp_app(core)

        async with run_virtual_device_responder(core, node_id=node_id) as script:
            async with mcp_app.router.lifespan_context(mcp_app):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    # 1. botbod_list_devices：剥离顶层 audit_entry_hash，且零 IP/SSID/touch 泄露
                    r_list = await sess.call_tool("botbod_list_devices", {"include_guide": True})
                    assert r_list.is_error is False
                    assert "audit_entry_hash" not in r_list.structured_content
                    contracts.tools["botbod_list_devices"].output_validator.validate(
                        r_list.structured_content
                    )
                    dumped = json.dumps(r_list.structured_content, ensure_ascii=False)
                    assert "10.10.99.2" not in dumped
                    assert "HiddenCorpWLAN" not in dumped
                    assert '"touch"' not in dumped

                    # 2. botbod_speak：缺省 node_id 自动解析、剥离 message_id、音量限幅 100->75
                    r_spk = await sess.call_tool(
                        "botbod_speak",
                        {"text": "音量限幅测试", "volume_pct": 100},
                    )
                    assert r_spk.is_error is False
                    assert "message_id" not in r_spk.structured_content
                    assert r_spk.structured_content["node_id"] == node_id
                    assert r_spk.structured_content["applied_volume_pct"] == 75
                    contracts.tools["botbod_speak"].output_validator.validate(
                        r_spk.structured_content
                    )

                    # 3. botbod_show_card：delivered->displayed 及 truncated 布尔判定
                    r_card1 = await sess.call_tool(
                        "botbod_show_card",
                        {"title": "短卡片", "body": "构建完成"},
                    )
                    assert r_card1.is_error is False
                    assert "delivered" not in r_card1.structured_content
                    assert r_card1.structured_content["displayed"] is True
                    assert r_card1.structured_content["truncated"] is False
                    contracts.tools["botbod_show_card"].output_validator.validate(
                        r_card1.structured_content
                    )

                    r_card2 = await sess.call_tool(
                        "botbod_show_card",
                        {"node_id": node_id, "title": "长卡片", "body": "字" * 600},
                    )
                    assert r_card2.is_error is False
                    assert r_card2.structured_content["truncated"] is True

                    # 4. 第 3 次刷新触发滑窗限流 RATE_LIMITED
                    r_card3 = await sess.call_tool(
                        "botbod_show_card",
                        {"node_id": node_id, "title": "超频", "body": "第3次"},
                    )
                    assert r_card3.is_error is True
                    assert r_card3.structured_content["code"] == "RATE_LIMITED"
                    contracts.error_validator.validate(r_card3.structured_content)

                    # 5. 开启 DND：normal 语音被拒 DND_ACTIVE，critical 豁免放行
                    core.registry.set_dnd(node_id, True)
                    r_dnd_block = await sess.call_tool(
                        "botbod_speak",
                        {"node_id": node_id, "text": "普通打扰", "urgency": "normal"},
                    )
                    assert r_dnd_block.is_error is True
                    assert r_dnd_block.structured_content["code"] == "DND_ACTIVE"
                    contracts.error_validator.validate(r_dnd_block.structured_content)

                    r_dnd_crit = await sess.call_tool(
                        "botbod_speak",
                        {"node_id": node_id, "text": "紧急告警", "urgency": "critical"},
                    )
                    assert r_dnd_crit.is_error is False

            assert any(ev.event_type == "tts_audio" for ev in script.observed_events)
            assert any(ev.event_type == "assistant_card" for ev in script.observed_events)
    finally:
        await core.shutdown()


async def test_capture_snapshot_normalization_fresh_confirm_led_guard_and_timeout(
    tmp_path: Path,
) -> None:
    """验证拍照鉴权、image_b64 归一化、require_fresh_confirm、led_indicator_lit 闭锁与超时映射。"""
    contracts = load_mcp_contracts()
    factory = TokenMintFactory(algorithm="HS256")
    node_id = "node-cam-01"
    cfg = build_isolated_config(
        tmp_path,
        oauth_public_key=factory.verification_key,
        approval_timeout_s=0.3,
    )
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(
            core,
            node_id,
            has_camera=True,
            camera_authorized=False,
            sensors=("temperature_c",),
        )
        mcp_app = create_mcp_app(core)

        async with mcp_app.router.lifespan_context(mcp_app):
            # 1. 未开启本地相机授权时返回 CAMERA_DISABLED
            async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                r_unauth = await sess.call_tool(
                    "botbod_capture_snapshot",
                    {"node_id": node_id, "reason": "测试未授权"},
                )
                assert r_unauth.is_error is True
                assert r_unauth.structured_content["code"] == "CAMERA_DISABLED"
                contracts.error_validator.validate(r_unauth.structured_content)

            # 开启本地相机授权
            core.registry.set_camera_authorized(node_id, True)

            # 2. require_fresh_confirm=True 且用户拒绝 -> 阻断且绝不发 camera.capture
            deny_script = DeviceResponderScript(approval_decision="deny")
            async with run_virtual_device_responder(core, node_id=node_id, script=deny_script):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r_fresh_deny = await sess.call_tool(
                        "botbod_capture_snapshot",
                        {
                            "node_id": node_id,
                            "reason": "敏感区域拍照",
                            "require_fresh_confirm": True,
                        },
                    )
                    assert r_fresh_deny.is_error is True
                    assert r_fresh_deny.structured_content["code"] == "CAMERA_DISABLED"
            assert not any(
                ev.event_type == "device_invoke"
                and ev.payload.get("command") == "camera.capture"
                for ev in deny_script.observed_events
            )

            # 3. 设备返回 image_b64 且缺少 byte_length/image_sha256 -> 自动归一化并剥离多余 node_id
            raw_img = b"\xff\xd8\xff\xe0BOTBOD_CAM_FRAME\xff\xd9"
            captured_params: list[dict[str, Any]] = []

            def _cam_legacy_b64(payload: dict[str, Any]) -> dict[str, Any]:
                captured_params.append(dict(payload.get("params") or {}))
                return {
                    "mime_type": "image/jpeg",
                    "image_b64": base64.b64encode(raw_img).decode("ascii"),
                    "led_indicator_lit": True,
                }

            ok_script = DeviceResponderScript(
                approval_decision="approve",
                camera_handler=_cam_legacy_b64,
            )
            async with run_virtual_device_responder(core, node_id=node_id, script=ok_script):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r_ok = await sess.call_tool(
                        "botbod_capture_snapshot",
                        {
                            "node_id": node_id,
                            "reason": "确认后拍照",
                            "max_width": 800,
                            "require_fresh_confirm": True,
                        },
                    )
                    assert r_ok.is_error is False
                    out = r_ok.structured_content
                    assert "node_id" not in out
                    assert out["captured"] is True
                    assert out["byte_length"] == len(raw_img)
                    assert out["image_sha256"] == hashlib.sha256(raw_img).hexdigest()
                    assert out["led_indicator_lit"] is True
                    contracts.tools["botbod_capture_snapshot"].output_validator.validate(out)
            assert captured_params and captured_params[0]["resolution"] == "800x600"

            # 4. 设备回报 led_indicator_lit=False -> 强制故障闭锁拒绝返回照片
            no_led_script = DeviceResponderScript(
                camera_handler=lambda _p: {
                    "mime_type": "image/jpeg",
                    "image_base64": base64.b64encode(raw_img).decode("ascii"),
                    "led_indicator_lit": False,
                }
            )
            async with run_virtual_device_responder(core, node_id=node_id, script=no_led_script):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r_no_led = await sess.call_tool(
                        "botbod_capture_snapshot",
                        {"node_id": node_id, "reason": "不亮灯拦截测试"},
                    )
                    assert r_no_led.is_error is True
                    assert r_no_led.structured_content["code"] == "CAMERA_DISABLED"
                    contracts.error_validator.validate(r_no_led.structured_content)

            # 5. 设备调用超时映射为 FAIL_CLOSED_INTERNAL_ERROR 且 retryable=True
            orig_invoke = core._dispatch_device_invoke

            async def _fast_timeout_invoke(**kwargs: Any) -> dict[str, Any]:
                kwargs["timeout_s"] = 0.05
                return await orig_invoke(**kwargs)

            core._dispatch_device_invoke = _fast_timeout_invoke  # type: ignore[method-assign]
            timeout_script = DeviceResponderScript(ignore_device_invoke=True)
            async with run_virtual_device_responder(
                core, node_id=node_id, script=timeout_script
            ):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r_to = await sess.call_tool(
                        "botbod_capture_snapshot",
                        {"node_id": node_id, "reason": "超时映射验证"},
                    )
                    assert r_to.is_error is True
                    assert r_to.structured_content["code"] == "FAIL_CLOSED_INTERNAL_ERROR"
                    assert r_to.structured_content["retryable"] is True
                    contracts.error_validator.validate(r_to.structured_content)
    finally:
        await core.shutdown()


async def test_read_sensors_scalar_normalization_unsupported_and_ledger_failure(
    tmp_path: Path,
) -> None:
    """验证传感器标量归一化、未声明传感器返 SENSOR_UNSUPPORTED 与账本写入异常闭锁。"""
    contracts = load_mcp_contracts()
    factory = TokenMintFactory(algorithm="HS256")
    node_id = "node-sensor-01"
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(
            core,
            node_id,
            sensors=("temperature_c", "humidity"),
        )
        mcp_app = create_mcp_app(core)

        # 设备返回标量读数且省略 captured_at_ms
        scalar_script = DeviceResponderScript(
            sensor_handler=lambda _p: {
                "readings": {
                    "temperature_c": 25.4,
                    "humidity": 48,
                }
            }
        )
        async with run_virtual_device_responder(core, node_id=node_id, script=scalar_script):
            async with mcp_app.router.lifespan_context(mcp_app):
                async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                    r_ok = await sess.call_tool(
                        "botbod_read_sensors",
                        {"node_id": node_id, "sensor_names": ["temperature_c", "humidity"]},
                    )
                    assert r_ok.is_error is False
                    out = r_ok.structured_content
                    assert out["readings"]["temperature_c"] == {
                        "value": 25.4,
                        "unit": "C",
                        "status": "ok",
                    }
                    assert out["readings"]["humidity"] == {
                        "value": 48,
                        "unit": "%",
                        "status": "ok",
                    }
                    contracts.tools["botbod_read_sensors"].output_validator.validate(out)

                    # 请求未声明传感器 -> SENSOR_UNSUPPORTED
                    r_bad = await sess.call_tool(
                        "botbod_read_sensors",
                        {"node_id": node_id, "sensor_names": ["radiation_msv"]},
                    )
                    assert r_bad.is_error is True
                    assert r_bad.structured_content["code"] == "SENSOR_UNSUPPORTED"
                    contracts.error_validator.validate(r_bad.structured_content)

                    # 模拟审计账本写入异常 -> 故障闭锁 AUDIT_LEDGER_FAILURE
                    orig_append = core.ledger.append

                    def _broken_append(**_kwargs: Any) -> str:
                        from botbod_hub.security.errors import AuditLedgerError

                        raise AuditLedgerError("模拟磁盘已满无法追加账本")

                    core.ledger.append = _broken_append  # type: ignore[method-assign]
                    try:
                        r_ledger_err = await sess.call_tool(
                            "botbod_read_sensors",
                            {"node_id": node_id},
                        )
                        assert r_ledger_err.is_error is True
                        assert r_ledger_err.structured_content["code"] == "AUDIT_LEDGER_FAILURE"
                        contracts.error_validator.validate(r_ledger_err.structured_content)
                    finally:
                        core.ledger.append = orig_append  # type: ignore[method-assign]

                    # 设备传感器调用超时 -> FAIL_CLOSED_INTERNAL_ERROR(retryable=True)
                    orig_invoke = core._dispatch_device_invoke

                    async def _fast_sensor_timeout(**kwargs: Any) -> dict[str, Any]:
                        kwargs["timeout_s"] = 0.05
                        return await orig_invoke(**kwargs)

                    core._dispatch_device_invoke = _fast_sensor_timeout  # type: ignore[method-assign]
                    try:
                        scalar_script.ignore_device_invoke = True
                        r_sensor_to = await sess.call_tool(
                            "botbod_read_sensors",
                            {"node_id": node_id, "sensor_names": ["temperature_c"]},
                        )
                        assert r_sensor_to.is_error is True
                        assert (
                            r_sensor_to.structured_content["code"]
                            == "FAIL_CLOSED_INTERNAL_ERROR"
                        )
                        assert r_sensor_to.structured_content["retryable"] is True
                        contracts.error_validator.validate(r_sensor_to.structured_content)
                    finally:
                        core._dispatch_device_invoke = orig_invoke  # type: ignore[method-assign]
    finally:
        await core.shutdown()


async def test_botbod_speak_emotion_gesture_schema_passthrough_and_inference(
    tmp_path: Path,
) -> None:
    """验证 botbod_speak 的 emotion/gesture 契约声明、显式透传、别名归一、自动推断及类型拦截。"""
    contracts = load_mcp_contracts()
    speak_spec = contracts.tools["botbod_speak"]
    assert "emotion" in speak_spec.input_schema["properties"]
    assert "gesture" in speak_spec.input_schema["properties"]
    assert "emotion" in speak_spec.description and "gesture" in speak_spec.description

    factory = TokenMintFactory(algorithm="HS256")
    node_id = "node-speak-cue-01"
    cfg = build_isolated_config(tmp_path, oauth_public_key=factory.verification_key)
    core = HubCore(cfg)
    await core.startup()
    try:
        await register_virtual_device(core, node_id)
        mcp_app = create_mcp_app(core)
        sub_tts = core.subscribe_events(node_id=node_id, event_types=("tts_audio",))

        async with mcp_app.router.lifespan_context(mcp_app):
            async with open_mcp_asgi_session(mcp_app, factory.mint_token()) as sess:
                # 1. 显式传入标准 emotion + gesture
                r1 = await sess.call_tool(
                    "botbod_speak",
                    {
                        "node_id": node_id,
                        "text": "今晚一起去庆祝吧",
                        "emotion": "excited",
                        "gesture": "bounce",
                    },
                )
                assert r1.is_error is False
                speak_spec.output_validator.validate(r1.structured_content)
                ev1 = await sub_tts.get()
                assert ev1.payload["avatar_cue"]["emotion"] == "excited"
                assert ev1.payload["avatar_cue"]["gesture"] == "bounce"
                assert ev1.payload["avatar_cue"]["source"] == "explicit"

                # 2. 传入别名 emotion="cheerful" 且省略 gesture -> 归一为 happy + 默认 wave
                r2 = await sess.call_tool(
                    "botbod_speak",
                    {
                        "node_id": node_id,
                        "text": "这是一条常规播报",
                        "emotion": "cheerful",
                    },
                )
                assert r2.is_error is False
                speak_spec.output_validator.validate(r2.structured_content)
                ev2 = await sub_tts.get()
                assert ev2.payload["avatar_cue"]["emotion"] == "happy"
                assert ev2.payload["avatar_cue"]["gesture"] == "wave"
                assert ev2.payload["avatar_cue"]["source"] == "explicit"

                # 3. 省略 emotion/gesture -> 中枢自动按语境推断
                r3 = await sess.call_tool(
                    "botbod_speak",
                    {
                        "node_id": node_id,
                        "text": "恭喜你，发版全部搞定啦！",
                    },
                )
                assert r3.is_error is False
                speak_spec.output_validator.validate(r3.structured_content)
                ev3 = await sub_tts.get()
                assert ev3.payload["avatar_cue"]["emotion"] == "excited"
                assert ev3.payload["avatar_cue"]["gesture"] == "celebrate"
                assert ev3.payload["avatar_cue"]["pace"] == "lively"
                assert ev3.payload["avatar_cue"]["source"] == "inferred"

                # 4. 非法类型 emotion=123 被 StrictSchemaTool 拒绝
                r_bad = await sess.call_tool(
                    "botbod_speak",
                    {
                        "node_id": node_id,
                        "text": "非法类型测试",
                        "emotion": 123,
                    },
                )
                assert r_bad.is_error is True
                assert r_bad.structured_content is not None
                assert r_bad.structured_content["code"] == "POLICY_BLOCKED"
                contracts.error_validator.validate(r_bad.structured_content)

        sub_tts.close()
        ledger_raw = cfg.audit_ledger_path.read_text(encoding="utf-8")
        assert '"emotion": "excited"' in ledger_raw
        assert '"gesture": "bounce"' in ledger_raw
        assert core.ledger.verify().passed is True
    finally:
        await core.shutdown()
