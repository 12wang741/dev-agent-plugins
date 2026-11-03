"""密钥 / 凭据模式。PR 审查、项目记忆写入、检查点提交共用，命中的内容只以打码形式出现在结果里。"""

from __future__ import annotations

import re
from dataclasses import dataclass

RULES: list[tuple[str, re.Pattern[str]]] = [
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("slack-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b")),
    ("openai-style-key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("stripe-key", re.compile(r"\b[rs]k_live_[0-9A-Za-z]{20,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("url-credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s:/@]{6,}@[^\s/]+")),
    ("assigned-secret", re.compile(
        r"(?i)\b[\w.-]*(?:api[_-]?key|secret|token|passwd|password|private[_-]?key|access[_-]?key)[\w.-]*\s*[:=]\s*"
        r"['\"]([^'\"\s]{12,})['\"]")),
]

# 明显是占位符的值不算（示例配置、文档）。
_PLACEHOLDER = re.compile(r"(?i)(x{4,}|\*{3,}|<[^>]+>|\$\{?[A-Z_]+\}?|example|changeme|dummy|placeholder|your[_-]|redacted|fake|test[_-]?(key|token|secret))")


@dataclass(frozen=True)
class SecretHit:
    rule: str
    line: int
    redacted: str


def redact(value: str) -> str:
    value = value.strip()
    return value[:4] + "…" + f"（{len(value)} 字符，已打码）"


def scan(text: str) -> list[SecretHit]:
    hits = []
    for number, line in enumerate(text.splitlines(), 1):
        for rule, pattern in RULES:
            for match in pattern.finditer(line):
                value = match.group(match.lastindex or 0)
                if _PLACEHOLDER.search(value):
                    continue
                hits.append(SecretHit(rule, number, redact(value)))
    return hits
