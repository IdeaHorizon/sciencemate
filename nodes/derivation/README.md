# Derivation node

The node develops and checks mathematical reasoning. It preserves assumptions,
intermediate steps, the actual expressions checked, counterexamples, limitations
and useful next actions. Exploration, an incomplete proof and a failed conjecture
are legitimate deliverables.

## Verification identity

Use the shared `check_step`, `find_counterexample`, `dimensional_check` and
`limit_check` tools as appropriate. A step can reference the returned `probe` as
`verification_ref`. The runtime resolves the real local receipt and supplies the
actual tool, status and checked expression; the model does not copy a credential
block. A copied or invented `verified` label has no authority. Missing receipts
remain unverified, and actual failed receipts remain failed.

`verified`, `numerically_supported`, `inconclusive`, `failed` and `unverified`
retain distinct meanings. Numerical agreement is support, not a proof. A receipt
identifies the computation performed; it does not prove that a prose claim follows
from the expression checked or that all assumptions are justified.

## Persistence and review

Save useful work even with scientific or structural concerns. Save/freeze
observers attach actual quality findings and source diagnostics without requiring
them to pass. Invalid metadata containers produce local field errors. Freeze
preserves an immutable version and grants no scientific approval. Exploratory
confirmation declarations are retained as claims rather than actual discharges.

The optional specialist review examines consequential steps, domains, uncertainty,
counterexamples and source identity. It does not impose a copied receipt, score,
state-version or review signature as permission to continue research.

- `harness.yaml`: scientific remit and tools
- `tools/derivation_contract.py`: runtime receipt binding and quality observations
- `hooks.py`: actual verification ledger context
- `review_spec.md`: specialist scientific review
- `tests/`: real execution, evidence and persistence regression coverage
