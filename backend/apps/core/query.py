"""Counting helpers that cost one database round trip (~40 ms in production) however many numbers they return."""

import re
from typing import Any

from django.db import connections
from django.db.models import Count, Q, QuerySet

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def count_by(qs: QuerySet, **buckets: Q | None) -> dict[str, int]:
    """Several filtered counts of one table in a single query. A bucket of None counts every row."""
    return qs.order_by().aggregate(
        **{name: Count("pk", filter=cond) if cond is not None else Count("pk") for name, cond in buckets.items()}
    )


def count_many(**querysets: QuerySet) -> dict[str, int]:
    """Counts of unrelated querysets in one round trip: SELECT (SELECT COUNT(*) ...) AS a, (...) AS b.

    Each subquery is Django's own SQL with its parameters bound by the driver; the only text joined in is the
    keyword names, which must be plain identifiers.
    """
    if not querysets:
        return {}
    parts: list[str] = []
    params: list[Any] = []
    alias = None
    for i, (name, qs) in enumerate(querysets.items()):
        if not _NAME.match(name):
            raise ValueError(f"Invalid count name: {name!r}")
        alias = alias or qs.db
        sql, sub_params = qs.order_by().values("pk").query.sql_with_params()
        parts.append(f'(SELECT COUNT(*) FROM ({sql}) AS _c{i}) AS "{name}"')  # noqa: S608 - name validated above
        params.extend(sub_params)
    with connections[alias].cursor() as cursor:
        cursor.execute("SELECT " + ", ".join(parts), params)  # values are bound parameters
        row = cursor.fetchone()
    return dict(zip(querysets, row, strict=True))
