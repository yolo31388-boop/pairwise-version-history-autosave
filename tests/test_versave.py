import pytest
import desktop.versave as mod

CASES = [
    ("vsh_snapshot_dedup", (1,)),
    ("vsh_time_group", (1,)),
    ("vsh_manual_mark", (1,)),
    ("vsh_fork_prompt", (1,)),
    ("vsh_backup_before", (1,)),
    ("vsh_gc_policy", (1,)),
    ("load_versave", (1,)),
    ("build_versave", (1,)),
    ("render_versave", (1,)),
    ("validate_versave", (1,)),
    ("metrics_versave", (1,)),
    ("audit_versave", (1,)),
    ("fallback_versave", (1,)),
    ("determinism_versave", (1,)),
    ("replay_versave", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
