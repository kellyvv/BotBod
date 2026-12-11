"""ReplyTracker 状态机完整边界单元测试（完整覆盖 ReplyTrackerTest.kt 全部 9 组用例及扩展）。"""

from __future__ import annotations

import json
from typing import Any

from botbod_adapter_muse_gadget.reply_tracker import ReplyTracker, extract_user_transcript


def _ev(seq: int, event: str, payload: dict[str, Any], **extra: Any) -> str:
    obj: dict[str, Any] = {"type": "event", "seq": seq, "event": event, "payload": payload}
    obj.update(extra)
    return json.dumps(obj, ensure_ascii=False)


def test_live_transcription_waits_for_ack_and_matches_exact_message_id() -> None:
    transcripts: list[str] = []
    replies: list[str] = []
    tracker = ReplyTracker(
        on_user_transcript=transcripts.append,
        on_reply=lambda _id, text, _done: replies.append(text),
    )
    tracker.feed_event(_ev(99, "agent.status", {}))
    tracker.begin()
    tracker.feed_event(
        _ev(1, "message.user", {"message_id": "previous-turn", "display_text": "Wrong parent"})
    )
    tracker.feed_event(
        _ev(
            2,
            "message.user",
            {
                "message_id": "voice-now",
                "display_text": "What is 23 minus 8?\n[file:audio/wav voice_note.wav]",
                "display_text_ready": False,
            },
        )
    )
    assert transcripts == []
    tracker.ack('{"result":{"message_id":"voice-now","reply_to_message_id":"previous-turn"}}')
    assert transcripts == ["What is 23 minus 8?"]
    assert replies == []
    assert tracker.last_seq == 99
    tracker.feed_event(
        _ev(
            100,
            "delta.message_done",
            {"id": "reply", "parent_message_id": "voice-now", "content": "15."},
        )
    )
    assert replies == ["15."]


def test_live_transcription_skips_placeholders_replays_and_canceled_turns() -> None:
    transcripts: list[str] = []
    tracker = ReplyTracker(
        on_user_transcript=transcripts.append,
        on_reply=lambda _id, _text, _done: None,
    )
    tracker.begin()
    tracker.ack('{"message_id":"first"}')
    tracker.feed_event(
        _ev(1, "message.user", {"message_id": "first", "display_text": "[Voice note]"})
    )
    tracker.feed_event(
        _ev(
            2,
            "message.user",
            {"message_id": "first", "display_text": " \n[file:audio/wav voice_note.wav]"},
        )
    )
    assert transcripts == []
    tracker.feed_event(
        _ev(3, "message.user", {"message_id": "first", "display_text": "First words"})
    )
    tracker.feed_event(
        _ev(3, "message.user", {"message_id": "first", "display_text": "First words"})
    )
    tracker.cancel()
    tracker.feed_event(_ev(4, "message.user", {"message_id": "first", "display_text": "Canceled"}))
    tracker.begin()
    tracker.ack('{"message_id":"second"}')
    tracker.feed_event(
        _ev(5, "message.user", {"message_id": "first", "display_text": "Late first words"})
    )
    tracker.feed_event(
        _ev(6, "message.user", {"message_id": "second", "display_text": "Second words"})
    )
    assert transcripts == ["First words", "Second words"]


def test_transcription_uses_acknowledged_message_and_resets_between_turns() -> None:
    tracker = ReplyTracker(on_reply=lambda _id, _text, _done: None)
    tracker.feed_event(_ev(19, "message.user", {}))
    tracker.begin()
    assert tracker.last_seq == 19
    tracker.ack('{"result":{"message_id":"voice-now","reply_to_message_id":"previous-turn"}}')
    assert tracker.user_message_id == "voice-now"
    tracker.begin()
    assert tracker.user_message_id is None
    tracker.ack('{"reply_to_message_id":"parent-only"}')
    assert tracker.user_message_id is None


