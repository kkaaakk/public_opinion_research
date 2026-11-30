"""Durable public-opinion workflow entry points."""


def get_workflow(config=None):
    """Reject the retired in-process factory with an actionable migration error."""
    raise ValueError(
        "Use the durable Run API for DBOS execution; no in-process workflow factory"
    )


__all__ = ["get_workflow"]
