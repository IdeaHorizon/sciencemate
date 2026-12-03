from scripts.package import export_public_tree


def test_internal_acceptance_reports_stay_out_of_public_source(monkeypatch):
    paths = [
        "reports/controller-production-input-plan.json",
        "reports/some-run/backend-junit.xml",
        "nodes/example/reports/schema.json",
    ]
    monkeypatch.setattr(export_public_tree, "tracked_files", lambda: paths)

    assert export_public_tree.public_files() == ["nodes/example/reports/schema.json"]