def test_history_transcription_requires_exact_user_id_and_skips_placeholders() -> None:
    history = {
        "ok": True,
        "result": {
            "chat_events": [
                {
                    "event_name": "message.user",
                    "message_id": "old",
                    "display_text_ready": True,
                    "display_text": "Earlier words",
                },
                {
                    "event_name": "message.assistant",
                    "message_id": "now",
                    "display_text_ready": True,
                    "display_text": "Assistant, not user",
                },
                {
                    "event_name": "message.user",
                    "message_id": "now",
                    "display_text_ready": False,
                    "display_text": "[Voice note]",
                },
                {
                    "event_name": "message.user",
                    "message_id": "now",
                    "display_text_ready": True,
                    "display_text": "[Voice note]",
                },
                {
                    "event_name": "message.user",
                    "message_id": "now",
                    "display_text_ready": False,
                    "display_text": "What is 23 minus 8?\n[file:audio/wav voice_note.wav]",
                },
            ]
        },
    }
    assert extract_user_transcript(history, "now") == "What is 23 minus 8?"
    assert extract_user_transcript(history, "unrelated") is None
    assert extract_user_transcript(history, "") is None


def test_absent_or_pending_transcription_is_not_fabricated() -> None:
    assert extract_user_transcript({"ok": False, "result": {"chat_events": []}}, "now") is None
    assert (
        extract_user_transcript(
            {
                "ok": True,
                "result": {
                    "chat_events": [
                        {
                            "event_name": "message.user",
                            "message_id": "now",
                            "display_text_ready": True,
                            "display_text": "\n[file:audio/wav voice_note.wav]",
                        },
                        {
                            "event_name": "message.user",
                            "message_id": "now",
                            "display_text": "[Voice note]",
                        },
                    ]
                },
            },
            "now",
        )
        is None
    )
    assert (
        extract_user_transcript(
            {
                "ok": True,
                "result": {
                    "chat_events": [
                        {
                            "event_name": "message.user",
                            "message_id": "now",
                            "display_text": "User words",
                        }
                    ]
                },
            },
            "now",
        )
        == "User words"
    )


def test_early_replies_bound_to_ack_and_speech_starts_once() -> None:
    replies: list[tuple[str, str, bool]] = []
    spoken: list[str] = []

    def _on_reply(mid: str, text: str, done: bool) -> None:
        replies.append((mid, text, done))
        if done:
            spoken.append(mid)

    tracker = ReplyTracker(on_reply=_on_reply)
    tracker.feed_event(_ev(1, "delta.message_done", {"message_id": "history", "content": "Old"}))
    tracker.begin()
    tracker.feed_event(
        _ev(
            2,
            "delta.message_done",
            {"message_id": "other", "reply_to_message_id": "not-ours", "content": "Wrong"},
        )
    )
    tracker.feed_event(
        _ev(
            3,
            "delta.text_append",
            {"reply_to_message_id": "ours", "text": "Hello π"},
            message_id="reply",
        )
    )
    assert replies == []
    tracker.ack('{"result":{"message_id":"ours"}}')
    assert replies == [("reply", "Hello π", False)]
    tracker.feed_event(
        _ev(
            4,
            "message.assistant",
            {"id": "reply", "display_text_ready": False, "content": "Not ready"},
        )
    )
    assert spoken == []
    tracker.feed_event(_ev(5, "delta.message_done", {"id": "reply", "display_text": "Hello π"}))
    tracker.feed_event(_ev(6, "message.assistant", {"id": "reply", "content": "Hello π"}))
    assert spoken == ["reply"]
    assert replies[-1] == ("reply", "Hello π", True)
    assert len(replies) == 2


def test_old_turn_and_replay_cannot_leak_into_next_turn() -> None:
    spoken: list[str] = []
    tracker = ReplyTracker(on_reply=lambda mid, _txt, done: spoken.append(mid) if done else None)
    tracker.begin()
    tracker.ack('{"message_id":"first"}')
    tracker.feed_event(
        _ev(1, "delta.message_done", {"id": "r1", "parent_message_id": "first", "content": "First"})
    )
    tracker.begin()
    tracker.ack('{"message_id":"second"}')
    tracker.feed_event(
        _ev(
            2,
            "delta.message_done",
            {"id": "late", "parent_message_id": "first", "content": "Late"},
        )
    )
    tracker.feed_event(
        _ev(
            3,
            "delta.message_done",
            {"id": "r2", "parent_message_id": "second", "content": "Second"},
        )
    )
    tracker.feed_event(
        _ev(
            3,
            "delta.message_done",
            {"id": "duplicate", "parent_message_id": "second", "content": "Duplicate"},
        )
    )
    assert spoken == ["r1", "r2"]


