"""Production must not run on a SQLite file that a redeploy would erase."""

from backend.config import Settings

SAFE = dict(environment="production", auth_mode="token", secret_key="x" * 40, token_encryption_key="k" * 44)


def _problems(monkeypatch, url, volume=None):
    if volume is None:
        monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    else:
        monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", volume)
    return Settings(_env_file=None, database_url=url, **SAFE).production_problems()


def test_container_sqlite_refused_in_production(monkeypatch):
    assert any("DATABASE_URL" in p for p in _problems(monkeypatch, "sqlite:////app/backend/sunpocket.db"))


def test_postgres_accepted(monkeypatch):
    assert _problems(monkeypatch, "postgresql://u:p@postgres.railway.internal:5432/railway") == []


def test_sqlite_on_mounted_volume_accepted(monkeypatch, tmp_path):
    assert _problems(monkeypatch, f"sqlite:///{tmp_path}/sunpocket.db", volume=str(tmp_path)) == []


def test_sqlite_outside_volume_refused(monkeypatch, tmp_path):
    assert any("DATABASE_URL" in p for p in _problems(monkeypatch, "sqlite:////app/x.db", volume=str(tmp_path)))


def test_sqlite_fine_in_development(monkeypatch):
    monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    assert Settings(_env_file=None, environment="development", database_url="sqlite:///x.db").production_problems() == []
