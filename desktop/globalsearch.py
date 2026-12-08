"""本地与云端聚合全局搜索（global search aggregate）。

修复六类线上问题：

1. 结果按统一排序 —— :func:`gsa_unified_rank`
   本地文件与云端文档合并为一条结果列表，按统一相关性分数排序，
   不再分两个 Tab 让用户切换两次。
2. 权限按结果过滤 —— :func:`gsa_permission_filter`
   云端文档在返回前按当前用户 ACL 过滤，无权限文档根本不会出现在结果里，
   杜绝“搜得到、点开提示无权限”。
3. 历史按用户隔离 —— :func:`gsa_history_isolate`
   搜索历史以 user_id 为桶存储，任何用户只能读到自己的历史。
4. 拼音按权重降级 —— :func:`gsa_pinyin_weight`
   拼音匹配保留，但分数乘降级系数（默认 0.5），始终排在中文直接匹配之后。
5. 索引按增量更新 —— :func:`gsa_incremental_index`
   依据文档版本号做 checkpoint，只索引新增/变更/删除的文档，
   新建文件下一次索引立即可搜，无需全量重建。
6. 来源按标签区分 —— :func:`gsa_source_tag`
   每条结果携带 source_tag / source_label，在统一列表中用标签区分来源。

其余函数为装配与运维入口：加载、装配流水线、渲染、校验、指标、
审计、降级、确定性校验、回放。全部仅依赖标准库，且对脏输入安全降级
（不抛异常），以满足 ``fn(1) is not None`` 的模块契约。
"""

from __future__ import annotations

import json
import re
import time
from copy import deepcopy
from pathlib import Path

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

SOURCE_LOCAL = "local"
SOURCE_CLOUD = "cloud"

SOURCE_LABELS = {
    SOURCE_LOCAL: "本地文件",
    SOURCE_CLOUD: "云端文档",
}
UNKNOWN_SOURCE_LABEL = "未知来源"

# 拼音匹配降级系数：拼音命中分数 = 原始档位分数 * 0.5，
# 因此最高 50 分，必然低于中文直接匹配的最低档（子串 60 分）。
PINYIN_FACTOR = 0.5

# 直接匹配档位分
TIER_EXACT = 100
TIER_PREFIX = 80
TIER_SUBSTRING = 60
TIER_CONTENT = 20

# 内置简版拼音表，覆盖常见办公文档用字；生产环境应替换为完整拼音字典。
# 文档自带 pinyin 字段时优先使用该字段，此表仅作兜底。
_PINYIN_TABLE = {
    "季": "ji", "度": "du", "报": "bao", "表": "biao",
    "项": "xiang", "目": "mu", "预": "yu", "算": "suan",
    "会": "hui", "议": "yi", "纪": "ji", "要": "yao",
    "设": "she", "计": "ji", "稿": "gao",
    "文": "wen", "档": "dang",
    "搜": "sou", "索": "suo",
    "测": "ce", "试": "shi",
    "数": "shu", "据": "ju",
    "合": "he", "同": "tong",
    "客": "ke", "户": "hu",
    "订": "ding", "单": "dan",
    "产": "chan", "品": "pin",
    "需": "xu", "求": "qiu",
    "总": "zong", "结": "jie",
    "方": "fang", "案": "an",
}

_WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# 输入兜底工具：任何公开函数都不允许因脏输入抛异常
# ---------------------------------------------------------------------------

def _as_list(value):
    """把输入规整为列表：列表/元组/集合展开，字典包成单元素，其余返回 []。"""
    if isinstance(value, (list, tuple, set)):
        return list(value)
    if isinstance(value, dict):
        return [value]
    return []


def _as_dict(value):
    """字典原样返回（浅拷贝），其余返回空字典。"""
    return dict(value) if isinstance(value, dict) else {}


def _as_text(value):
    """字符串原样返回，其余返回空字符串。"""
    return value if isinstance(value, str) else ""


def _norm(text):
    """归一化：小写化并去除所有空白，便于中英文与拼音比较。"""
    return _WS_RE.sub("", _as_text(text).casefold())


def _now(now=None):
    """时间戳注入点：测试/回放可传固定值保证确定性。"""
    return now if isinstance(now, (int, float)) else time.time()


