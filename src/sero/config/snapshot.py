"""Render the sign-in the scheduled OpenBao snapshot uses (optional, off by default).

The CronJob in deploy/openbao/snapshot holds no OpenBao token. Each run it posts its
own service account token, one the cluster made for OpenBao, to the workload JWT
method in the root namespace and gets back a token that can take a raft snapshot and
nothing else. This module renders the two objects that make that sign-in work: the
policy and the role. They are part of the root configuration only when the deployment
config turns the snapshot on:

    deployment:
      openbao:
        snapshot:
          enabled: true

The policy and the role live in the root namespace because a raft snapshot is the
whole server: OpenBao refuses the request from inside a namespace.

Pure: it reads an in-memory config and returns values. Nothing here holds a secret.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sero.config.auth import AuthRole, jwt_role
from sero.config.loader import DeploymentConfig
from sero.config.policies import Policy, path_block
from sero.config.teams import ConfigError

# One name for the policy, the role, the service account and the CronJob, so a
# person who finds one of them can find the rest.
SNAPSHOT_NAME = "sero-openbao-snapshot"
# Who the pod's projected token is made for. The manifest asks the cluster for a
# token with this audience and the role accepts no other.
SNAPSHOT_AUDIENCE = "sero-openbao"
SNAPSHOT_PATH = "sys/storage/raft/snapshot"
# A run signs in, takes the snapshot and is done; the token has no reason to
# outlive the job's own deadline.
SNAPSHOT_TOKEN_TTL = "10m"

DEFAULT_NAMESPACE = "sero"

_KNOWN_KEYS = frozenset({"enabled", "namespace", "service_account"})
# A Kubernetes namespace or service account name, close enough to refuse a
# wildcard or a separator before it reaches a bound subject.
_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")


@dataclass(frozen=True)
class SnapshotSignin:
    """Which service account the snapshot job runs as."""

    namespace: str = DEFAULT_NAMESPACE
    service_account: str = SNAPSHOT_NAME

    @property
    def subject(self) -> str:
        return f"system:serviceaccount:{self.namespace}:{self.service_account}"


def snapshot_signin(config: DeploymentConfig | None) -> SnapshotSignin | None:
    """The snapshot job's identity, or None when the snapshot is not turned on.

    Read from ``deployment.openbao.snapshot``. Absent, or ``enabled: false``, is
    off: the root configuration then carries nothing for it.
    """
    if config is None:
        return None
    openbao = config.settings.get("openbao") or {}
    if not isinstance(openbao, dict):
        raise ConfigError("'deployment.openbao' must be a mapping")
    block = openbao.get("snapshot")
    if block is None:
        return None
    if not isinstance(block, dict):
        raise ConfigError("'deployment.openbao.snapshot' must be a mapping")
    unknown = sorted(set(block) - _KNOWN_KEYS)
    if unknown:
        raise ConfigError(
            f"'deployment.openbao.snapshot' has unknown keys: {', '.join(unknown)}; "
            f"known keys: {', '.join(sorted(_KNOWN_KEYS))}"
        )
    enabled = block.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError("'deployment.openbao.snapshot.enabled' must be true or false")
    if not enabled:
        return None
    names = {}
    for key, default in (("namespace", DEFAULT_NAMESPACE), ("service_account", SNAPSHOT_NAME)):
        value = block.get(key, default)
        if not isinstance(value, str) or not _NAME_RE.match(value):
            raise ConfigError(
                f"'deployment.openbao.snapshot.{key}' must be a Kubernetes name "
                "(lower-case letters, digits, '-' and '.')"
            )
        names[key] = value
    if names["service_account"] == "default":
        raise ConfigError(
            "'deployment.openbao.snapshot.service_account' must not be 'default': "
            "every pod in the namespace that names no account runs as it"
        )
    return SnapshotSignin(**names)


def snapshot_policy() -> Policy:
    """Read on the raft snapshot path and nothing else."""
    return Policy.from_blocks(SNAPSHOT_NAME, [path_block(SNAPSHOT_PATH, ["read"])])


def snapshot_role(signin: SnapshotSignin) -> AuthRole:
    """The role the job signs in to: one service account, one audience, ten minutes."""
    return jwt_role(
        SNAPSHOT_NAME,
        policies=[SNAPSHOT_NAME],
        bound_audiences=[SNAPSHOT_AUDIENCE],
        bound_subject=signin.subject,
        ttl=SNAPSHOT_TOKEN_TTL,
        max_ttl=SNAPSHOT_TOKEN_TTL,
    )
