"""BotBod 第四阶段受控多智能体协作编排器。

落地“让甲总结、乙只检查遗漏”的分工协作全流程：
1. 先生成 pending_approval 草案，清晰呈现共享摘要、各参与方职责与只读受限范围；
2. 仅在用户显式批准（approve_and_run）后按角色并发调用各方，每方独立超时保护；
3. 某方超时或出错时完整保留其他方已返回内容，并在汇总中显式标出缺项（missing_roles）；
4. 确定性提炼共识点（consensus）、分歧/遗漏点（divergences）与缺项，持久化至
   collaboration_sessions 表；
5. 支持定向只追问其中一方（followup_role），不打扰其余智能体。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text
from botbod_hub.core.identity import DEFAULT_OWNER_ID
from botbod_hub.storage.sqlite import UnifiedStorage

DispatchFn = Callable[[str, str, str], Any]


def _now_ms() -> int:
    return int(time.time() * 1000)


class CollaborationStatus(StrEnum):
    """受控多智能体协作会话状态机。"""

    PENDING_APPROVAL = "pending_approval"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class CollaborationRoleSpec:
    """单个参与协作智能体的分工与受限只读范围契约。"""

    bot_id: str
    role: str
    instruction: str
    access_scope: str = "read_only_summary"
    read_only: bool = True
    allowed_fields: tuple[str, ...] = ("goal", "shared_summary")

    def to_dict(self) -> dict[str, Any]:
        return {
            "bot_id": self.bot_id,
            "role": self.role,
            "instruction": self.instruction,
            "access_scope": self.access_scope,
            "read_only": self.read_only,
            "allowed_fields": list(self.allowed_fields),
        }

    @classmethod
    def from_obj(cls, raw: CollaborationRoleSpec | Mapping[str, Any]) -> CollaborationRoleSpec:
        if isinstance(raw, CollaborationRoleSpec):
            return raw
        if not isinstance(raw, Mapping):
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "协作角色配置必须为字典或角色规格对象")
        bot_id = sanitize_core_text(
            str(raw.get("bot_id", "")),
            max_chars=128,
            strip_whitespace=True,
        )
        role = sanitize_core_text(str(raw.get("role", "")), max_chars=64, strip_whitespace=True)
        instruction = sanitize_core_text(
            str(raw.get("instruction", "")),
            max_chars=400,
            strip_whitespace=True,
        )
        if not bot_id:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "协作角色缺少 bot_id")
        if not role:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, f"协作角色 {bot_id} 缺少 role 名称")
        if not instruction:
            instruction = f"请以「{role}」角色基于获准共享摘要完成分工任务。"
        access_scope = sanitize_core_text(
            str(raw.get("access_scope") or "read_only_summary"),
            max_chars=64,
            strip_whitespace=True,
        )
        read_only = bool(raw.get("read_only", True))
        raw_fields = raw.get("allowed_fields")
        if isinstance(raw_fields, Sequence) and not isinstance(raw_fields, (str, bytes)):
            fields = tuple(
                sanitize_core_text(str(f), max_chars=64, strip_whitespace=True)
                for f in raw_fields
                if str(f).strip()
            )
        else:
            fields = ("goal", "shared_summary")
        return cls(
            bot_id=bot_id,
            role=role,
            instruction=instruction,
            access_scope=access_scope,
            read_only=read_only,
            allowed_fields=fields or ("goal", "shared_summary"),
        )


@dataclass(frozen=True, slots=True)
class RoleExecutionResult:
    """单个参与方在本次协作中的返回内容与后续定向追问记录。"""

    bot_id: str
    role: str
    status: str  # ok / timeout / error
    output_text: str
    key_points: tuple[str, ...]
    missing_items: tuple[str, ...]
    error: str
    elapsed_ms: int
    followups: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "bot_id": self.bot_id,
            "role": self.role,
            "status": self.status,
            "output_text": self.output_text,
            "key_points": list(self.key_points),
            "missing_items": list(self.missing_items),
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
            "followups": [dict(item) for item in self.followups],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleExecutionResult:
        return cls(
            bot_id=str(data.get("bot_id", "")),
            role=str(data.get("role", "")),
            status=str(data.get("status", "error")),
            output_text=str(data.get("output_text", "")),
            key_points=tuple(str(x) for x in (data.get("key_points") or ())),
            missing_items=tuple(str(x) for x in (data.get("missing_items") or ())),
            error=str(data.get("error", "")),
            elapsed_ms=int(data.get("elapsed_ms", 0)),
            followups=tuple(
                dict(item) for item in (data.get("followups") or ()) if isinstance(item, Mapping)
            ),
        )


@dataclass(frozen=True, slots=True)
class CollaborationSynthesis:
    """结构化协作汇总：明确区分共识、分歧/遗漏与超时缺项。"""

    consensus: tuple[str, ...]
    divergences: tuple[dict[str, Any], ...]
    missing_roles: tuple[dict[str, Any], ...]
    summary_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "consensus": list(self.consensus),
            "divergences": [dict(d) for d in self.divergences],
            "missing_roles": [dict(m) for m in self.missing_roles],
            "summary_text": self.summary_text,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CollaborationSynthesis | None:
        if not data:
            return None
        return cls(
            consensus=tuple(str(x) for x in (data.get("consensus") or ())),
            divergences=tuple(
                dict(x) for x in (data.get("divergences") or ()) if isinstance(x, Mapping)
            ),
            missing_roles=tuple(
                dict(x) for x in (data.get("missing_roles") or ()) if isinstance(x, Mapping)
            ),
            summary_text=str(data.get("summary_text", "")),
        )


@dataclass(frozen=True, slots=True)
class CollaborationSession:
    """持久化协作会话实体，与 collaboration_sessions 表逐列对齐。"""

    collab_id: str
    owner_id: str
    node_id: str
    goal: str
    shared_summary: str
    roles: tuple[CollaborationRoleSpec, ...]
    status: str
    approval_id: str
    results: dict[str, RoleExecutionResult]
    synthesis: CollaborationSynthesis | None
    created_at_ms: int
    updated_at_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "collab_id": self.collab_id,
            "owner_id": self.owner_id,
            "node_id": self.node_id,
            "goal": self.goal,
            "shared_summary": self.shared_summary,
            "roles": [r.to_dict() for r in self.roles],
            "status": self.status,
            "approval_id": self.approval_id,
            "results": {k: v.to_dict() for k, v in self.results.items()},
            "synthesis": self.synthesis.to_dict() if self.synthesis is not None else None,
            "created_at_ms": self.created_at_ms,
            "updated_at_ms": self.updated_at_ms,
        }


_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*•·]|\d+[.、)）])\s*")
_OMISSION_PREFIX_RE = re.compile(
    r"^(?:遗漏|缺少|漏掉|未覆盖|未提及|缺失|补充|风险|missing|omit(?:ted)?|gap)\s*[:：]?\s*",
    re.IGNORECASE,
)
_CONFLICT_PREFIX_RE = re.compile(
    r"^(?:分歧|不同意|反对|异议|冲突|disagree|conflict)\s*[:：]?\s*",
    re.IGNORECASE,
)
_AGREE_PREFIX_RE = re.compile(
    r"^(?:认同|同意|共识|一致|确认|agree|confirm(?:ed)?)\s*[:：]?\s*",
    re.IGNORECASE,
)
_NEGATIVE_MARKERS: tuple[str, ...] = (
    "未",
    "没有",
    "不",
    "无",
    "缺少",
    "缺失",
    "失败",
    "反对",
    "异议",
    "忽略",
    "not ",
    "no ",
    "never ",
    "missing",
    "failed",
    "without",
)
_STRIP_POLARITY_RE = re.compile(
    r"(?:未曾|未能|尚未|并未|没有|不再|无需|不要|不能|不可|不会|未|不|无|缺少|缺失|全部|已经|必须|应当|"
    r"\b(?:not|no|never|without|missing|must|already|all)\b)",
    re.IGNORECASE,
)


def _split_clauses(text: str) -> list[str]:
    cleaned = sanitize_core_text(text, max_chars=2000, strip_whitespace=True)
    if not cleaned:
        return []
    parts = re.split(r"[\n\r；;]+", cleaned)
    items: list[str] = []
    for raw in parts:
        clause = _BULLET_PREFIX_RE.sub("", raw).strip(" 。.;；")
        if clause:
            items.append(clause)
    return items


def _has_negative_polarity(text: str) -> bool:
    lower = text.lower()
    return any(marker in lower for marker in _NEGATIVE_MARKERS)


def _semantic_tokens(text: str) -> set[str]:
    neutral = _STRIP_POLARITY_RE.sub(" ", text.lower())
    # 英文/数字词元
    tokens: set[str] = set(re.findall(r"[a-z0-9_]{2,}", neutral))
    # 中文连续字提取 2-gram
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", neutral):
        for idx in range(len(seg) - 1):
            tokens.add(seg[idx : idx + 2])
    return tokens


def _topic_similarity(a: str, b: str) -> float:
    ta = _semantic_tokens(a)
    tb = _semantic_tokens(b)
    if not ta or not tb:
        return 1.0 if a.strip().lower() == b.strip().lower() else 0.0
    inter = len(ta & tb)
    if inter == 0:
        return 0.0
    jaccard = inter / len(ta | tb)
    containment = inter / min(len(ta), len(tb))
    return max(jaccard, containment * 0.85)


def _parse_dispatch_output(
    raw_output: Any,
) -> tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """标准化解析智能体返回值，拆分为原文、核心要点、显式遗漏项与显式分歧项。"""
    key_points: list[str] = []
    omissions: list[str] = []
    conflicts: list[str] = []

    if isinstance(raw_output, Mapping):
        text = sanitize_core_text(
            str(
                raw_output.get("text")
                or raw_output.get("output")
                or raw_output.get("content")
                or ""
            ),
            max_chars=2000,
            strip_whitespace=True,
        )
        raw_points = raw_output.get("key_points") or raw_output.get("points") or ()
        if isinstance(raw_points, Sequence) and not isinstance(raw_points, (str, bytes)):
            for p in raw_points:
                s = sanitize_core_text(str(p), max_chars=240, strip_whitespace=True)
                if s:
                    key_points.append(s)

        raw_missing = (
            raw_output.get("missing_items")
            or raw_output.get("omissions")
            or raw_output.get("gaps")
            or ()
        )
        if isinstance(raw_missing, Sequence) and not isinstance(raw_missing, (str, bytes)):
            for m in raw_missing:
                s = sanitize_core_text(str(m), max_chars=240, strip_whitespace=True)
                if s:
                    omissions.append(s)

        raw_div = raw_output.get("divergences") or raw_output.get("conflicts") or ()
        if isinstance(raw_div, Sequence) and not isinstance(raw_div, (str, bytes)):
            for d in raw_div:
                s = sanitize_core_text(str(d), max_chars=240, strip_whitespace=True)
                if s:
                    conflicts.append(s)

        if not text:
            combined = [
                *key_points,
                *[f"遗漏：{x}" for x in omissions],
                *[f"分歧：{x}" for x in conflicts],
            ]
            text = "；".join(combined)
    else:
        text = sanitize_core_text(str(raw_output or ""), max_chars=2000, strip_whitespace=True)

    # 若未显式提供结构化要点，则从自然文本中确定性拆分
    if not key_points and not omissions and not conflicts and text:
        for clause in _split_clauses(text):
            if _OMISSION_PREFIX_RE.match(clause):
                body = _OMISSION_PREFIX_RE.sub("", clause).strip()
                if body:
                    omissions.append(body)
            elif _CONFLICT_PREFIX_RE.match(clause):
                body = _CONFLICT_PREFIX_RE.sub("", clause).strip()
                if body:
                    conflicts.append(body)
            elif _AGREE_PREFIX_RE.match(clause):
                body = _AGREE_PREFIX_RE.sub("", clause).strip()
                if body:
                    key_points.append(body)
            else:
                key_points.append(clause)
    else:
        # 对已传入的 key_points 也剥离显式前缀标签
        normalized_points: list[str] = []
        for pt in key_points:
            if _OMISSION_PREFIX_RE.match(pt):
                body = _OMISSION_PREFIX_RE.sub("", pt).strip()
                if body and body not in omissions:
                    omissions.append(body)
            elif _CONFLICT_PREFIX_RE.match(pt):
                body = _CONFLICT_PREFIX_RE.sub("", pt).strip()
                if body and body not in conflicts:
                    conflicts.append(body)
            else:
                body = _AGREE_PREFIX_RE.sub("", pt).strip()
                if body:
                    normalized_points.append(body)
        key_points = normalized_points

    return text, tuple(key_points), tuple(omissions), tuple(conflicts)


def _synthesize_results(
    roles: Sequence[CollaborationRoleSpec],
    results: Mapping[str, RoleExecutionResult],
    explicit_conflicts: Mapping[str, tuple[str, ...]],
) -> CollaborationSynthesis:
    """汇总多方输出为确定性的共识、分歧/遗漏与超时缺项清单。"""
    missing_roles: list[dict[str, Any]] = []
    ok_results: list[RoleExecutionResult] = []
    for spec in roles:
        res = results.get(spec.bot_id)
        if res is None:
            missing_roles.append(
                {
                    "bot_id": spec.bot_id,
                    "role": spec.role,
                    "status": "missing",
                    "reason": "未收到返回结果",
                }
            )
            continue
        if res.status != "ok":
            missing_roles.append(
                {
                    "bot_id": res.bot_id,
                    "role": res.role,
                    "status": res.status,
                    "reason": res.error or ("执行超时" if res.status == "timeout" else "调用失败"),
                }
            )
        else:
            ok_results.append(res)

    consensus: list[str] = []
    divergences: list[dict[str, Any]] = []
    seen_consensus: set[str] = set()
    matched_conflict_clauses: set[tuple[str, str]] = set()

    # 1. 跨角色要点比对：识别共识与对立分歧
    for i in range(len(ok_results)):
        for j in range(i + 1, len(ok_results)):
            left = ok_results[i]
            right = ok_results[j]
            for pt_l in left.key_points:
                for pt_r in right.key_points:
                    sim = _topic_similarity(pt_l, pt_r)
                    if sim < 0.42:
                        continue
                    if _has_negative_polarity(pt_l) != _has_negative_polarity(pt_r):
                        pair_key = (left.bot_id, pt_l)
                        if pair_key not in matched_conflict_clauses:
                            matched_conflict_clauses.add(pair_key)
                            divergences.append(
                                {
                                    "type": "conflict",
                                    "topic": pt_l,
                                    "positions": [
                                        {
                                            "bot_id": left.bot_id,
                                            "role": left.role,
                                            "statement": pt_l,
                                        },
                                        {
                                            "bot_id": right.bot_id,
                                            "role": right.role,
                                            "statement": pt_r,
                                        },
                                    ],
                                }
                            )
                    else:
                        canonical = pt_l if len(pt_l) <= len(pt_r) else pt_r
                        if canonical not in seen_consensus:
                            seen_consensus.add(canonical)
                            consensus.append(canonical)

    # 2. 收录显式分歧项（如“分歧：单元测试未覆盖弱网场景”）并与他方观点配对
    for res in ok_results:
        for conf in explicit_conflicts.get(res.bot_id, ()):
            positions: list[dict[str, Any]] = [
                {"bot_id": res.bot_id, "role": res.role, "statement": conf}
            ]
            for other in ok_results:
                if other.bot_id == res.bot_id:
                    continue
                for pt_other in other.key_points:
                    if _topic_similarity(conf, pt_other) >= 0.35:
                        positions.append(
                            {
                                "bot_id": other.bot_id,
                                "role": other.role,
                                "statement": pt_other,
                            }
                        )
                        break
            divergences.append(
                {
                    "type": "conflict",
                    "topic": conf,
                    "positions": positions,
                }
            )

    # 3. 收录各方找出的遗漏项（例如乙专门检查遗漏）
    for res in ok_results:
        for item in res.missing_items:
            divergences.append(
                {
                    "type": "omission_or_gap",
                    "reported_by": res.bot_id,
                    "role": res.role,
                    "statement": item,
                }
            )

    # 4. 拼装简洁清晰的中文摘要，供圆屏或控制台并列展示
    parts: list[str] = []
    if consensus:
        parts.append(f"共识({len(consensus)}项)：{'；'.join(consensus)}")
    if divergences:
        div_texts = [
            str(d.get("statement") or d.get("topic") or "")
            for d in divergences
        ]
        parts.append(f"分歧与遗漏({len(divergences)}项)：{'；'.join(div_texts)}")
    if missing_roles:
        miss_desc = "、".join(
            f"{m['role']}({m['bot_id']}:{m['reason']})" for m in missing_roles
        )
        parts.append(f"缺项({len(missing_roles)}方未完成)：{miss_desc}")
    if not parts:
        if ok_results:
            retained = "；".join(
                f"{r.role}({r.bot_id})：{r.output_text[:100]}" for r in ok_results
            )
            parts.append(f"已保留单方/独立输出：{retained}")
        else:
            parts.append("所有参与方均未成功返回有效内容。")

    return CollaborationSynthesis(
        consensus=tuple(consensus),
        divergences=tuple(divergences),
        missing_roles=tuple(missing_roles),
        summary_text=" | ".join(parts),
    )


async def _invoke_dispatch(
    dispatch_fn: DispatchFn,
    *,
    bot_id: str,
    role: str,
    prompt: str,
    timeout_s: float,
) -> Any:
    """统一支持异步协程与同步回调，并施加单方独立超时保护。"""
    if inspect.iscoroutinefunction(dispatch_fn):
        coro = dispatch_fn(bot_id, role, prompt)
        return await asyncio.wait_for(coro, timeout=timeout_s)

    def _call_sync() -> Any:
        return dispatch_fn(bot_id, role, prompt)

    result = await asyncio.wait_for(asyncio.to_thread(_call_sync), timeout=timeout_s)
    if inspect.isawaitable(result):
        return await asyncio.wait_for(result, timeout=timeout_s)
    return result


class ControlledCollaborationOrchestrator:
    """受控多智能体协作编排器（先授权、再并发分工、超时保留余项、支持定向追问）。"""

    def __init__(self, storage: UnifiedStorage) -> None:
        self._storage = storage

    @staticmethod
    def _row_to_session(row: Any) -> CollaborationSession:
        raw_roles = json.loads(str(row["roles_json"] or "[]"))
        roles = tuple(CollaborationRoleSpec.from_obj(item) for item in raw_roles)
        raw_results = json.loads(str(row["results_json"] or "{}"))
        results: dict[str, RoleExecutionResult] = {}
        if isinstance(raw_results, Mapping):
            for k, v in raw_results.items():
                if isinstance(v, Mapping):
                    results[str(k)] = RoleExecutionResult.from_dict(v)
        raw_syn = json.loads(str(row["synthesis_json"] or "{}"))
        synthesis = (
            CollaborationSynthesis.from_dict(raw_syn)
            if isinstance(raw_syn, Mapping) and raw_syn
            else None
        )
        return CollaborationSession(
            collab_id=str(row["collab_id"]),
            owner_id=str(row["owner_id"]),
            node_id=str(row["node_id"]),
            goal=str(row["goal"]),
            shared_summary=str(row["shared_summary"]),
            roles=roles,
            status=str(row["status"]),
            approval_id=str(row["approval_id"]),
            results=results,
            synthesis=synthesis,
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
        )

    def propose_collaboration(
        self,
        goal: str,
        shared_summary: str,
        roles: Sequence[CollaborationRoleSpec | Mapping[str, Any]],
        node_id: str = "",
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        collab_id: str | None = None,
        approval_id: str | None = None,
        now_ms: int | None = None,
    ) -> CollaborationSession:
        """生成待用户授权（pending_approval）的多智能体协作草案，绝不提前外发任何信息。"""
        clean_goal = sanitize_core_text(goal, max_chars=400, strip_whitespace=True)
        if not clean_goal:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "协作目标 goal 不能为空")
        clean_summary = sanitize_core_text(shared_summary, max_chars=2000, strip_whitespace=True)
        if not clean_summary:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "共享摘要 shared_summary 不能为空")
        if not roles:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "至少需要指定一个协作参与角色")

        parsed_roles: list[CollaborationRoleSpec] = []
        seen_bots: set[str] = set()
        for item in roles:
            spec = CollaborationRoleSpec.from_obj(item)
            if spec.bot_id in seen_bots:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"同一协作会话中禁止重复指定智能体: {spec.bot_id}",
                )
            seen_bots.add(spec.bot_id)
            parsed_roles.append(spec)

        ts = _now_ms() if now_ms is None else int(now_ms)
        cid = sanitize_core_text(
            collab_id or f"collab_{uuid.uuid4().hex[:12]}",
            max_chars=64,
            strip_whitespace=True,
        )
        aid = sanitize_core_text(
            approval_id or f"appr_{uuid.uuid4().hex[:12]}",
            max_chars=64,
            strip_whitespace=True,
        )
        oid = sanitize_core_text(owner_id or DEFAULT_OWNER_ID, max_chars=64, strip_whitespace=True)
        nid = sanitize_core_text(node_id, max_chars=128, strip_whitespace=True)

        with self._storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO collaboration_sessions (
                    collab_id, owner_id, node_id, goal, shared_summary,
                    roles_json, status, approval_id, results_json, synthesis_json,
                    created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    oid,
                    nid,
                    clean_goal,
                    clean_summary,
                    json.dumps([r.to_dict() for r in parsed_roles], ensure_ascii=False),
                    CollaborationStatus.PENDING_APPROVAL.value,
                    aid,
                    "{}",
                    "{}",
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM collaboration_sessions WHERE collab_id = ?",
                (cid,),
            ).fetchone()
            assert row is not None
            return self._row_to_session(row)

    def get_session(self, collab_id: str) -> CollaborationSession | None:
        with self._storage.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM collaboration_sessions WHERE collab_id = ?",
                (collab_id,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_session(row)

    def list_sessions(
        self,
        *,
        owner_id: str = DEFAULT_OWNER_ID,
        status: str | None = None,
    ) -> list[CollaborationSession]:
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where_sql = " AND ".join(clauses)
        with self._storage.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM collaboration_sessions
                WHERE {where_sql}
                ORDER BY created_at_ms DESC, collab_id ASC
                """,
                tuple(params),
            ).fetchall()
        return [self._row_to_session(r) for r in rows]

    def reject_collaboration(
        self,
        collab_id: str,
        *,
        now_ms: int | None = None,
    ) -> CollaborationSession:
        """用户拒绝协作草案授权，标记为 rejected 后永不可执行。"""
        ts = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM collaboration_sessions WHERE collab_id = ?",
                (collab_id,),
            ).fetchone()
            if row is None:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"协作会话不存在: {collab_id}",
                    http_status=404,
                )
            cur = self._row_to_session(row)
            if cur.status != CollaborationStatus.PENDING_APPROVAL.value:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"协作会话 {collab_id} 当前状态为 {cur.status}，无法执行拒绝授权",
                )
            conn.execute(
                """
                UPDATE collaboration_sessions
                SET status = ?, updated_at_ms = ?
                WHERE collab_id = ?
                """,
                (CollaborationStatus.REJECTED.value, ts, collab_id),
            )
            updated = conn.execute(
                "SELECT * FROM collaboration_sessions WHERE collab_id = ?",
                (collab_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_session(updated)

    @staticmethod
    def _build_role_prompt(
        session: CollaborationSession,
        spec: CollaborationRoleSpec,
    ) -> str:
        scope_note = (
            "只读受限范围，禁止执行外部写操作或越权读取历史对话"
            if spec.read_only
            else spec.access_scope
        )
        return (
            f"【协作目标】{session.goal}\n"
            f"【你的角色】{spec.role}\n"
            f"【职责要求】{spec.instruction}\n"
            f"【权限边界】{scope_note}（允许字段：{', '.join(spec.allowed_fields)}）\n"
            f"【获准共享摘要】\n{session.shared_summary}"
        )

    async def approve_and_run(
        self,
        collab_id: str,
        dispatch_fn: DispatchFn,
        *,
        approval_id: str | None = None,
        approved: bool = True,
        timeout_s: float = 10.0,
        now_ms: int | None = None,
    ) -> CollaborationSession:
        """校验用户显式批准后按角色并发派发，独立超时保护并汇总共识、分歧与缺项。"""
        if not approved:
            raise CoreError(
                CoreErrorCode.APPROVAL_FAILED,
                "协作尚未获得用户显式批准，已阻止向智能体共享摘要",
            )
        if timeout_s <= 0:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "timeout_s 必须大于 0")

        start_ts = _now_ms() if now_ms is None else int(now_ms)
        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM collaboration_sessions WHERE collab_id = ?",
                (collab_id,),
            ).fetchone()
            if row is None:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"协作会话不存在: {collab_id}",
                    http_status=404,
                )
            session = self._row_to_session(row)
            if session.status != CollaborationStatus.PENDING_APPROVAL.value:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"协作会话 {collab_id} 当前状态为 {session.status}，不允许重复审批执行",
                )
            if not approval_id or approval_id.strip() != session.approval_id:
                raise CoreError(
                    CoreErrorCode.APPROVAL_FAILED,
                    "缺少有效审批编号或审批编号与当前协作草案不匹配，已拦截越权审批",
                )

            cur = conn.execute(
                """
                UPDATE collaboration_sessions
                SET status = ?, updated_at_ms = ?
                WHERE collab_id = ? AND status = ?
                """,
                (
                    CollaborationStatus.RUNNING.value,
                    start_ts,
                    collab_id,
                    CollaborationStatus.PENDING_APPROVAL.value,
                ),
            )
            if int(cur.rowcount or 0) != 1:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"协作会话 {collab_id} 状态竞争冲突，已取消重复执行",
                )

        # 按角色并发调用，每方独立超时保护，互不拖垮
        async def _run_one(
            spec: CollaborationRoleSpec,
        ) -> tuple[RoleExecutionResult, tuple[str, ...]]:
            prompt = self._build_role_prompt(session, spec)
            t0 = time.monotonic()
            try:
                raw_resp = await _invoke_dispatch(
                    dispatch_fn,
                    bot_id=spec.bot_id,
                    role=spec.role,
                    prompt=prompt,
                    timeout_s=timeout_s,
                )
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                if isinstance(raw_resp, Mapping) and (
                    raw_resp.get("missing") is True
                    or raw_resp.get("ok") is False
                    or str(raw_resp.get("status") or "").strip().lower()
                    in {"missing", "error", "timeout"}
                ):
                    raw_st = str(raw_resp.get("status") or "").strip().lower()
                    fail_status = (
                        "missing"
                        if raw_resp.get("missing") is True or raw_st == "missing"
                        else ("timeout" if raw_st == "timeout" else "error")
                    )
                    err_detail = sanitize_core_text(
                        str(
                            raw_resp.get("error")
                            or raw_resp.get("detail")
                            or raw_resp.get("summary")
                            or f"智能体 {spec.bot_id} 不可用"
                        ),
                        max_chars=240,
                        fallback="智能体不可用",
                    )
                    return (
                        RoleExecutionResult(
                            bot_id=spec.bot_id,
                            role=spec.role,
                            status=fail_status,
                            output_text="",
                            key_points=(),
                            missing_items=(),
                            error=err_detail,
                            elapsed_ms=elapsed_ms,
                        ),
                        (),
                    )
                text, key_points, omissions, conflicts = _parse_dispatch_output(raw_resp)
                if not text and not key_points and not omissions and not conflicts:
                    return (
                        RoleExecutionResult(
                            bot_id=spec.bot_id,
                            role=spec.role,
                            status="error",
                            output_text="",
                            key_points=(),
                            missing_items=(),
                            error="智能体返回空内容",
                            elapsed_ms=elapsed_ms,
                        ),
                        (),
                    )
                return (
                    RoleExecutionResult(
                        bot_id=spec.bot_id,
                        role=spec.role,
                        status="ok",
                        output_text=text,
                        key_points=key_points,
                        missing_items=omissions,
                        error="",
                        elapsed_ms=elapsed_ms,
                    ),
                    conflicts,
                )
            except TimeoutError:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                return (
                    RoleExecutionResult(
                        bot_id=spec.bot_id,
                        role=spec.role,
                        status="timeout",
                        output_text="",
                        key_points=(),
                        missing_items=(),
                        error=f"响应超时（>{timeout_s:.2f}s）",
                        elapsed_ms=elapsed_ms,
                    ),
                    (),
                )
            except Exception as exc:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                return (
                    RoleExecutionResult(
                        bot_id=spec.bot_id,
                        role=spec.role,
                        status="error",
                        output_text="",
                        key_points=(),
                        missing_items=(),
                        error=sanitize_core_text(str(exc), max_chars=200, fallback="执行异常"),
                        elapsed_ms=elapsed_ms,
                    ),
                    (),
                )

        outcomes = await asyncio.gather(*(_run_one(spec) for spec in session.roles))
        results_map: dict[str, RoleExecutionResult] = {}
        conflicts_map: dict[str, tuple[str, ...]] = {}
        for role_res, role_conflicts in outcomes:
            results_map[role_res.bot_id] = role_res
            if role_conflicts:
                conflicts_map[role_res.bot_id] = role_conflicts

        synthesis = _synthesize_results(session.roles, results_map, conflicts_map)
        ok_count = sum(1 for r in results_map.values() if r.status == "ok")
        if ok_count == len(session.roles):
            final_status = CollaborationStatus.COMPLETED.value
        elif ok_count > 0:
            final_status = CollaborationStatus.PARTIAL.value
        else:
            final_status = CollaborationStatus.FAILED.value

        end_ts = _now_ms() if now_ms is None else max(int(now_ms), start_ts)
        with self._storage.transaction() as conn:
            conn.execute(
                """
                UPDATE collaboration_sessions
                SET status = ?, results_json = ?, synthesis_json = ?, updated_at_ms = ?
                WHERE collab_id = ?
                """,
                (
                    final_status,
                    json.dumps(
                        {k: v.to_dict() for k, v in results_map.items()},
                        ensure_ascii=False,
                    ),
                    json.dumps(synthesis.to_dict(), ensure_ascii=False),
                    end_ts,
                    collab_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM collaboration_sessions WHERE collab_id = ?",
                (collab_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_session(updated)

    async def followup_role(
        self,
        collab_id: str,
        target_bot_id: str,
        question: str,
        dispatch_fn: DispatchFn,
        *,
        timeout_s: float = 10.0,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """仅向本次协作中的指定一方发起定向追问并落盘，绝不打扰其他智能体。"""
        clean_bot = sanitize_core_text(target_bot_id, max_chars=128, strip_whitespace=True)
        clean_q = sanitize_core_text(question, max_chars=500, strip_whitespace=True)
        if not clean_bot:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "target_bot_id 不能为空")
        if not clean_q:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "追问内容 question 不能为空")
        if timeout_s <= 0:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "timeout_s 必须大于 0")

        session = self.get_session(collab_id)
        if session is None:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                f"协作会话不存在: {collab_id}",
                http_status=404,
            )
        if session.status not in (
            CollaborationStatus.COMPLETED.value,
            CollaborationStatus.PARTIAL.value,
        ):
            raise CoreError(
                CoreErrorCode.INVALID_STATE_TRANSITION,
                f"协作会话 {collab_id} 当前状态为 {session.status}，"
                "仅已批准执行完成的会话允许定向追问",
            )

        target_spec = next((r for r in session.roles if r.bot_id == clean_bot), None)
        if target_spec is None:
            raise CoreError(
                CoreErrorCode.BOT_NOT_FOUND,
                f"智能体 {clean_bot} 未参与协作会话 {collab_id}",
                bot_id=clean_bot,
            )

        prev_result = session.results.get(clean_bot)
        prev_text = prev_result.output_text if prev_result is not None else ""
        followup_prompt = (
            f"【定向追问】仅针对你在协作中的角色「{target_spec.role}」补充回答，无需联系其他智能体。\n"
            f"【协作目标】{session.goal}\n"
            f"【获准共享摘要】{session.shared_summary}\n"
            f"【你此前的回答】{prev_text or '（此前未返回完整内容）'}\n"
            f"【用户追问】{clean_q}"
        )

        t0 = time.monotonic()
        asked_at_ms = _now_ms() if now_ms is None else int(now_ms)
        try:
            raw_resp = await _invoke_dispatch(
                dispatch_fn,
                bot_id=target_spec.bot_id,
                role=target_spec.role,
                prompt=followup_prompt,
                timeout_s=timeout_s,
            )
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            if isinstance(raw_resp, Mapping) and (
                raw_resp.get("missing") is True
                or raw_resp.get("ok") is False
                or str(raw_resp.get("status") or "").strip().lower()
                in {"missing", "error", "timeout"}
            ):
                raw_st = str(raw_resp.get("status") or "").strip().lower()
                fail_status = (
                    "missing"
                    if raw_resp.get("missing") is True or raw_st == "missing"
                    else ("timeout" if raw_st == "timeout" else "error")
                )
                err_detail = sanitize_core_text(
                    str(
                        raw_resp.get("error")
                        or raw_resp.get("detail")
                        or raw_resp.get("summary")
                        or f"智能体 {target_spec.bot_id} 不可用"
                    ),
                    max_chars=240,
                    fallback="智能体不可用",
                )
                entry = {
                    "followup_id": f"fup_{uuid.uuid4().hex[:10]}",
                    "bot_id": target_spec.bot_id,
                    "role": target_spec.role,
                    "question": clean_q,
                    "answer": "",
                    "status": fail_status,
                    "error": err_detail,
                    "elapsed_ms": elapsed_ms,
                    "asked_at_ms": asked_at_ms,
                }
            else:
                answer_text, _, _, _ = _parse_dispatch_output(raw_resp)
                if not answer_text.strip():
                    entry = {
                        "followup_id": f"fup_{uuid.uuid4().hex[:10]}",
                        "bot_id": target_spec.bot_id,
                        "role": target_spec.role,
                        "question": clean_q,
                        "answer": "",
                        "status": "error",
                        "error": f"智能体 {target_spec.bot_id} 未返回有效答复内容",
                        "elapsed_ms": elapsed_ms,
                        "asked_at_ms": asked_at_ms,
                    }
                else:
                    entry = {
                        "followup_id": f"fup_{uuid.uuid4().hex[:10]}",
                        "bot_id": target_spec.bot_id,
                        "role": target_spec.role,
                        "question": clean_q,
                        "answer": answer_text,
                        "status": "ok",
                        "error": "",
                        "elapsed_ms": elapsed_ms,
                        "asked_at_ms": asked_at_ms,
                    }
        except TimeoutError:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            entry = {
                "followup_id": f"fup_{uuid.uuid4().hex[:10]}",
                "bot_id": target_spec.bot_id,
                "role": target_spec.role,
                "question": clean_q,
                "answer": "",
                "status": "timeout",
                "error": f"追问超时（>{timeout_s:.2f}s）",
                "elapsed_ms": elapsed_ms,
                "asked_at_ms": asked_at_ms,
            }
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            entry = {
                "followup_id": f"fup_{uuid.uuid4().hex[:10]}",
                "bot_id": target_spec.bot_id,
                "role": target_spec.role,
                "question": clean_q,
                "answer": "",
                "status": "error",
                "error": sanitize_core_text(str(exc), max_chars=200, fallback="追问异常"),
                "elapsed_ms": elapsed_ms,
                "asked_at_ms": asked_at_ms,
            }

        with self._storage.transaction() as conn:
            row = conn.execute(
                "SELECT results_json FROM collaboration_sessions WHERE collab_id = ?",
                (collab_id,),
            ).fetchone()
            assert row is not None
            raw_results = json.loads(str(row["results_json"] or "{}"))
            if clean_bot not in raw_results or not isinstance(raw_results[clean_bot], dict):
                raw_results[clean_bot] = RoleExecutionResult(
                    bot_id=target_spec.bot_id,
                    role=target_spec.role,
                    status="ok",
                    output_text="",
                    key_points=(),
                    missing_items=(),
                    error="",
                    elapsed_ms=0,
                ).to_dict()
            existing_followups = list(raw_results[clean_bot].get("followups") or [])
            existing_followups.append(entry)
            raw_results[clean_bot]["followups"] = existing_followups

            conn.execute(
                """
                UPDATE collaboration_sessions
                SET results_json = ?, updated_at_ms = ?
                WHERE collab_id = ?
                """,
                (json.dumps(raw_results, ensure_ascii=False), asked_at_ms, collab_id),
            )

        return entry


__all__ = [
    "CollaborationRoleSpec",
    "CollaborationSession",
    "CollaborationStatus",
    "CollaborationSynthesis",
    "ControlledCollaborationOrchestrator",
    "DispatchFn",
    "RoleExecutionResult",
]