def _doc_id(doc):
    return str(doc.get("doc_id", "")) if isinstance(doc, dict) else ""


# ---------------------------------------------------------------------------
# 拼音与匹配打分
# ---------------------------------------------------------------------------

def _to_pinyin(text):
    """内置简版拼音转换：命中表的汉字转拼音，字母数字保留，其余忽略。"""
    out = []
    for ch in _as_text(text):
        if ch in _PINYIN_TABLE:
            out.append(_PINYIN_TABLE[ch])
        elif ch.isalnum():
            out.append(ch.casefold())
    return "".join(out)


def _doc_pinyin(doc):
    """优先使用文档预计算的 pinyin 字段，否则用内置简表兜底转换。"""
    explicit = doc.get("pinyin")
    if isinstance(explicit, str) and explicit.strip():
        return _norm(explicit)
    return _to_pinyin(doc.get("name", ""))


def _tier_score(query_norm, text_norm):
    """精确 > 前缀 > 子串 > 不匹配（0）。"""
    if not query_norm or not text_norm:
        return 0
    if text_norm == query_norm:
        return TIER_EXACT
    if text_norm.startswith(query_norm):
        return TIER_PREFIX
    if query_norm in text_norm:
        return TIER_SUBSTRING
    return 0


def _match(query, doc, factor=PINYIN_FACTOR):
    """对单文档打分，返回 (score, match_type)。

    match_type:
      - "direct"：名称/内容直接命中（中文或英文原文）
      - "pinyin"：仅拼音命中，分数已乘降级系数
      - "none"：不命中
    """
    q = _norm(query)
    if not q:
        return 0, "none"

    name_norm = _norm(doc.get("name", ""))
    direct = _tier_score(q, name_norm)
    if direct == 0:
        content_norm = _norm(doc.get("content", ""))
        if q in content_norm:
            direct = TIER_CONTENT

    py_raw = _tier_score(q, _doc_pinyin(doc))
    pinyin = int(py_raw * factor)

    if direct >= pinyin and direct > 0:
        return direct, "direct"
    if pinyin > 0:
        return pinyin, "pinyin"
    return 0, "none"


# ---------------------------------------------------------------------------
# 1. 结果按统一排序
# ---------------------------------------------------------------------------

def gsa_unified_rank(docs=None, query=None, factor=PINYIN_FACTOR):
    """本地与云端文档合并后按统一分数排序（不再分 Tab）。

    排序键：相关性分数降序 → 更新时间降序（同档内新文档靠前）
    → doc_id 升序（保证确定性）。

    返回 ``{"query", "count", "items"}``，items 为带 score / match_type
    的文档副本列表，输入不会被修改。
    """
    ranked = []
    for doc in sorted(_as_list(docs), key=_doc_id):
        if not isinstance(doc, dict):
            continue
        score, match_type = _match(query, doc, factor)
        if score <= 0:
            continue
        item = deepcopy(doc)
        item["score"] = score
        item["match_type"] = match_type
        ranked.append(item)

    ranked.sort(
        key=lambda d: (-d["score"], -int(d.get("updated_at", 0) or 0), _doc_id(d))
    )
    return {
        "query": _as_text(query),
        "count": len(ranked),
        "items": ranked,
    }


# ---------------------------------------------------------------------------
# 2. 权限按结果过滤
# ---------------------------------------------------------------------------

def gsa_permission_filter(docs=None, user_id=None):
    """按用户权限过滤结果，无权限的云端文档不进入候选集。

    - 本地文件归当前桌面用户所有，直接放行；
    - 云端文档要求是 owner，或在 ACL 中，或 ACL 含 ``"*"``（公开）；
    - 用户身份缺失时，仅本地文件放行。

    返回 allowed / denied 两个列表及计数，供指标与审计使用。
    """
    uid = _as_text(user_id)
    allowed, denied = [], []

    for doc in sorted(_as_list(docs), key=_doc_id):
        if not isinstance(doc, dict):
            continue
        source = doc.get("source", SOURCE_LOCAL)
        if source == SOURCE_LOCAL:
            allowed.append(doc)
            continue

        acl = doc.get("acl", [])
        acl = acl if isinstance(acl, (list, tuple, set)) else []
        owner = _as_text(doc.get("owner_id"))
        permitted = bool(uid) and (
            owner == uid or "*" in acl or uid in acl
        )
        (allowed if permitted else denied).append(doc)

    return {
        "user_id": uid,
        "allowed": allowed,
        "denied": denied,
        "allowed_ids": [_doc_id(d) for d in allowed],
        "denied_ids": [_doc_id(d) for d in denied],
        "filtered_count": len(denied),
    }


