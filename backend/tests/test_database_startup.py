from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine.url import make_url

from src import database, main


DATABASE_URL = "postgresql+asyncpg://postgres:test%40password@db:5432/sweepstake_spfl"


def test_installed_postgresql_sync_driver_is_available():
    engine = create_engine("postgresql+psycopg2://")
    try:
        assert engine.dialect.dbapi.__name__ == "psycopg2"
    finally:
        engine.dispose()


@pytest.mark.parametrize("exists", [True, False])
def test_database_creation_uses_installed_sync_driver(monkeypatch, exists):
    monkeypatch.setattr(database, "_IS_SQLITE", False)
    engine = MagicMock()
    factory = Mock(return_value=engine)
    connection = engine.connect.return_value.__enter__.return_value
    connection.execute.return_value.scalar.return_value = 1 if exists else None
    monkeypatch.setattr(database, "create_engine", factory)

    database.ensure_database_exists(DATABASE_URL)

    url = make_url(factory.call_args.args[0])
    assert url.drivername == "postgresql+psycopg2"
    assert url.database == "postgres"
    assert url.password == "test@password"
    assert connection.execute.call_count == (1 if exists else 2)


def test_startup_migrations_use_installed_sync_driver(monkeypatch):
    monkeypatch.setattr(main.settings, "database_url", DATABASE_URL)
    config = Mock()
    monkeypatch.setattr(main, "_build_alembic_config", Mock(return_value=config))
    monkeypatch.setattr(main, "_autogenerate_if_needed", Mock(return_value=False))
    upgrade = Mock()
    monkeypatch.setattr(main.command, "upgrade", upgrade)
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    factory = Mock(return_value=engine)
    monkeypatch.setattr(main, "create_engine", factory)

    main.run_alembic_startup_workflow()

    url = make_url(factory.call_args.args[0])
    assert url.drivername == "postgresql+psycopg2"
    assert url.database == "sweepstake_spfl"
    assert url.password == "test@password"
    upgrade.assert_called_once_with(config, "heads")
    assert "pg_advisory_lock" in str(connection.execute.call_args_list[0].args[0])
    assert "pg_advisory_unlock" in str(connection.execute.call_args_list[-1].args[0])
    engine.dispose.assert_called_once()
