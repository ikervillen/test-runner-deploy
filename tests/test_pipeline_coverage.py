from ingesta_delta_lake.pipeline_coverage import Coverage


def test_silver_coverage_keeps_effective_revisions_across_restarts(tmp_path):
    family, origin = "LISTA_RECH", "origin"
    earlier = "2026-01-01T04:10:00"
    later = "2026-02-01T14:10:00"
    first = (family, origin, earlier, [1, "first", "empty"])
    newer = (family, origin, later, [2, "recent", "data"])
    root = Coverage(tmp_path, None).updated([first, newer])
    reopened = Coverage(tmp_path, root)
    assert reopened.lookup(family, origin, earlier) == first[3]
    assert reopened.lookup(family, origin, later) == newer[3]
    assert reopened.lookup(family, origin, "2026-01-01T04:20:00") is None
    before = len(list((tmp_path / "coverage").rglob("*.json")))
    assert reopened.updated([newer, first, first]) == root
    assert len(list((tmp_path / "coverage").rglob("*.json"))) == before
    pending = Coverage(tmp_path, root).updated(
        [(family, origin, earlier, [3, "new-revision", "pending"])]
    )
    still_pending = Coverage(tmp_path, pending)
    assert still_pending.updated([first]) == pending
    assert still_pending.lookup(family, origin, earlier)[2] == "pending"
    applied = still_pending.updated([(family, origin, earlier, [3, "new-revision", "data"])])
    assert Coverage(tmp_path, applied).lookup(family, origin, earlier)[2] == "data"
    assert Coverage(tmp_path, root).lookup(family, origin, earlier)[2] == "empty"