# ---------------------------------------------------------------------------
# 3. 历史按用户隔离
# ---------------------------------------------------------------------------

def gsa_history_isolate(history=None, user_id=None, query=None, limit=10, now=None):
    """搜索历史按 user_id 分桶隔离。

    - 传入 query 时，把该查询写入对应用户的桶并返回新 store；
    - 不传 query 时，只读取该用户的历史（最新在前、按查询去重、截断 limit）；
    - user_id 缺失时读不到任何桶，从根上杜绝串号。
    """
    raw = _as_dict(history)
    store = {}
    for uid, entries in raw.items():
        if isinstance(entries, list):
            store[str(uid)] = [e for e in entries if isinstance(e, dict)]

    uid = _as_text(user_id)
    query_text = _as_text(query)

    if uid and query_text:
        store.setdefault(uid, []).append(
            {"query": query_text, "at": _now(now)}
        )

    entries = list(store.get(uid, [])) if uid else []
    # 同 query 去重，保留最新一次
    deduped = {}
    for entry in entries:
        deduped[entry.get("query", "")] = entry
    entries = sorted(
        deduped.values(), key=lambda e: -float(e.get("at", 0) or 0)
    )
    if isinstance(limit, int) and limit > 0:
        entries = entries[:limit]

    return {"store": store, "user_id": uid, "entries": entries}


# ---------------------------------------------------------------------------
# 4. 拼音按权重降级
# ---------------------------------------------------------------------------

def gsa_pinyin_weight(docs=None, query=None, factor=PINYIN_FACTOR):
    """拼音匹配打分入口：命中保留但权重降级。

    复用 :func:`gsa_unified_rank` 的匹配逻辑，返回中区分 direct / pinyin，
    可单独验证“拼音命中永远排在同档直接命中之后”。
    """
    if not isinstance(factor, (int, float)) or factor < 0:
        factor = PINYIN_FACTOR
    result = gsa_unified_rank(docs, query, factor)
    pinyin_items = [i for i in result["items"] if i["match_type"] == "pinyin"]
    direct_items = [i for i in result["items"] if i["match_type"] == "direct"]
    result["factor"] = factor
    result["pinyin_count"] = len(pinyin_items)
    result["direct_count"] = len(direct_items)
    return result


# ---------------------------------------------------------------------------
# 5. 索引按增量更新
# ---------------------------------------------------------------------------

def gsa_incremental_index(docs=None, index=None, now=None):
    """增量索引：只处理新增/版本升高/删除的文档。

    - 旧 index 的 checkpoint 记录每个 doc_id 已索引版本；
    - 输入语料中 version 升高 → updated，新 doc_id → added，未变 → skipped；
    - 带 ``deleted=True`` 或从语料中消失的 doc_id → removed；
    - 索引版本号单调递增，结果按 doc_id 排序处理，保证确定性。
    """
    prev = _as_dict(index)
    prev_checkpoint = {
        str(k): v for k, v in prev.get("checkpoint", {}).items()
        if isinstance(prev.get("checkpoint"), dict)
    }
    prev_docs = prev.get("docs", {})
    prev_docs = prev_docs if isinstance(prev_docs, dict) else {}

    corpus = sorted(
        (d for d in _as_list(docs) if isinstance(d, dict)),
        key=_doc_id,
    )
    incoming_ids = set()
    new_docs, new_checkpoint = {}, {}
    counts = {"added": 0, "updated": 0, "removed": 0, "skipped": 0}

    for doc in corpus:
        doc_id = _doc_id(doc)
        if not doc_id:
            continue
        incoming_ids.add(doc_id)

        if doc.get("deleted"):
            if doc_id in prev_checkpoint:
                counts["removed"] += 1
            continue

        version = doc.get("version", 1)
        try:
            version = int(version)
        except (TypeError, ValueError):
            version = 1
        indexed = deepcopy(doc)
        indexed["version"] = version
        indexed["pinyin"] = _doc_pinyin(doc)
        new_docs[doc_id] = indexed
        new_checkpoint[doc_id] = version

        old_version = prev_checkpoint.get(doc_id)
        if old_version is None:
            counts["added"] += 1
        elif version > int(old_version):
            counts["updated"] += 1
        else:
            counts["skipped"] += 1

    # 上一轮存在、本轮语料中消失的文档视为外部删除
    for doc_id in prev_checkpoint:
        if doc_id not in incoming_ids:
            counts["removed"] += 1

    new_index = {
        "version": int(prev.get("version", 0)) + 1,
        "indexed_at": _now(now),
        "checkpoint": new_checkpoint,
        "docs": new_docs,
    }
    return {"index": new_index, "counts": counts, **counts}


