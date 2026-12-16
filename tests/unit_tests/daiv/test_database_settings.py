import runpy

from tests.unit_tests.test_template_comments import DAIV_DIR

DATABASE_SETTINGS = DAIV_DIR / "daiv" / "settings" / "components" / "database.py"


def test_connections_turn_jit_off(monkeypatch):
    for name in ("DB_NAME", "DB_USER", "DB_PASSWORD"):
        monkeypatch.setenv(name, "daiv")

    settings = runpy.run_path(str(DATABASE_SETTINGS))

    assert settings["DATABASES"]["default"]["OPTIONS"]["options"] == "-c jit=off"
