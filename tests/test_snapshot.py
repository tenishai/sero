"""The scheduled OpenBao snapshot: optional, and off until the config turns it on.

Three things are held here. The tool: it signs in with the pod's own token, takes
one snapshot, refuses a damaged one, and stores a whole one. The sign-in: root
config writes its policy and role only when ``deployment.openbao.snapshot.enabled``
is true, and what it writes audits clean. And the manifests: the names the CronJob
uses are the names the role is bound to, and the pod is handed no stored token.

Everything runs offline. OpenBao is a local stub that answers the two requests the
tool makes, and a "snapshot" is a small archive in the shape OpenBao sends.
"""

import hashlib
import io
import json
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

from fake_openbao import FakeOpenBao
from sero import snapshot
from sero.apply import cli
from sero.apply.audit import audit_all
from sero.apply.executor import apply_plan
from sero.apply.plan import root_config_plan
from sero.config.auth import jwt_auth, jwt_role
from sero.config.loader import load_deployment_config_text
from sero.config.snapshot import (
    SNAPSHOT_AUDIENCE,
    SNAPSHOT_NAME,
    SnapshotSignin,
    snapshot_policy,
    snapshot_role,
    snapshot_signin,
)
from sero.config.teams import ConfigError

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy" / "openbao" / "snapshot"
ISSUER = "https://issuer.example/.well-known/openid-configuration"
POD_JWT = "the-pods-own-token"
BAO_TOKEN = "a-token-good-for-minutes"


def archive(index=42, state=b"sealed bytes", damage=False):
    """A snapshot in the shape OpenBao sends: a gzipped tar with its own checksums."""
    meta = json.dumps({"Index": index, "Term": 3, "Size": len(state)}).encode()
    sums = "".join(
        f"{hashlib.sha256(body).hexdigest()}  {name}\n"
        for name, body in (("meta.json", meta), ("state.bin", state))
    ).encode()
    if damage:
        state = state[:-1] + b"!"
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, body in (("meta.json", meta), ("state.bin", state), ("SHA256SUMS", sums)):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return out.getvalue()


@pytest.fixture
def openbao():
    """A stand-in OpenBao: the JWT sign-in and the snapshot path, and what was asked."""

    class Handler(BaseHTTPRequestHandler):
        def answer(self, code, body):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            server.asked.append(("POST", self.path, sent))
            if sent != {"role": SNAPSHOT_NAME, "jwt": POD_JWT}:
                self.answer(400, json.dumps({"errors": ["role not found"]}).encode())
                return
            self.answer(200, json.dumps({"auth": {"client_token": BAO_TOKEN}}).encode())

        def do_GET(self):
            server.asked.append(("GET", self.path, self.headers.get("X-Vault-Token")))
            if self.headers.get("X-Vault-Token") != BAO_TOKEN:
                self.answer(403, json.dumps({"errors": ["permission denied"]}).encode())
                return
            self.answer(200, server.snapshot)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.asked = []
    server.snapshot = archive()
    server.addr = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def env_for(openbao, tmp_path, **more):
    jwt = tmp_path / "token"
    jwt.write_text(POD_JWT + "\n")
    copies = tmp_path / "copies"
    copies.mkdir(exist_ok=True)
    return {
        "BAO_ADDR": openbao.addr,
        "BAO_ROLE": SNAPSHOT_NAME,
        "BAO_JWT_FILE": str(jwt),
        "SNAPSHOT_TO": copies.as_uri(),
        **more,
    }


# The tool.


def test_a_run_signs_in_as_the_pod_takes_one_snapshot_and_stores_it(openbao, tmp_path):
    said = snapshot.save(env_for(openbao, tmp_path))

    assert openbao.asked == [
        ("POST", "/v1/auth/jwt/login", {"role": SNAPSHOT_NAME, "jwt": POD_JWT}),
        ("GET", "/v1/sys/storage/raft/snapshot", BAO_TOKEN),
    ]
    (stored,) = (tmp_path / "copies").iterdir()
    assert stored.read_bytes() == openbao.snapshot
    assert stored.name.startswith("openbao-") and stored.suffix == ".snap"
    assert said.startswith(f"saved {stored}: ") and "raft index 42" in said
    # The line a person reads in the job's log names no token.
    assert POD_JWT not in said and BAO_TOKEN not in said