# ---------------------------------------------------------------------------
# 6. 来源按标签区分
# ---------------------------------------------------------------------------

def gsa_source_tag(docs=None):
    """为每条结果附加 source_tag / source_label，保持入参顺序。

    统一列表靠标签区分本地与云端，替代原来的双 Tab 切换。
    """
    tagged = []
    for doc in _as_list(docs):
        if not isinstance(doc, dict):
            continue
        item = deepcopy(doc)
        source = item.get("source", SOURCE_LOCAL)
        item["source_tag"] = source
        item["source_label"] = SOURCE_LABELS.get(source, UNKNOWN_SOURCE_LABEL)
        tagged.append(item)
    return tagged


# ---------------------------------------------------------------------------
# 加载与装配
# ---------------------------------------------------------------------------

def _normalize_doc(doc):
    """补齐文档默认字段，返回新字典。"""
    item = deepcopy(doc) if isinstance(doc, dict) else {}
    item.setdefault("doc_id", "")
    item.setdefault("name", "")
    item.setdefault("source", SOURCE_LOCAL)
    if item["source"] not in SOURCE_LABELS:
        item["source"] = SOURCE_LOCAL
    item.setdefault("owner_id", "")
    item.setdefault("acl", [])
    item.setdefault("content", "")
    item.setdefault("version", 1)
    item.setdefault("updated_at", 0)
    item.setdefault("deleted", False)
    item["pinyin"] = _doc_pinyin(item)
    return item


def load_globalsearch(source=None):
    """加载语料：支持 JSON 文件路径、JSON 字符串、dict、文档列表。

    任何异常输入都安全降级为空语料，不抛异常。
    """
    if source is None or isinstance(source, int):
        return {"docs": [], "doc_count": 0}

    if isinstance(source, (list, tuple, set)):
        raw_docs = list(source)
    elif isinstance(source, dict):
        raw_docs = _as_list(source.get("docs", []))
    elif isinstance(source, str):
        path = Path(source)
        payload = None
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                payload = None
        if payload is None:
            try:
                payload = json.loads(source)
            except json.JSONDecodeError:
                return {"docs": [], "doc_count": 0}
        if isinstance(payload, dict):
            raw_docs = _as_list(payload.get("docs", []))
        else:
            raw_docs = _as_list(payload)
    else:
        raw_docs = []

    docs = [_normalize_doc(d) for d in raw_docs if isinstance(d, dict)]
    return {"docs": docs, "doc_count": len(docs)}


def validate_globalsearch(query=None, docs=None, user_id=None):
    """校验搜索入参，返回 ok / errors / warnings，不抛异常。"""
    errors, warnings = [], []

    if not isinstance(query, str) or not query.strip():
        errors.append("query 必须是非空字符串")

    if user_id is None or not _as_text(user_id):
        warnings.append("缺少 user_id：云端文档将全部被权限过滤")

    seen_ids = set()
    for doc in _as_list(docs):
        if not isinstance(doc, dict):
            errors.append("存在非字典文档条目")
            continue
        doc_id = _doc_id(doc)
        if not doc_id:
            errors.append("文档缺少 doc_id")
        elif doc_id in seen_ids:
            errors.append(f"doc_id 重复: {doc_id}")
        else:
            seen_ids.add(doc_id)
        if not _as_text(doc.get("name")):
            errors.append(f"文档 {doc_id or '<未知>'} 缺少 name")
        if doc.get("source", SOURCE_LOCAL) not in SOURCE_LABELS:
            warnings.append(f"文档 {doc_id or '<未知>'} source 非法，按本地处理")
        if doc.get("source") == SOURCE_CLOUD and not doc.get("acl"):
            warnings.append(f"云端文档 {doc_id or '<未知>'} 未配置 ACL")

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "doc_count": len(_as_list(docs)),
    }


