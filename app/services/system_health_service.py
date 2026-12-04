import os

import psycopg
from openai import OpenAI, OpenAIError


class SystemHealthService:
    def __init__(self):
        self.database_url = os.getenv("DATABASE_URL")
        self.openai_api_key = os.getenv("OPENAI_API_KEY")
        self.embedding_model = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")

    def check(self):
        database = self._check_database()
        openai = self._check_openai()
        return {
            "status": "ok" if database["status"] == openai["status"] == "ok" else "degraded",
            "backend": {
                "vector_memory_backend": "pgvector",
                "database_configured": bool(self.database_url),
                "openai_configured": bool(self.openai_api_key),
                "embedding_model": self.embedding_model,
            },
            "database": database,
            "openai": openai,
        }

    def _check_database(self):
        if not self.database_url:
            return {
                "status": "missing",
                "detail": "DATABASE_URL is not configured."
            }

        try:
            with psycopg.connect(self.database_url, connect_timeout=3) as connection:
                connection.execute("SET LOCAL statement_timeout = '2s'")
                vector_enabled, table_exists = connection.execute(
                    """
                    SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector'),
                           to_regclass('memory_embeddings') IS NOT NULL
                    """
                ).fetchone()
        except psycopg.Error:
            return {"status": "unavailable", "detail": "Database diagnostics did not respond."}

        return {
            "status": "ok" if vector_enabled and table_exists else "degraded",
            "pgvector_enabled": vector_enabled,
            "memory_embeddings_table_exists": table_exists,
        }

    def _check_openai(self):
        if not self.openai_api_key:
            return {
                "status": "missing",
                "detail": "OPENAI_API_KEY is not configured."
            }

        try:
            with OpenAI(api_key=self.openai_api_key, timeout=4, max_retries=0) as client:
                embedding = client.embeddings.create(
                    model=self.embedding_model,
                    input="health check",
                )
                dimensions = len(embedding.data[0].embedding) if embedding.data else 0
        except OpenAIError:
            dimensions = 0

        return {
            "status": "ok" if dimensions else "unavailable",
            "embedding_model": self.embedding_model,
            "embedding_dimensions": dimensions,
        }
