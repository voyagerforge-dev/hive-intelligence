"""The notice for hive-gen's deprecated model stages: taxonomy, assignment and distillation.

Only those three. The card model, the facet passes, conformance, the index and the other
commands are not deprecated.
"""
from __future__ import annotations

import warnings
from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps

MODEL_STAGES_NOTICE = (
    "hive-gen's model stages (taxonomy, assignment and distillation) are deprecated and will "
    "be removed in a later release. Ingest with hive ingest on the assistant route, and "
    "publish through the Hive App connector."
)

# Set while a deprecated entry point is running, so the stages it calls in turn stay quiet.
_announced: ContextVar[bool] = ContextVar("hivegen_model_stage_announced", default=False)


def model_stage[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Mark an entry point into a model stage. Each call from outside warns once, whichever
    other stages it goes on to run, and otherwise behaves as before."""

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        if _announced.get():
            return func(*args, **kwargs)
        # stacklevel=2 attributes the warning to the caller, which is `__main__` for
        # `python -m hive.gen.run`. Python's default filters hide a DeprecationWarning
        # attributed to an imported module, so without it an operator never sees this one.
        warnings.warn(MODEL_STAGES_NOTICE, DeprecationWarning, stacklevel=2)
        token = _announced.set(True)
        try:
            return func(*args, **kwargs)
        finally:
            _announced.reset(token)

    return wrapper
