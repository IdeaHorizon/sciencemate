"""Size title/abstract requests without editing the source records."""
from __future__ import annotations

import json

# Near the former 24 x 1,000 or 4 x 6,000 character inputs. Count serialized
# bytes so escapes and non-ASCII records are reflected in the request size.
TARGET_BYTES = 24 * 1024


def record_batches(records, *, max_records):
    """Limit reply count separately. A single large record gets its own batch."""
    batch = []
    used = 0
    for ref, paper in records:
        # Include the largest row id and list separator in the estimate.
        size = len(json.dumps(dict(paper, id=max_records - 1), ensure_ascii=False).encode()) + 2
        if batch and (len(batch) == max_records or used + size > TARGET_BYTES):
            yield batch
            batch = []
            used = 0
        batch.append((ref, paper))
        used += size
    if batch:
        yield batch


def fits_context(instruction, content, *, window, reply_tokens):
    """Reserve the reply and chat envelope. Only tokenize near the window."""
    available = (window or 32768) - reply_tokens - 64
    if len(instruction.encode()) + len(content.encode()) <= available:
        return True
    from core.summarizer import estimate_text_tokens
    try:
        return estimate_text_tokens(instruction) + estimate_text_tokens(content) <= available
    except ValueError:
        # A literal special token in untrusted text can be rejected by the encoder.
        return False