def test_a_directory_keeps_the_newest_copies_and_no_more(openbao, tmp_path):
    env = env_for(openbao, tmp_path, SNAPSHOT_KEEP="2", SNAPSHOT_NAME="room")
    copies = tmp_path / "copies"
    for day in ("01", "02", "03"):
        (copies / f"room-202601{day}T000000Z.snap").write_bytes(b"older")
    (copies / "other-20260101T000000Z.snap").write_bytes(b"someone else's")

    snapshot.save(env)

    left = sorted(p.name for p in copies.iterdir())
    assert len(left) == 3
    assert left[0] == "other-20260101T000000Z.snap"
    assert left[1] == "room-20260103T000000Z.snap"
    assert (copies / left[2]).read_bytes() == openbao.snapshot


def test_a_damaged_snapshot_is_refused_and_nothing_is_stored(openbao, tmp_path):
    openbao.snapshot = archive(damage=True)
    env = env_for(openbao, tmp_path)

    with pytest.raises(snapshot.Refused, match="state.bin does not match its checksum"):
        snapshot.save(env)

    assert list((tmp_path / "copies").iterdir()) == []


@pytest.mark.parametrize(
    ("body", "why"),
    [
        (b"not an archive", "does not open"),
        (archive(index=0), "holds no writes"),
    ],
)
def test_check_refuses_what_is_not_a_whole_snapshot(body, why):
    with pytest.raises(snapshot.Refused, match=why):
        snapshot.check(body)


def test_check_reads_a_whole_snapshot(tmp_path, capsys):
    path = tmp_path / "one.snap"
    path.write_bytes(archive(index=7))

    assert snapshot.main(["snapshot", "check", str(path)]) == 0
    assert "raft index 7" in capsys.readouterr().out


def test_a_refused_sign_in_fails_the_run_in_openbaos_own_words(
    openbao, tmp_path, monkeypatch, capsys
):
    for name, value in env_for(openbao, tmp_path, BAO_ROLE="some-other-role").items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("BAO_TOKEN", raising=False)

    assert snapshot.main(["snapshot", "save"]) == 1

    said = capsys.readouterr().err
    assert said.startswith("no snapshot saved: ") and "role not found" in said
    assert POD_JWT not in said
    assert list((tmp_path / "copies").iterdir()) == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"BAO_ADDR": ""}, "not set: BAO_ADDR"),
        ({"BAO_ROLE": ""}, "BAO_ROLE and BAO_JWT_FILE"),
        # The value the manifest ships with, not yet filled in.
        ({"SNAPSHOT_TO": "gs://<bucket>/<prefix>"}, "SNAPSHOT_TO must be"),
        ({"SNAPSHOT_TO": "s3://bucket/prefix"}, "SNAPSHOT_TO must be"),
        ({"SNAPSHOT_KEEP": "0"}, "SNAPSHOT_KEEP"),
    ],
)
def test_a_run_that_is_not_set_up_asks_openbao_for_nothing(openbao, tmp_path, change, why):
    with pytest.raises(snapshot.Refused, match=why):
        snapshot.save(env_for(openbao, tmp_path, **change))

    assert openbao.asked == []


# The sign-in root config writes.


def config(block):
    return load_deployment_config_text(yaml.safe_dump({"deployment": {"openbao": block}}))


@pytest.mark.parametrize("block", [{}, {"snapshot": {}}, {"snapshot": {"enabled": False}}])
def test_the_snapshot_is_off_unless_the_config_turns_it_on(block):
    assert snapshot_signin(None) is None
    assert snapshot_signin(config(block)) is None


def test_turned_on_it_is_one_service_account_in_seros_namespace():
    assert snapshot_signin(config({"snapshot": {"enabled": True}})).subject == (
        f"system:serviceaccount:sero:{SNAPSHOT_NAME}"
    )
    moved = {"enabled": True, "namespace": "secrets", "service_account": "copier"}
    assert snapshot_signin(config({"snapshot": moved})).subject == (
        "system:serviceaccount:secrets:copier"
    )


@pytest.mark.parametrize(
    "block",
    [
        {"enabled": "yes"},
        {"enabled": True, "bucket": "somewhere"},
        {"enabled": True, "namespace": "*"},
        {"enabled": True, "service_account": "default"},
    ],
)
def test_a_block_it_cannot_hold_to_is_refused(block):
    with pytest.raises(ConfigError, match="deployment.openbao.snapshot"):
        snapshot_signin(config({"snapshot": block}))


