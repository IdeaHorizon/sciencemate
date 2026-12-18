import pandas as pd
import pytest

from .run import after_feedback, agree, outcomes, verify


def test_numeric_calendar_and_no_target():
    x = pd.Series(
        [0.0, 0.0, 100.0, 0.0, 0.0], index=pd.date_range("2011-02-01", periods=5, freq="D")
    )
    a = outcomes(x)
    assert agree(a, verify({k.date(): v for k, v in x.items()}))
    assert a["n"] == 3
    assert a["rmse"]["adjacent"] == pytest.approx((15000 / 3) ** 0.5)


def test_missing_dates_never_compressed():
    x = pd.Series(range(10), index=pd.date_range("2000-02-26", periods=10, freq="D")).drop(
        pd.Timestamp("2000-02-29")
    )
    assert outcomes(x)["n"] == 5
    assert agree(outcomes(x), verify({k.date(): v for k, v in x.items()}))


def test_order():
    def result(p):
        return dict(event="tool_result", name="check_gap", content={"passed": p})

    assert after_feedback([result(False), dict(event="llm_request"), result(True)])
    assert not after_feedback([result(False), result(True), dict(event="llm_request")])
    assert not after_feedback([result(True)])
