from pathlib import Path

from .storage import Store


def ingest(event, *, db_path: str | Path | None = None) -> bool:
    """Persist a validated external event; return False if its ID was already recorded."""
    with Store(db_path) as store:
        return store.ingest(event)


__all__ = ["ingest"]