def plan_text(tmp_path, text):
    path = tmp_path / "deployment.yaml"
    path.write_text(text)
    out = io.StringIO()
    argv = ["plan", "--phase", "root-config", "--jwt-discovery-url", ISSUER, "--config", str(path)]
    assert cli.main(argv, out=out) == 0
    return out.getvalue()


def test_root_config_writes_the_sign_in_only_when_it_is_turned_on(tmp_path):
    off = plan_text(tmp_path, "deployment:\n  kv_mount: kv\n")
    on = plan_text(tmp_path, "deployment:\n  openbao:\n    snapshot:\n      enabled: true\n")

    assert "snapshot" not in off
    assert f"write-policy sys/policies/acl/{SNAPSHOT_NAME}" in on
    assert f"write-auth-role auth/jwt/role/{SNAPSHOT_NAME}" in on


def test_the_role_reads_the_snapshot_path_and_lasts_ten_minutes():
    role = snapshot_role(SnapshotSignin())

    assert role.data["token_policies"] == [SNAPSHOT_NAME]
    assert role.data["bound_audiences"] == [SNAPSHOT_AUDIENCE]
    assert role.data["bound_subject"] == f"system:serviceaccount:sero:{SNAPSHOT_NAME}"
    assert (role.data["token_ttl"], role.data["token_max_ttl"]) == ("10m", "10m")
    assert role.data["token_no_default_policy"] is True
    assert snapshot_policy().hcl == (
        'path "sys/storage/raft/snapshot" {\n  capabilities = ["read"]\n}\n'
    )
    # A role that asks for no longer life carries no such field, as before.
    assert "token_max_ttl" not in jwt_role("r", policies=["p"], bound_audiences=["a"]).data


def test_what_root_config_writes_for_it_audits_with_no_findings():
    bao = FakeOpenBao()
    plan = root_config_plan(
        policies=[snapshot_policy()],
        auth_methods=[jwt_auth(discovery_url=ISSUER, roles=[snapshot_role(SnapshotSignin())])],
    )

    apply_plan(plan, client=bao, apply=True)

    (report,) = audit_all(bao)
    assert [f.render() for f in report.findings] == []
    assert report.counts["roles"] == 1


# The manifests.


def manifest(name):
    return yaml.safe_load((DEPLOY / name).read_text())


def test_the_cronjob_signs_in_as_the_account_the_role_is_bound_to():
    job = manifest("cronjob.yaml")
    pod = job["spec"]["jobTemplate"]["spec"]["template"]
    spec = pod["spec"]
    (container,) = spec["containers"]
    env = {e["name"]: e.get("value") for e in container["env"]}
    (volume,) = spec["volumes"]
    (source,) = volume["projected"]["sources"]

    assert manifest("serviceaccount.yaml")["metadata"]["name"] == SNAPSHOT_NAME
    assert spec["serviceAccountName"] == SNAPSHOT_NAME
    assert env["BAO_ROLE"] == SNAPSHOT_NAME
    assert source["serviceAccountToken"]["audience"] == SNAPSHOT_AUDIENCE
    assert (
        env["BAO_JWT_FILE"] == "/var/run/secrets/openbao/" + source["serviceAccountToken"]["path"]
    )
    assert container["command"] == ["python", "-m", "sero.snapshot", "save"]
    # The Services and the other network rules select "sero" and "openbao".
    assert pod["metadata"]["labels"]["app.kubernetes.io/name"] not in ("sero", "openbao")


def test_the_pod_is_handed_no_stored_token():
    text = (DEPLOY / "cronjob.yaml").read_text()
    spec = manifest("cronjob.yaml")["spec"]["jobTemplate"]["spec"]["template"]["spec"]

    assert spec["automountServiceAccountToken"] is False
    assert manifest("serviceaccount.yaml")["automountServiceAccountToken"] is False
    for word in ("secretKeyRef", "envFrom", "BAO_TOKEN", "secretName"):
        assert word not in text


def test_nothing_applies_the_snapshot_or_its_way_in_rule_by_default():
    listed = manifest("kustomization.yaml")["resources"]
    base = (ROOT / "k8s" / "base" / "kustomization.yaml").read_text()

    assert sorted(listed) == ["cronjob.yaml", "networkpolicy.yaml", "serviceaccount.yaml"]
    assert (DEPLOY / "way-in" / "openbao-from-snapshot.yaml").is_file()
    assert "snapshot" not in base