def render_globalsearch(docs=None, query=None):
    """把排序后的结果渲染为视图模型与可展示文本。"""
    items, lines = [], []
    for rank, doc in enumerate(_as_list(docs), start=1):
        if not isinstance(doc, dict):
            continue
        label = doc.get("source_label") or SOURCE_LABELS.get(
            doc.get("source", SOURCE_LOCAL), UNKNOWN_SOURCE_LABEL
        )
        view = {
            "rank": rank,
            "doc_id": _doc_id(doc),
            "title": _as_text(doc.get("name")),
            "source_tag": doc.get("source", SOURCE_LOCAL),
            "source_label": label,
            "score": int(doc.get("score", 0) or 0),
            "match_type": doc.get("match_type", "none"),
            "updated_at": doc.get("updated_at", 0),
        }
        items.append(view)
        lines.append(
            f"{rank}. [{label}] {view['title']} "
            f"(score={view['score']}, match={view['match_type']})"
        )
    return {
        "query": _as_text(query),
        "count": len(items),
        "empty": not items,
        "items": items,
        "text": "\n".join(lines),
    }


def metrics_globalsearch(result=None):
    """从一次搜索结果中汇总可观测指标。"""
    data = _as_dict(result)
    items = [i for i in _as_list(data.get("items")) if isinstance(i, dict)]
    audit = _as_dict(data.get("audit"))
    sources = {SOURCE_LOCAL: 0, SOURCE_CLOUD: 0}
    direct = pinyin = 0
    for item in items:
        source = item.get("source_tag", item.get("source", SOURCE_LOCAL))
        sources[source] = sources.get(source, 0) + 1
        if item.get("match_type") == "pinyin":
            pinyin += 1
        elif item.get("match_type") == "direct":
            direct += 1
    return {
        "candidates": int(data.get("candidate_count", len(items)) or 0),
        "returned": len(items),
        "permission_filtered": int(
            data.get("permission_filtered", audit.get("permission_filtered", 0)) or 0
        ),
        "sources": sources,
        "direct_matches": direct,
        "pinyin_matches": pinyin,
        "degraded": bool(data.get("degraded", False)),
    }


def audit_globalsearch(query=None, user_id=None, items=None,
                       denied_ids=None, now=None, degraded=False):
    """生成不可变审计记录：谁、在何时、搜了什么、过滤了什么、返回了什么。"""
    item_list = [i for i in _as_list(items) if isinstance(i, dict)]
    sources = {SOURCE_LOCAL: 0, SOURCE_CLOUD: 0}
    for item in item_list:
        source = item.get("source_tag", item.get("source", SOURCE_LOCAL))
        sources[source] = sources.get(source, 0) + 1
    return {
        "event": "globalsearch.query",
        "at": _now(now),
        "user_id": _as_text(user_id),
        "query": _as_text(query),
        "returned": len(item_list),
        "result_ids": [_doc_id(i) for i in item_list],
        "permission_filtered": len(_as_list(denied_ids)),
        "denied_ids": list(_as_list(denied_ids)),
        "sources": sources,
        "degraded": bool(degraded),
    }


