from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from openai import OpenAIError

from app.services import system_health_service as module


@pytest.mark.parametrize("table_exists", [False, True])
def test_health_checks_schema_without_reading_memory_rows(monkeypatch, table_exists):
    monkeypatch.setenv("DATABASE_URL", "dbname=health_test")
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("VECTOR_MEMORY_BACKEND", "json")
    connect = MagicMock()
    connection = connect.return_value.__enter__.return_value
    connection.execute.return_value.fetchone.return_value = (True, table_exists)
    monkeypatch.setattr(module.psycopg, "connect", connect)
    openai_factory = MagicMock()
    provider = openai_factory.return_value.__enter__.return_value
    provider.embeddings.create.return_value = SimpleNamespace(data=[SimpleNamespace(embedding=[0.0])])
    monkeypatch.setattr(module, "OpenAI", openai_factory)

    status = module.SystemHealthService().check()

    assert status["backend"]["vector_memory_backend"] == "pgvector"
    assert status["status"] == ("ok" if table_exists else "degraded")
    assert status["database"]["memory_embeddings_table_exists"] is table_exists
    queries = [call.args[0] for call in connection.execute.call_args_list]
    assert len(queries) == 2
    assert "to_regclass('memory_embeddings')" in queries[1]
    assert "FROM memory_embeddings" not in queries[1]
    connect.assert_called_once_with("dbname=health_test", connect_timeout=3)
    openai_factory.assert_called_once_with(api_key="test-only", timeout=4, max_retries=0)


def test_health_reports_dependency_failures_independently_without_raw_errors(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "dbname=health_test")
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setattr(module.psycopg, "connect", Mock(side_effect=psycopg.OperationalError("private")))
    openai_factory = MagicMock()
    provider = openai_factory.return_value.__enter__.return_value
    provider.embeddings.create.side_effect = OpenAIError("private")
    monkeypatch.setattr(module, "OpenAI", openai_factory)

    status = module.SystemHealthService().check()

    assert status["status"] == "degraded"
    assert status["database"]["status"] == status["openai"]["status"] == "unavailable"
    assert "private" not in repr(status)
    provider.embeddings.create.assert_called_once()
