"""Save one OpenBao raft snapshot somewhere other than OpenBao's own disk.

    python -m sero.snapshot save          take one snapshot, check it, store it
    python -m sero.snapshot check FILE    check a snapshot file the same way

This is what the optional CronJob in deploy/openbao/snapshot runs. ``save`` reads:

    BAO_ADDR       where OpenBao answers, for example http://sero-openbao.sero.svc:8200
    BAO_ROLE       the role the pod signs in to OpenBao as, with its own service account
                   token. The role may read sys/storage/raft/snapshot and nothing else
                   (root-config writes it when deployment.openbao.snapshot is on).
    BAO_JWT_FILE   that service account token, one made for OpenBao (a projected volume)
    BAO_AUTH       the JWT sign-in the role is on, default "jwt"
    BAO_TOKEN      in place of the three above: a token that may read
                   sys/storage/raft/snapshot. Never printed.
    SNAPSHOT_TO    gs://bucket/prefix   a Cloud Storage bucket, written as the pod's own
                                        cloud identity
                   file:///dir          a mounted directory; the newest SNAPSHOT_KEEP
                                        files stay (default 28)
    SNAPSHOT_NAME  the name in the file name, default "openbao"

A snapshot holds every secret, sealed with OpenBao's own key. It restores only into an
OpenBao that can unseal with the same key, so the copy is no use without that key and no
danger without it. docs/operating.md has the restore.

The snapshot is asked for in the root namespace: inside a namespace OpenBao answers that
the operation is unavailable.

Standard library only, on purpose: it imports nothing else from this package, so the file
also runs alone (python snapshot.py check FILE) where the image is not at hand.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

# The pod's cloud identity, from the node's metadata address. Plain http by design: the
# address never leaves the node.
METADATA_TOKEN = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
GCS = "https://storage.googleapis.com"

DEFAULT_KEEP = 28


class Refused(Exception):
    """Something a person can act on. The message is the whole report."""


def _open(request: urllib.request.Request, what: str, timeout: int = 120) -> bytes:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return answer.read()
    except urllib.error.HTTPError as err:
        said = err.read(2000).decode("utf-8", "replace").strip()
        try:
            parsed = json.loads(said)
        except ValueError:
            parsed = None
        # OpenBao answers {"errors": [...]}, the store {"error": {"message": ...}}.
        if isinstance(parsed, dict) and isinstance(parsed.get("errors"), list):
            said = "; ".join(str(line) for line in parsed["errors"])
        elif isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            said = str(parsed["error"].get("message", said))
        raise Refused(f"{what}: answered {err.code}. {said}".rstrip()) from None
    except (urllib.error.URLError, OSError) as err:
        raise Refused(f"{what}: no answer ({getattr(err, 'reason', err)})") from None


def _size(count: int) -> str:
    return f"{count / 1e6:.1f} MB" if count >= 1e6 else f"{count / 1e3:.0f} KB"


def sign_in(addr: str, mount: str, role: str, jwt_file: str) -> str:
    """The pod's own service account token, traded for an OpenBao token that lasts minutes."""
    try:
        jwt = Path(jwt_file).read_text().strip()
    except OSError as err:
        raise Refused(f"the pod's own token: cannot read {jwt_file} ({err.strerror})") from None
    request = urllib.request.Request(
        f"{addr.rstrip('/')}/v1/auth/{mount.strip('/')}/login",
        data=json.dumps({"role": role, "jwt": jwt}).encode(),
        method="POST",
    )
    answer = json.loads(_open(request, f"OpenBao, asked to sign the pod in as {role}", timeout=60))
    return answer["auth"]["client_token"]


def take(addr: str, token: str) -> bytes:
    request = urllib.request.Request(
        addr.rstrip("/") + "/v1/sys/storage/raft/snapshot", headers={"X-Vault-Token": token}
    )
    return _open(request, "OpenBao, asked for a snapshot", timeout=60)


def check(snapshot: bytes) -> dict:
    """Open the snapshot and hold every part to the checksums it carries. Returns its meta."""
    try:
        with tarfile.open(fileobj=io.BytesIO(snapshot), mode="r:gz") as tar:
            parts = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
    except (tarfile.TarError, OSError, EOFError) as err:
        raise Refused(f"not a snapshot: it does not open ({err})") from None
    for needed in ("meta.json", "state.bin", "SHA256SUMS"):
        if needed not in parts:
            raise Refused(f"not a whole snapshot: {needed} is missing")
    sums = {}
    for line in parts["SHA256SUMS"].decode("utf-8", "replace").splitlines():
        fields = line.split()
        if len(fields) == 2:
            sums[fields[1]] = fields[0]
    for name in ("meta.json", "state.bin"):
        if sums.get(name) != hashlib.sha256(parts[name]).hexdigest():
            raise Refused(f"damaged snapshot: {name} does not match its checksum")
    try:
        meta = json.loads(parts["meta.json"])
    except ValueError:
        raise Refused("damaged snapshot: meta.json does not read") from None
    if meta.get("Size") != len(parts["state.bin"]):
        raise Refused("damaged snapshot: the state is not the size the snapshot says")
    if not meta.get("Index"):
        raise Refused("empty snapshot: it holds no writes")
    return meta


