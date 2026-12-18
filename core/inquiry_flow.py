"""Operational availability. No decisions about hypotheses, probabilities or stance."""


def actions(*, remaining, ready, checked, reviewed, consulted):
    if type(remaining) is not int or remaining < 0:
        raise ValueError("invalid discovery budget")
    if reviewed and not checked:
        raise ValueError("no confirmation to review")
    if checked:
        return [] if reviewed else ["reflect"]
    available = [] if consulted else ["consult"]
    if remaining:
        available.append("explore")
    if ready:
        available.append("freeze")
    return available
