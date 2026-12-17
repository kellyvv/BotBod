"""桌面派单安全策略：敏感信息拦截、风险分级、只读护栏与长度守卫。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ._sdk_compat import AdapterErrorCode, RiskLevel
from .config import redact_skydive_text

READ_ONLY_GUARDRAIL = "仅观察并回答，不要点击、输入、修改或提交任何内容。"
MAX_PROMPT_UTF8_BYTES = 7000

_SENSITIVE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "密码或口令",
        re.compile(
            r"(?i)(?:登录密码|支付密码|开机密码|密码|口令|\b(?:password|passwd|passphrase)\b)"
        ),
    ),
    (
        "验证码或动态码",
        re.compile(
            r"(?i)(?:验证码|短信码|校验码|动态口令|动态码"
            r"|\b(?:otp|totp|mfa[\s_-]?code|2fa[\s_-]?code|verification[\s_-]?code)\b)"
        ),
    ),
    (
        "银行卡信息",
        re.compile(
            r"(?i)(?:银行卡|信用卡|储蓄卡|卡号"
            r"|\b(?:credit[\s_-]?card|debit[\s_-]?card|cvv|cvc)\b"
            r"|(?<!\d)(?:\d{4}[\s-]?){3}\d{4,7}(?!\d))"
        ),
    ),
    (
        "私钥或助记词",
        re.compile(
            r"(?i)(?:私钥|助记词|恢复短语"
            r"|-----BEGIN\s+[A-Z ]*PRIVATE\s+KEY-----"
            r"|\b(?:private[\s_-]?key|seed[\s_-]?phrase|mnemonic)\b)"
        ),
    ),
    (
        "接口密钥或令牌",
        re.compile(
            r"(?i)(?:\bapi[\s_-]?key\b|\bapikey\b"
            r"|\baccess[\s_-]?token\b|\brefresh[\s_-]?token\b"
            r"|\bsecret[\s_-]?key\b|\bclient[\s_-]?secret\b"
            r"|(?<![A-Za-z0-9_])sk[-_][A-Za-z0-9_-]{12,}"
            r"|(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{30,}"
            r"|(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})"
            r"|(?<![A-Za-z0-9_])(?:AKIA|ASIA)[0-9A-Z]{16}"
            r"|(?<![A-Za-z0-9_])(?:bbdt|bbrt|bbsdk|bboc|bb_ocs)_[A-Za-z0-9_-]{12,}"
            r"|(?<![A-Za-z0-9_])whsec_[A-Za-z0-9+/=_-]{10,}"
            r"|(?<![A-Za-z0-9_])(?:xox[bpar]|xapp)-[A-Za-z0-9-]{10,}"
            r"|(?<![A-Za-z0-9_])bearer\s+\S+)"
        ),
    ),
)

_ZH_WRITE_KEYWORDS: tuple[str, ...] = (
    "写入",
    "修改",
    "编辑",
    "保存",
    "创建",
    "新建",
    "覆盖",
    "替换",
    "执行",
    "运行",
    "回复",
    "转发",
    "发送",
    "群发",
    "删除",
    "移除",
    "清空",
    "付款",
    "支付",
    "转账",
    "下单",
    "购买",
    "提交",
    "发布",
    "登录",
    "授权",
    "重启",
    "关机",
    "安装",
    "卸载",
    "修改密码",
    "退出登录",
    "上传",
    "重命名",
    "移动",
    "撤回",
    "注销",
    "解绑",
    "格式化",
    "点击",
)

# 覆盖英文核心写动词及其常见词形变化（复数、进行时、过去式、过去分词）
_EN_WRITE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("write", re.compile(r"(?i)\b(?:writes?|writing|wrote|written)\b")),
    ("send", re.compile(r"(?i)\b(?:sends?|sending|sent)\b")),
    ("delete", re.compile(r"(?i)\b(?:deletes?|deleted|deleting)\b")),
    ("remove", re.compile(r"(?i)\b(?:removes?|removed|removing)\b")),
    ("pay", re.compile(r"(?i)\b(?:pays?|paying|paid|payments?)\b")),
    ("transfer", re.compile(r"(?i)\b(?:transfers?|transferred|transferring)\b")),
    ("purchase", re.compile(r"(?i)\b(?:purchases?|purchased|purchasing)\b")),
    ("buy", re.compile(r"(?i)\b(?:buys?|buying|bought)\b")),
    ("submit", re.compile(r"(?i)\b(?:submits?|submitted|submitting)\b")),
    ("publish", re.compile(r"(?i)\b(?:publish(?:es|ed|ing)?)\b")),
    (
        "login",
        re.compile(
            r"(?i)\b(?:login|logout|log(?:s|ged|ging)?\s*(?:in|out)|sign(?:s|ed|ing)?\s*(?:in|out))\b"
        ),
    ),
    ("shutdown", re.compile(r"(?i)\b(?:shutdown|shut(?:s|ting)?\s+down)\b")),
    (
        "restart",
        re.compile(r"(?i)\b(?:restarts?|restarted|restarting|reboots?|rebooted|rebooting)\b"),
    ),
    (
        "install",
        re.compile(
            r"(?i)\b(?:installs?|installed|installing|uninstalls?|uninstalled|uninstalling)\b"
        ),
    ),
    ("edit", re.compile(r"(?i)\b(?:edits?|edited|editing)\b")),
    ("modify", re.compile(r"(?i)\b(?:modif(?:y|ies|ied|ying))\b")),
    ("update", re.compile(r"(?i)\b(?:updates?|updated|updating)\b")),
    ("save", re.compile(r"(?i)\b(?:saves?|saved|saving)\b")),
    ("create", re.compile(r"(?i)\b(?:creates?|created|creating)\b")),
    ("overwrite", re.compile(r"(?i)\b(?:overwrites?|overwriting|overwrote|overwritten)\b")),
    ("replace", re.compile(r"(?i)\b(?:replaces?|replaced|replacing)\b")),
    ("execute", re.compile(r"(?i)\b(?:executes?|executed|executing)\b")),
    ("run", re.compile(r"(?i)\b(?:runs?|running|ran)\b")),
    ("reply", re.compile(r"(?i)\b(?:repl(?:y|ies|ied|ying))\b")),
    ("forward", re.compile(r"(?i)\b(?:forwards?|forwarded|forwarding)\b")),
    ("post", re.compile(r"(?i)\b(?:posts?|posted|posting)\b")),
    ("upload", re.compile(r"(?i)\b(?:uploads?|uploaded|uploading)\b")),
    ("click", re.compile(r"(?i)\b(?:clicks?|clicked|clicking)\b")),
    ("rename", re.compile(r"(?i)\b(?:renames?|renamed|renaming)\b")),
    ("move", re.compile(r"(?i)\b(?:moves?|moved|moving)\b")),
    (
        "clear",
        re.compile(r"(?i)\b(?:clears?|cleared|clearing|wipes?|wiped|wiping|resets?|resetting)\b"),
    ),
    (
        "commit",
        re.compile(
            r"(?i)\b(?:commits?|committed|committing|push(?:es|ed|ing)?|merges?|merged|merging|deploys?|deployed|deploying)\b"
        ),
    ),
    (
        "terminate",
        re.compile(r"(?i)\b(?:kills?|killed|killing|terminates?|terminated|terminating)\b"),
    ),
)


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """单次桌面任务的安全策略评估结果。"""

    allowed: bool
    risk_level: RiskLevel
    requires_approval: bool
    effective_prompt: str
    error_code: AdapterErrorCode = AdapterErrorCode.PERMISSION_DENIED
    blocked_reason: str | None = None
    matched_write_terms: tuple[str, ...] = ()
    matched_sensitive_categories: tuple[str, ...] = ()
    is_read_only: bool = False


def evaluate_prompt(raw_prompt: str) -> PolicyDecision:
    """评估待发往 Skydive 的用户指令并决定是否拦截、要求审批或附加只读护栏。"""
    prompt = raw_prompt.strip()
    if not prompt:
        return PolicyDecision(
            allowed=False,
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            effective_prompt="",
            error_code=AdapterErrorCode.INVALID_TURN_CONTEXT,
            blocked_reason="任务指令不能为空。",
        )

    matched_categories: list[str] = []
    for category, pattern in _SENSITIVE_RULES:
        if pattern.search(prompt) and category not in matched_categories:
            matched_categories.append(category)

    if matched_categories:
        labels = "、".join(matched_categories)
        return PolicyDecision(
            allowed=False,
            risk_level=RiskLevel.CRITICAL,
            requires_approval=False,
            effective_prompt="",
            error_code=AdapterErrorCode.PERMISSION_DENIED,
            blocked_reason=(
                f"检测到指令可能包含敏感信息（{labels}），出于安全策略已拦截，"
                "未向 Skydive 发送任何内容。"
            ),
            matched_sensitive_categories=tuple(matched_categories),
        )

    matched_writes: list[str] = []
    for kw in _ZH_WRITE_KEYWORDS:
        if kw in prompt and kw not in matched_writes:
            matched_writes.append(kw)
    for word, pattern in _EN_WRITE_PATTERNS:
        if pattern.search(prompt) and word not in matched_writes:
            matched_writes.append(word)

    if matched_writes:
        effective = prompt
        risk_level = RiskLevel.HIGH
        requires_approval = True
        is_read_only = False
    else:
        effective = prompt if READ_ONLY_GUARDRAIL in prompt else f"{prompt}\n{READ_ONLY_GUARDRAIL}"
        risk_level = RiskLevel.LOW
        requires_approval = False
        is_read_only = True

    if (
        len(prompt.encode("utf-8")) > MAX_PROMPT_UTF8_BYTES
        or len(effective.encode("utf-8")) > MAX_PROMPT_UTF8_BYTES
    ):
        return PolicyDecision(
            allowed=False,
            risk_level=risk_level,
            requires_approval=False,
            effective_prompt="",
            error_code=AdapterErrorCode.INVALID_TURN_CONTEXT,
            blocked_reason=(
                f"任务指令超出最大长度限制（UTF-8 上限 {MAX_PROMPT_UTF8_BYTES} 字节），"
                "请精简后重试。"
            ),
            matched_write_terms=tuple(matched_writes),
            is_read_only=is_read_only,
        )

    return PolicyDecision(
        allowed=True,
        risk_level=risk_level,
        requires_approval=requires_approval,
        effective_prompt=effective,
        matched_write_terms=tuple(matched_writes),
        is_read_only=is_read_only,
    )


def summarize_for_approval(raw_prompt: str, *, max_chars: int = 360) -> str:
    """生成用于终端审批弹窗展示的脱敏摘要。"""
    collapsed = re.sub(r"\s+", " ", raw_prompt).strip()
    redacted = redact_skydive_text(collapsed)
    if not redacted:
        return "执行一项可能修改桌面或外部状态的操作。"
    if len(redacted) <= max_chars:
        return redacted
    return f"{redacted[: max_chars - 3]}..."
