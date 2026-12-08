"""六个修复点的行为级验证（不依赖第三方库，标准 pytest 即可运行）。"""

import desktop.globalsearch as gs


def _doc(**kw):
    base = {"version": 1, "updated_at": 0, "acl": [], "deleted": False}
    base.update(kw)
    return base


# ---------- 1. 统一排序：本地与云端合并到一条列表，按统一分数排序 ----------

def test_unified_rank_merges_local_and_cloud_in_one_list():
    docs = [
        _doc(doc_id="c1", name="项目方案", source=gs.SOURCE_CLOUD, updated_at=100),
        _doc(doc_id="l1", name="项目预算", source=gs.SOURCE_LOCAL, updated_at=200),
        _doc(doc_id="l2", name="无关文件", source=gs.SOURCE_LOCAL),
    ]
    result = gs.gsa_unified_rank(docs, "项目")
    ids = [i["doc_id"] for i in result["items"]]
    # 命中项本地/云端混排在同一条列表，未命中项被剔除
    assert set(ids) == {"c1", "l1"}
    assert result["count"] == 2
    # 两个名称同为前缀命中（同档 80 分），updated_at 更新的靠前
    assert ids == ["l1", "c1"]
    assert all("score" in i and "match_type" in i for i in result["items"])


def test_unified_rank_deterministic_tiebreak_by_doc_id():
    docs = [
        _doc(doc_id="b", name="报表", updated_at=0),
        _doc(doc_id="a", name="报表", updated_at=0),
    ]
    result = gs.gsa_unified_rank(docs, "报表")
    assert [i["doc_id"] for i in result["items"]] == ["a", "b"]


# ---------- 2. 权限按结果过滤：无权限云端文档不进入结果 ----------

def test_permission_filter_removes_cloud_docs_without_access():
    docs = [
        _doc(doc_id="mine", source=gs.SOURCE_CLOUD, owner_id="u1", acl=[]),
        _doc(doc_id="shared", source=gs.SOURCE_CLOUD, owner_id="u9", acl=["u1"]),
        _doc(doc_id="public", source=gs.SOURCE_CLOUD, owner_id="u9", acl=["*"]),
        _doc(doc_id="secret", source=gs.SOURCE_CLOUD, owner_id="u9", acl=["u2"]),
        _doc(doc_id="local", source=gs.SOURCE_LOCAL),
    ]
    result = gs.gsa_permission_filter(docs, "u1")
    assert set(result["allowed_ids"]) == {"mine", "shared", "public", "local"}
    assert result["denied_ids"] == ["secret"]
    assert result["filtered_count"] == 1


def test_permission_filter_without_user_only_local_passes():
    docs = [
        _doc(doc_id="c", source=gs.SOURCE_CLOUD, owner_id="x", acl=["*"]),
        _doc(doc_id="l", source=gs.SOURCE_LOCAL),
    ]
    result = gs.gsa_permission_filter(docs, None)
    assert result["allowed_ids"] == ["l"]
    assert result["denied_ids"] == ["c"]


# ---------- 3. 历史按用户隔离 ----------

def test_history_is_isolated_per_user():
    result = gs.gsa_history_isolate(
        history={}, user_id="u1", query="项目方案", now=10
    )
    store = result["store"]
    # u2 读取时看不到 u1 写入的查询
    other = gs.gsa_history_isolate(store, "u2")
    assert other["entries"] == []
    mine = gs.gsa_history_isolate(store, "u1")
    assert [e["query"] for e in mine["entries"]] == ["项目方案"]


def test_history_dedup_keeps_latest_and_respects_limit():
    store = gs.gsa_history_isolate({}, "u1", "a", now=1)["store"]
    store = gs.gsa_history_isolate(store, "u1", "b", now=2)["store"]
    store = gs.gsa_history_isolate(store, "u1", "a", now=3)["store"]
    result = gs.gsa_history_isolate(store, "u1", limit=1)
    assert [e["query"] for e in result["entries"]] == ["a"]
    full = gs.gsa_history_isolate(store, "u1")
    assert [e["query"] for e in full["entries"]] == ["a", "b"]


# ---------- 4. 拼音按权重降级：拼音命中排在中文直接命中之后 ----------

def test_pinyin_match_ranks_below_direct_match():
    docs = [
        # 名称直接包含查询串 xiangmu（英文/原文直接命中，子串档 60 分）
        _doc(doc_id="direct", name="xiangmu-guide"),
        # 中文文档，仅通过拼音 xiangmu 命中（60 * 0.5 = 30 分）
        _doc(doc_id="pinyin", name="项目方案", pinyin="xiangmufangan"),
    ]
    result = gs.gsa_pinyin_weight(docs, "xiangmu")
    ids = [i["doc_id"] for i in result["items"]]
    assert ids == ["direct", "pinyin"]
    by_id = {i["doc_id"]: i for i in result["items"]}
    assert by_id["direct"]["match_type"] == "direct"
    assert by_id["pinyin"]["match_type"] == "pinyin"
    assert by_id["pinyin"]["score"] <= 50
    assert by_id["direct"]["score"] > by_id["pinyin"]["score"]


def test_builtin_pinyin_table_matches_pinyin_query():
    # 不带 pinyin 字段，走内置简表：项目总结 -> xiangmuzongjie，命中 xiangmu
    docs = [_doc(doc_id="p", name="项目总结")]
    result = gs.gsa_unified_rank(docs, "xiangmu")
    assert result["items"][0]["doc_id"] == "p"
    assert result["items"][0]["match_type"] == "pinyin"


# ---------- 5. 索引按增量更新 ----------