def _cloud_token() -> str:
    request = urllib.request.Request(METADATA_TOKEN, headers={"Metadata-Flavor": "Google"})
    last = ""
    for _ in range(12):  # the identity can take a few seconds to arrive in a new pod
        try:
            return json.loads(_open(request, "the pod's cloud identity", timeout=5))["access_token"]
        except Refused as err:
            last = str(err)
            time.sleep(5)
    raise Refused(last)


def to_bucket(target: urllib.parse.ParseResult, name: str, snapshot: bytes) -> str:
    bucket = target.netloc
    key = "/".join(p for p in (target.path.strip("/"), name) if p)
    # ifGenerationMatch=0: write only where nothing is. A copy is never written over.
    query = urllib.parse.urlencode({"uploadType": "media", "name": key, "ifGenerationMatch": "0"})
    request = urllib.request.Request(
        f"{GCS}/upload/storage/v1/b/{bucket}/o?{query}",
        data=snapshot,
        method="POST",
        headers={"Authorization": f"Bearer {_cloud_token()}", "Content-Type": "application/gzip"},
    )
    stored = json.loads(_open(request, f"the bucket {bucket}", timeout=300))
    # The store's own account of what it holds. md5 is what the store reports, and it is
    # used here as a transfer check, not as a defence.
    ours = base64.b64encode(hashlib.md5(snapshot, usedforsecurity=False).digest()).decode()
    if stored.get("md5Hash") != ours or int(stored.get("size", -1)) != len(snapshot):
        raise Refused(
            f"the bucket {bucket} holds something other than what was sent: gs://{bucket}/{key}"
        )
    return f"gs://{bucket}/{key}"


def to_directory(target: urllib.parse.ParseResult, name: str, snapshot: bytes, keep: int) -> str:
    directory = Path(urllib.parse.unquote(target.path))
    if not directory.is_dir():
        raise Refused(f"{directory} is not a directory in this pod")
    final = directory / name
    partial = directory / (name + ".partial")
    try:
        partial.write_bytes(snapshot)
        if partial.read_bytes() != snapshot:
            raise Refused(f"{directory} holds something other than what was written")
        partial.rename(final)
    except OSError as err:
        partial.unlink(missing_ok=True)
        raise Refused(f"{directory} would not take the file ({err.strerror})") from None
    stem = name.rsplit("-", 1)[0]
    for old in sorted(directory.glob(f"{stem}-*.snap"))[:-keep]:
        old.unlink()
    return str(final)


def _keep(env: dict) -> int:
    raw = env.get("SNAPSHOT_KEEP") or str(DEFAULT_KEEP)
    if not raw.isdigit() or int(raw) < 1:
        raise Refused("SNAPSHOT_KEEP must be a whole number, 1 or more")
    return int(raw)


def save(env: dict | None = None) -> str:
    env = os.environ if env is None else env
    missing = [n for n in ("BAO_ADDR", "SNAPSHOT_TO") if not env.get(n)]
    if not env.get("BAO_TOKEN") and not (env.get("BAO_ROLE") and env.get("BAO_JWT_FILE")):
        missing.append("BAO_ROLE and BAO_JWT_FILE (or BAO_TOKEN)")
    if missing:
        raise Refused("not set: " + ", ".join(missing))
    target = urllib.parse.urlparse(env["SNAPSHOT_TO"])
    if (
        target.scheme not in ("gs", "file")
        or (target.scheme == "gs" and not target.netloc)
        or (target.scheme == "file" and not target.path)
        or "<" in env["SNAPSHOT_TO"]
    ):
        raise Refused("SNAPSHOT_TO must be gs://bucket/prefix or file:///dir")
    keep = _keep(env)
    token = env.get("BAO_TOKEN") or sign_in(
        env["BAO_ADDR"], env.get("BAO_AUTH") or "jwt", env["BAO_ROLE"], env["BAO_JWT_FILE"]
    )
    snapshot = take(env["BAO_ADDR"], token)
    meta = check(snapshot)
    now = datetime.now(UTC)
    label = env.get("SNAPSHOT_NAME") or "openbao"
    name = f"{label}-{now:%Y%m%dT%H%M%SZ}.snap"
    if target.scheme == "gs":
        where = to_bucket(target, f"{now:%Y/%m/%d}/{name}", snapshot)
    else:
        where = to_directory(target, name, snapshot, keep)
    return (
        f"saved {where}: {_size(len(snapshot))}, raft index {meta['Index']}, "
        f"sha256 {hashlib.sha256(snapshot).hexdigest()[:16]}"
    )


def main(argv: list[str]) -> int:
    try:
        if argv[1:] == ["save"]:
            print(save())
        elif len(argv) == 3 and argv[1] == "check":
            try:
                data = Path(argv[2]).read_bytes()
            except OSError as err:
                raise Refused(f"cannot read {argv[2]} ({err.strerror})") from None
            meta = check(data)
            print(
                f"whole: {_size(len(data))}, raft index {meta['Index']}, "
                f"sha256 {hashlib.sha256(data).hexdigest()[:16]}"
            )
        else:
            print((__doc__ or "").strip(), file=sys.stderr)
            return 2
    except Refused as err:
        print(f"no snapshot saved: {err}" if argv[1:2] == ["save"] else str(err), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
