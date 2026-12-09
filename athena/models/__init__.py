"""Firestore data-access layer — shared client singleton and query utilities."""

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

# In App Engine the project ID is inferred from the environment.
db: firestore.Client = firestore.Client()


def find_by_legacy_ref(
    collection: str, legacy_ref: str, limit: int = 5
) -> list[dict]:
    """Return raw documents in *collection* bearing *legacy_ref*.

    Raises on query failure so callers (e.g. ``find_imported``) never create
    duplicates on a transient read error.
    """
    wanted = (legacy_ref or "").strip()
    if not wanted:
        return []
    docs = (
        db.collection(collection)
        .where(filter=FieldFilter("legacy_ref", "==", wanted))
        .limit(limit)
        .stream()
    )
    return [d.to_dict() or {} for d in docs]


def aggregation_values(results: object) -> dict:
    """Flatten an ``AggregationQuery.get()`` result into ``{alias: value}``.

    ``get()`` returns a list whose items are lists of ``AggregationResult``
    (one inner list per streamed ``RunAggregationQueryResponse`` message);
    a flat list of results is tolerated for robustness.
    """
    values: dict = {}
    for item in results:  # type: ignore[attr-defined]
        batch = item if isinstance(item, (list, tuple)) else [item]
        for agg in batch:
            alias = getattr(agg, "alias", None)
            if alias is not None:
                values[alias] = agg.value
    return values
