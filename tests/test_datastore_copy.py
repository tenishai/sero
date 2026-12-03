"""The one-time move of the datastore from one database to another.

Both sides are brought up by the migrations, as a deployment's are, and the
copy is read back: what these hold is that every table arrives whole, that a
target with rows is never written over by accident, and that nothing is kept
when the two sides are not the same schema.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from sero.datastore import copy_db
from sero.datastore.models import (
    Base,
    Job,
    McpAllowListEntry,
    McpRefreshToken,
    NamespaceRequest,
    RevealFlow,
    RevealGrant,
    ToolCallLog,
)
from sero.web.boot import run_migrations

NOW = datetime(2026, 11, 3, 14, 5, 9, tzinfo=UTC)


def _database(tmp_path, name):
    url = f"sqlite:///{tmp_path / name}"
    run_migrations(url)
    return url


def _fill(url):
    """One row in every table, with the shapes that do not survive a careless
    copy: a nested JSON value, a list, a null, and a timestamp."""
    with Session(create_engine(url)) as session:
        session.add_all(
            [
                ToolCallLog(
                    ts=NOW,
                    user_email="op@example.com",
                    method="tools/call",
                    tool_name="list_mounts",
                    status="ok",
                    duration_ms=12,
                    redacted_args={"namespace": "team-a", "paths": ["a", "b"]},
                ),
                McpRefreshToken(
                    jti="jti-1",
                    family_id="fam-1",
                    user_email="op@example.com",
                    client_id="client",
                    audience="sero",
                    expires_at=NOW + timedelta(days=30),
                ),
                McpAllowListEntry(email="op@example.com", added_by="admin@example.com"),
                NamespaceRequest(
                    requester_email="op@example.com",
                    team_name="team-a",
                    environments=["dev", "prod"],
                    members=["op@example.com"],
                    job_id=7,
                ),
                Job(id=7, kind="team-onboarding", requested_by="admin@example.com"),
                RevealFlow(state="s-1", pkce_verifier="v", requester_email="op@example.com"),
                RevealGrant(
                    id="g-1",
                    user_email="op@example.com",
                    expires_at=NOW + timedelta(minutes=5),
                    auth_time=NOW,
                    idp_assertion_id="assertion-1",
                ),
            ]
        )
        session.commit()


def _counts(url):
    with create_engine(url).connect() as conn:
        return {
            t.name: conn.execute(select(func.count()).select_from(t)).scalar_one()
            for t in Base.metadata.sorted_tables
        }


def _run(monkeypatch, source, target, *args):
    monkeypatch.setenv(copy_db.FROM_ENV, source)
    monkeypatch.setenv(copy_db.TO_ENV, target)
    return copy_db.main(list(args))


def test_every_table_arrives_and_reads_back_the_same(tmp_path, monkeypatch, capsys):
    source = _database(tmp_path, "from.db")
    _fill(source)
    # A target nobody has migrated: the copy brings it to head itself.
    target = f"sqlite:///{tmp_path / 'to.db'}"

    assert _run(monkeypatch, source, target) == 0

    assert _counts(target) == dict.fromkeys(_counts(source), 1)
    with Session(create_engine(target)) as session:
        call = session.scalars(select(ToolCallLog)).one()
        assert call.redacted_args == {"namespace": "team-a", "paths": ["a", "b"]}
        assert call.ts.replace(tzinfo=UTC) == NOW
        assert session.scalars(select(NamespaceRequest)).one().environments == ["dev", "prod"]
    out = capsys.readouterr().out
    assert "verified 7 tables row for row" in out
    # A database URL carries a password: neither one is ever echoed.
    assert "from.db" not in out and "to.db" not in out


def test_a_target_with_rows_is_refused_until_replace_is_given(tmp_path, monkeypatch, capsys):
    source = _database(tmp_path, "from.db")
    _fill(source)
    target = _database(tmp_path, "to.db")
    with Session(create_engine(target)) as session:
        session.add(McpAllowListEntry(email="other@example.com", added_by="admin@example.com"))
        session.commit()

    assert _run(monkeypatch, source, target) == 2
    assert "mcp_allow_list" in capsys.readouterr().out
    assert _counts(target)["mcp_allow_list"] == 1
    assert _counts(target)["jobs"] == 0

    assert _run(monkeypatch, source, target, "--replace") == 0
    with Session(create_engine(target)) as session:
        assert session.scalars(select(McpAllowListEntry.email)).all() == ["op@example.com"]


def test_a_source_on_another_migration_is_refused_and_nothing_is_written(
    tmp_path, monkeypatch, capsys
):
    source = _database(tmp_path, "from.db")
    _fill(source)
    with create_engine(source).begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = 'older'"))
    target = f"sqlite:///{tmp_path / 'to.db'}"

    assert _run(monkeypatch, source, target) == 2
    assert "not on the same migration" in capsys.readouterr().out
    assert set(_counts(target).values()) == {0}


def test_the_check_counts_what_postgres_would_refuse(tmp_path, monkeypatch, capsys):
    source = _database(tmp_path, "from.db")
    _fill(source)
    monkeypatch.setenv(copy_db.FROM_ENV, source)
    monkeypatch.delenv(copy_db.TO_ENV, raising=False)
    assert copy_db.main(["--check"]) == 0

    with create_engine(source).begin() as conn:
        conn.execute(text("UPDATE jobs SET error = 'bad' || char(0) || 'byte'"))
    assert copy_db.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert "NUL byte: jobs.error in 1 value(s)" in out
    assert "bad" not in out
