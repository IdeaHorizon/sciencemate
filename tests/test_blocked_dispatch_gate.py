"""Historical failure data is readable feedback, never a dispatch permit."""


def test_old_situation_metadata_remains_readable():
    from core import run_history
    import inspect
    assert "from core.dispatch_gate" not in inspect.getsource(run_history)
    assert not __import__("pathlib").Path("core/dispatch_gate.py").exists()