def test_follow_up_stored_answer_with_older_sequence_is_delivered() -> None:
    done: list[str] = []
    tracker = ReplyTracker(
        on_reply=lambda mid, text, fin: done.append(f"{mid}:{text}") if fin else None
    )
    tracker.begin()
    tracker.ack('{"message_id":"ask"}')
    tracker.feed_event(_ev(900, "delta.message_done", {"message_id": "r1", "content": "One sec."}))
    tracker.feed_event(
        _ev(40, "message.assistant", {"message_id": "r1", "display_text": "One sec."})
    )
    tracker.feed_event(
        _ev(41, "message.assistant", {"message_id": "r2", "display_text": "Knicks won."})
    )
    tracker.feed_event(
        _ev(41, "message.assistant", {"message_id": "r2", "display_text": "Knicks won."})
    )
    assert done == ["r1:One sec.", "r2:Knicks won."]
    assert tracker.last_seq == 900


def test_structured_transcript_options_cards_browser_and_outside_events() -> None:
    replies: list[str] = []
    options: list[tuple[str, str, list[str]]] = []
    extras: list[tuple[str, dict[str, Any]]] = []
    outsides: list[tuple[str, str, bool]] = []
    images: list[tuple[str, list[str]]] = []
    activities: list[tuple[str, str]] = []

    tracker = ReplyTracker(
        on_reply=lambda _id, text, done: replies.append(text) if done else None,
        on_options=lambda mid, wid, lbls: options.append((mid, wid, lbls)),
        on_extra=lambda kind, data: extras.append((kind, data)),
        on_outside=lambda mid, text, unp: outsides.append((mid, text, unp)),
        on_images=lambda pid, paths: images.append((pid, paths)),
        on_activity=lambda code, detail: activities.append((code, detail)),
    )

    tracker.begin()
    tracker.ack('{"message_id":"user"}')
    tracker.feed_event(
        _ev(1, "delta.message_done", {"id": "empty", "transcript": {"messages": []}})
    )
    tracker.feed_event(
        _ev(
            2,
            "delta.message_done",
            {
                "id": "reply",
                "transcript": {
                    "messages": [
                        {"role": "user", "content": [{"type": "text", "text": "Ignore me"}]},
                        {
                            "role": "assistant",
                            "content": [
                                {"type": "text", "text": "Muse on "},
                                {"type": "image", "text": "Ignore image"},
                                {"type": "text", "text": "BotBod works."},
                            ],
                        },
                    ]
                },
                "widgets": [
                    {
                        "kind": "option",
                        "widget_id": "w-skip-actions",
                        "data": {"options": ["A", "B"], "option_actions": [{"type": "url"}]},
                    },
                    {
                        "kind": "option",
                        "widget_id": "w-valid",
                        "data": json.dumps({"options": ["确认", "取消"]}),
                    },
                    {
                        "kind": "hotel_results",
                        "widget_id": "w-hotel",
                        "data": {
                            "location": "Tokyo",
                            "hotels": [
                                {
                                    "name": "Park Hotel",
                                    "room_name": "King",
                                    "total_price": {"currency": "USD", "amount": "240"},
                                }
                            ],
                        },
                    },
                ],
            },
        )
    )
    assert replies == ["Muse on BotBod works."]
    assert options == [("reply", "w-valid", ["确认", "取消"])]
    assert any(k == "card" and "Park Hotel" in d["text"] for k, d in extras)

    tracker.feed_event(
        _ev(
            3,
            "agent.status",
            {"activity_code": "working", "activity_detail": "\u2066查天气\u2069"},
        )
    )
    assert activities == [("working", "查天气")]

    tracker.feed_event(
        _ev(
            4,
            "delta.presentation",
            {
                "id": "p-img",
                "kind": "image_options",
                "data": {"images": [{"path": "workspace/a.jpg"}]},
            },
        )
    )
    assert images == [("p-img", ["workspace/a.jpg"])]

    tracker.cancel()
    tracker.feed_event(_ev(5, "delta.message_done", {"message_id": "pro-1", "content": "记得喝水"}))
    assert outsides == [("pro-1", "记得喝水", True)]
