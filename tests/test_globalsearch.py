import pytest
import desktop.globalsearch as mod

CASES = [
    ("gsa_unified_rank", (1,)),
    ("gsa_permission_filter", (1,)),
    ("gsa_history_isolate", (1,)),
    ("gsa_pinyin_weight", (1,)),
    ("gsa_incremental_index", (1,)),
    ("gsa_source_tag", (1,)),
    ("load_globalsearch", (1,)),
    ("build_globalsearch", (1,)),
    ("render_globalsearch", (1,)),
    ("validate_globalsearch", (1,)),
    ("metrics_globalsearch", (1,)),
    ("audit_globalsearch", (1,)),
    ("fallback_globalsearch", (1,)),
    ("determinism_globalsearch", (1,)),
    ("replay_globalsearch", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