def test_incremental_index_only_touches_changed_docs():
    docs = [_doc(doc_id="d1", name="a", version=1)]
    first = gs.gsa_incremental_index(docs)
    assert first["counts"] == {"added": 1, "updated": 0, "removed": 0, "skipped": 0}
    assert first["index"]["version"] == 1

    # 第二轮：d1 未变，新增 d2
    docs2 = docs + [_doc(doc_id="d2", name="b", version=1)]
    second = gs.gsa_incremental_index(docs2, first["index"])
    assert second["counts"] == {"added": 1, "updated": 0, "removed": 0, "skipped": 1}
    assert second["index"]["version"] == 2

    # 第三轮：d1 升版本
    docs3 = [_doc(doc_id="d1", name="a2", version=2),
             _doc(doc_id="d2", name="b", version=1)]
    third = gs.gsa_incremental_index(docs3, second["index"])
    assert third["counts"] == {"added": 0, "updated": 1, "removed": 0, "skipped": 1}
    assert third["index"]["checkpoint"]["d1"] == 2


def test_incremental_index_detects_deletion():
    first = gs.gsa_incremental_index([_doc(doc_id="d1", version=1)])
    # 语料中消失 → removed
    gone = gs.gsa_incremental_index([], first["index"])
    assert gone["removed"] == 1 and "d1" not in gone["index"]["docs"]
    # 显式删除标记 → removed
    flagged = gs.gsa_incremental_index(
        [_doc(doc_id="d1", version=1, deleted=True)], first["index"]
    )
    assert flagged["removed"] == 1


# ---------- 6. 来源按标签区分 ----------

def test_source_tag_labels_every_doc():
    docs = [
        _doc(doc_id="l", source=gs.SOURCE_LOCAL),
        _doc(doc_id="c", source=gs.SOURCE_CLOUD),
        _doc(doc_id="x", source="weird"),
    ]
    tagged = gs.gsa_source_tag(docs)
    assert [t["source_tag"] for t in tagged] == ["local", "cloud", "weird"]
    assert tagged[0]["source_label"] == "本地文件"
    assert tagged[1]["source_label"] == "云端文档"
    assert tagged[2]["source_label"] == "未知来源"
    # 不修改原对象
    assert "source_label" not in docs[0]


# ---------- 端到端流水线 ----------

def test_build_pipeline_filters_before_ranking_and_audits():
    docs = [
        _doc(doc_id="ok", name="项目方案", source=gs.SOURCE_CLOUD,
             owner_id="u1", acl=[], updated_at=5),
        _doc(doc_id="no", name="项目秘密", source=gs.SOURCE_CLOUD,
             owner_id="u9", acl=["u2"], updated_at=99),
        _doc(doc_id="loc", name="项目本地", source=gs.SOURCE_LOCAL, updated_at=1),
    ]
    result = gs.build_globalsearch("项目", "u1", docs, now=1000)
    ids = [i["doc_id"] for i in result["items"]]
    # 无权限文档即使更“新”也不会出现
    assert "no" not in ids and set(ids) == {"ok", "loc"}
    assert result["permission_filtered"] == 1
    assert result["audit"]["denied_ids"] == ["no"]
    assert result["audit"]["user_id"] == "u1"
    # 历史按当前用户隔离写入
    assert "项目" in [e["query"] for e in
                     gs.gsa_history_isolate(result["history"], "u1")["entries"]]
    # 渲染视图带标签
    assert all("source_label" in i for i in result["view"]["items"])
    assert result["metrics"]["sources"] == {"local": 1, "cloud": 1}


def test_fallback_excludes_unavailable_cloud_source():
    docs = [
        _doc(doc_id="c", name="报表", source=gs.SOURCE_CLOUD, owner_id="u1"),
        _doc(doc_id="l", name="报表", source=gs.SOURCE_LOCAL),
    ]
    result = gs.fallback_globalsearch("报表", "u1", docs, now=1)
    assert [i["doc_id"] for i in result["items"]] == ["l"]
    assert result["degraded"] is True
    assert result["notices"]


def test_determinism_and_replay_reproduce_same_order():
    docs = [
        _doc(doc_id="a", name="报表 Q1", source=gs.SOURCE_LOCAL, updated_at=1),
        _doc(doc_id="b", name="报表 Q2", source=gs.SOURCE_CLOUD,
             owner_id="u1", acl=["*"], updated_at=2),
        _doc(doc_id="c", name="无关", source=gs.SOURCE_LOCAL),
    ]
    det = gs.determinism_globalsearch("报表", "u1", docs, now=42)
    assert det["deterministic"] is True

    first = gs.build_globalsearch("报表", "u1", docs, now=42)
    replay = gs.replay_globalsearch(first["audit"], docs)
    assert replay["match"] is True


def test_load_from_json_string_and_file(tmp_path):
    payload = '{"docs": [{"doc_id": "d1", "name": "项目", "source": "cloud"}]}'
    loaded = gs.load_globalsearch(payload)
    assert loaded["doc_count"] == 1
    assert loaded["docs"][0]["source"] == "cloud"
    assert loaded["docs"][0]["pinyin"]  # 加载时预计算拼音

    p = tmp_path / "corpus.json"
    p.write_text(payload, encoding="utf-8")
    assert gs.load_globalsearch(str(p))["doc_count"] == 1


def test_all_contract_functions_survive_integer_input():
    # 复刻 tests/test_globalsearch.py 的契约：fn(1) 必须返回非 None
    for name in [
        "gsa_unified_rank", "gsa_permission_filter", "gsa_history_isolate",
        "gsa_pinyin_weight", "gsa_incremental_index", "gsa_source_tag",
        "load_globalsearch", "build_globalsearch", "render_globalsearch",
        "validate_globalsearch", "metrics_globalsearch", "audit_globalsearch",
        "fallback_globalsearch", "determinism_globalsearch", "replay_globalsearch",
    ]:
        assert getattr(gs, name)(1) is not None