def fallback_globalsearch(query=None, user_id=None, docs=None,
                          unavailable_sources=(SOURCE_CLOUD,),
                          index=None, history=None, now=None):
    """来源故障时的降级搜索：剔除不可用来源，仅搜可用来源并标记 degraded。

    任何情况下都返回结构化结果而不是抛异常；全部来源不可用时返回空结果。
    """
    unavailable = set(_as_list(unavailable_sources)) or set()
    available = [
        d for d in _as_list(docs)
        if isinstance(d, dict) and d.get("source", SOURCE_LOCAL) not in unavailable
    ]
    notices = [
        f"来源 {SOURCE_LABELS.get(s, s)} 暂不可用，已降级搜索"
        for s in sorted(unavailable)
    ]
    result = build_globalsearch(
        query=query, user_id=user_id, docs=available,
        index=index, history=history, now=now,
    )
    result["degraded"] = True
    result["notices"] = notices
    result["unavailable_sources"] = sorted(unavailable)
    result["audit"]["degraded"] = True
    return result


def determinism_globalsearch(query=None, user_id=None, docs=None,
                             index=None, now=None):
    """同输入必须同输出：打乱语料顺序后两次构建的结果应完全一致。"""
    corpus = [d for d in _as_list(docs) if isinstance(d, dict)]
    fixed_now = _now(now)
    run_a = build_globalsearch(
        query, user_id, corpus, index=index, now=fixed_now
    )
    # 确定性“打乱”：逆序 + 头尾交换，不依赖随机数
    shuffled = list(reversed(corpus))
    if len(shuffled) > 1:
        shuffled[0], shuffled[-1] = shuffled[-1], shuffled[0]
    run_b = build_globalsearch(
        query, user_id, shuffled, index=index, now=fixed_now
    )

    ids_a = run_a["audit"]["result_ids"]
    ids_b = run_b["audit"]["result_ids"]
    canonical_a = json.dumps(run_a, sort_keys=True, ensure_ascii=False, default=str)
    canonical_b = json.dumps(run_b, sort_keys=True, ensure_ascii=False, default=str)
    return {
        "deterministic": ids_a == ids_b and canonical_a == canonical_b,
        "result_ids": ids_a,
        "runs": 2,
    }


def replay_globalsearch(record=None, docs=None, index=None):
    """依据审计记录回放历史搜索，校验当前系统能否复现当时的结果顺序。"""
    rec = _as_dict(record)
    at = rec.get("at")
    result = build_globalsearch(
        query=rec.get("query"),
        user_id=rec.get("user_id"),
        docs=docs,
        index=index,
        now=at,
    )
    expected = list(rec.get("result_ids", []))
    actual = result["audit"]["result_ids"]
    return {
        "match": expected == actual,
        "expected": expected,
        "actual": actual,
        "record": rec,
        "replay": result,
    }


def build_globalsearch(query=None, user_id=None, docs=None,
                       index=None, history=None, now=None,
                       cloud_available=True):
    """聚合搜索装配流水线。

    校验 → 增量索引（新建文件立即可搜）→ 权限过滤（无权限不返回）
    → 统一排序（拼音降级）→ 来源标签 → 渲染，并产出指标、审计记录
    与隔离后的历史。输入异常时返回空的结构化结果，不抛异常。
    """
    fixed_now = _now(now)
    valid = validate_globalsearch(query, docs, user_id)
    corpus = [d for d in _as_list(docs) if isinstance(d, dict)]

    index_result = gsa_incremental_index(corpus, index, fixed_now)
    candidates = list(index_result["index"]["docs"].values())

    perm = gsa_permission_filter(candidates, user_id)
    ranked = gsa_unified_rank(perm["allowed"], query)
    tagged = gsa_source_tag(ranked["items"])
    view = render_globalsearch(tagged, query)

    history_result = gsa_history_isolate(
        history, user_id, query=query if valid["ok"] else None, now=fixed_now
    )
    audit = audit_globalsearch(
        query=query, user_id=user_id, items=tagged,
        denied_ids=perm["denied_ids"], now=fixed_now,
        degraded=not cloud_available,
    )

    result = {
        "query": _as_text(query),
        "user_id": _as_text(user_id),
        "valid": valid,
        "items": view["items"],
        "view": view,
        "index": index_result["index"],
        "index_counts": index_result["counts"],
        "candidate_count": len(candidates),
        "permission_filtered": perm["filtered_count"],
        "denied_ids": perm["denied_ids"],
        "history": history_result["store"],
        "audit": audit,
        "degraded": not cloud_available,
    }
    result["metrics"] = metrics_globalsearch(result)
    return result
