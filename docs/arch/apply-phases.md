---
card: arch-card:sero-apply-phases
updated: 2026-12-07
anchor: src/sero/apply/cli.py sha=7a9bf8ea21a9e585b938aca4946208a20f08db4b
anchor: src/sero/apply/executor.py sha=8754d88f11612e42b38d3815510aa21e6d242fb3
anchor: src/sero/apply/plan.py sha=cbf5786718abe2a52051d90cf924e238eb8cd2ea
---
# apply-phases: render → plan → diff → write → verify, OpenBao then cluster

WHAT / SEAM: `run_phase(args, *, config, apply, address) -> PhaseRun` (apply/cli.py:675) is the ONE entry the CLI, the backend job runner (web/routes_admin.py:_work) and the machine lane's sync onboarding (web/service_lane.py `ClusterSync.onboard`, which runs inline in the request, not as a job) use. Phases: root-config, team-onboarding, app-onboarding, sync. Plan = ordered `WriteOp(kind, path, data, namespace)` list (apply/plan.py); executor `apply_plan(plan, client, apply) -> ApplyResult` (apply/executor.py:623).
OPS / FLOW: `_build` renders BOTH halves (plan + cluster documents) before any write → only for phases that render cluster documents (app-onboarding, sync), `_require_eso()` probes the operator/CRD version; root-config and team-onboarding skip the probe → only if the plan has ops: connect (BaoConnection.from_env + TokenAuth.from_env) → executor diffs EVERY op against live (create | update | already current | blocked) → if apply and nothing blocked: write each needed op, read back, verify → if OpenBao half blocked, stop → converge cluster documents (install/k8s.py). `PhaseRun.error` carries a post-write cluster failure alongside the report.
INVARIANTS:
- Dry-run default; when the plan has ops the dry-run still connects and reads so the diff is real. The sync phase has no ops, so it never connects to OpenBao. `plan` subcommand never connects.
- Whole plan diffed before any write; any blocked op → nothing written. WHY: no half-applied plans.
- Immutable fields (engine type, KV version) → blocked, never destroyed-and-recreated. WHY: changing them moves/destroys data; operator decision.
- Each write read back and verified before next op. WHY: a policy that silently fails to land is worse than a loud failure.
- OpenBao before cluster; blocked OpenBao half → cluster half not applied. WHY: a store applied against a role that does not exist fails later, elsewhere, at ESO refresh.
- Namespace is part of the op, not the connection (`scoped_namespace`); one client serves many namespaces.
- Op summaries = kind + path only; payloads never printed or logged.
- Jobs build their own client from env; nothing from the HTTP request reaches the thread (web/jobs.py). One job per kind at a time. The service-lane onboard is not a job (it runs inline in the request), so this line does not describe that path.
- KV mounted with version pinned "2" (plan.py:KV_VERSION).
- root-config writes one optional thing: the scheduled snapshot's policy and JWT role (config/snapshot.py), only when `deployment.openbao.snapshot.enabled` is true. Absent or false, the plan carries nothing for it. WHY: every addition to the install path is off until asked for. A `--teams` run never plans it (that run writes nothing at the root).
CONSUMERS: apply/cli.py main (`scripts/sero plan|apply`), web/routes_admin.py `POST /api/admin/apply/{phase}` (+ eso-install), web/service_lane.py sync implicit onboarding. Inputs from config/ renderers (teams.py, policies.py, auth.py, apps.py, snapshot.py).
API: run_phase, run_eso_install, build_plan, apply_plan, supported_kinds; CLI flags in cli.py:_add_plan_flags.
