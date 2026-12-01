import pytest

from paytrace.models import PipelineRecord
from paytrace.storage import PostgresRepository


class FakeCursor:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params):
        self.calls.append((query, params))
        if self.fail:
            raise RuntimeError("insert failed")


class FakeConnection:
    def __init__(self, fail=False):
        self.cursor_instance = FakeCursor(fail)
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self.cursor_instance

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_repository_rolls_back_and_reraises_on_failure():
    connection = FakeConnection(fail=True)
    record = PipelineRecord(
        source_message_id="m1",
        rail="UPI",
        disposition="quarantined",
        payload_hash="a" * 64,
        payload=b"{}",
        reason="invalid_json",
    )
    with pytest.raises(RuntimeError, match="insert failed"):
        PostgresRepository(connection).persist([record])
    assert connection.commits == 0
    assert connection.rollbacks == 1
