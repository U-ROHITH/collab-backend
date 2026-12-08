"""Audit chain: one INSERT per entry, and streamed verification that agrees with the original algorithm."""

import hashlib
import json
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.identity import services
from apps.identity.models import AuditLog

pytestmark = pytest.mark.django_db


def _legacy_hash(log: AuditLog, prev: str) -> str:
    """The pre-optimisation formula, verbatim: rows written before the change must still verify."""
    payload = (
        f"{prev}:{log.id}:{log.created_at.isoformat() if log.created_at else ''}:{log.actor_id or ''}:"
        f"{log.action}:{log.entity_type}:{log.entity_id}:{json.dumps(log.metadata or {}, sort_keys=True)}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _write(n: int, **kw: object) -> list[AuditLog]:
    return [
        AuditLog.objects.create(action="t", entity_type="x", entity_id=str(i), metadata={"i": i}, **kw)
        for i in range(n)
    ]


def test_write_is_one_insert_and_matches_legacy_formula() -> None:
    first = _write(1)[0]
    with CaptureQueriesContext(connection) as q:
        log = AuditLog.objects.create(action="t", entity_type="x", entity_id="y", metadata={"b": 1, "a": [2]})
    writes = [x["sql"] for x in q.captured_queries if x["sql"].startswith(("INSERT", "UPDATE"))]
    assert len(writes) == 1 and writes[0].startswith("INSERT")
    log.refresh_from_db()
    assert log.prev_hash == first.hash
    assert log.hash == _legacy_hash(log, first.hash)


@pytest.mark.parametrize("chunk", [1, 2, 3, 5000])
def test_streamed_verify_across_chunks_and_equal_timestamps(monkeypatch: pytest.MonkeyPatch, chunk: int) -> None:
    monkeypatch.setattr(services, "AUDIT_VERIFY_CHUNK", chunk)
    same = timezone.now() - timedelta(days=1)
    _write(4, created_at=same)  # ties on created_at: the keyset must page by (created_at, id)
    _write(3)
    assert services.verify_audit_chain() == (True, 7, None)


@pytest.mark.parametrize("chunk", [2, 5000])
def test_streamed_verify_reports_first_broken_row(monkeypatch: pytest.MonkeyPatch, chunk: int) -> None:
    monkeypatch.setattr(services, "AUDIT_VERIFY_CHUNK", chunk)
    logs = _write(6)
    AuditLog.objects.filter(pk=logs[3].pk).update(metadata={"i": 999})  # tamper
    assert services.verify_audit_chain() == (False, 6, str(logs[3].pk))


def test_verify_empty_chain() -> None:
    AuditLog.objects.all()._raw_delete(AuditLog.objects.db)
    assert services.verify_audit_chain() == (True, 0, None)
