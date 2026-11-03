"""中英文混合文本的分词与相似度（项目记忆去重和检索用）。不依赖外部模型：英文按词，中文按相邻两字。"""

from __future__ import annotations

import math
import re
from collections import Counter

_WORD = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_STOP = {"the", "a", "an", "of", "to", "in", "and", "or", "is", "are", "be", "for", "on", "with", "we", "it", "this", "that"}


def tokens(text: str) -> list[str]:
    out: list[str] = []
    for chunk in _WORD.findall(text):
        if chunk[0] >= "\u4e00":
            out.extend(chunk[i:i + 2] for i in range(max(1, len(chunk) - 1)))
        else:
            # snake_case / camelCase 拆开，同时保留整体
            parts = [p.lower() for p in re.split(r"_|(?<=[a-z])(?=[A-Z0-9])", chunk) if p]
            out.extend(p for p in sorted({chunk.lower(), *parts}) if len(p) > 1 and p not in _STOP)
    return out


def jaccard(left: str, right: str) -> float:
    a, b = set(tokens(left)), set(tokens(right))
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def rank(query: str, docs: list[str]) -> list[float]:
    """简化 BM25：查询词在文档里的出现，按逆文档频率加权，按文档长度归一。"""
    query_tokens = set(tokens(query))
    bags = [Counter(tokens(doc)) for doc in docs]
    if not query_tokens or not bags:
        return [0.0] * len(docs)
    avg = sum(sum(bag.values()) for bag in bags) / len(bags) or 1.0
    scores = []
    for bag in bags:
        length = sum(bag.values()) or 1
        score = 0.0
        for tok in query_tokens:
            tf = bag.get(tok, 0)
            if not tf:
                continue
            df = sum(1 for other in bags if tok in other)
            idf = math.log(1 + (len(bags) - df + 0.5) / (df + 0.5))
            score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / avg))
        scores.append(round(score, 4))
    return scores
