# A scheduled copy of OpenBao

OpenBao keeps every secret on its own disk. On the single-node shape that is one
disk and one pod, and nothing else holds a copy. This directory is an optional
piece that takes a raft snapshot every six hours and stores it somewhere else: a
bucket, or a directory mounted into the pod.

It is off by default. Nothing else in this repository applies it, the root
configuration writes nothing for it until the config says so, and an install that
never turns it on is unchanged. It has one required answer: where the copies go.

Restoring a copy, rehearsing a restore, and what else you must keep for a copy to
be any use are in [../../../docs/operating.md](../../../docs/operating.md).

## What is here

- `cronjob.yaml`, `serviceaccount.yaml`, `networkpolicy.yaml`, tied together by
  `kustomization.yaml`: the job, its own identity, and what the job's pod may
  reach.
- `way-in/openbao-from-snapshot.yaml`: the rule that lets the job's pod in to
  OpenBao. Not part of the kustomization, on purpose (step 3).
- `alerts/stale-copy.rules.yaml`: two alert rules that say when the newest copy
  is more than a day old (see "Knowing a copy is stale" in the operating notes).

The job runs `python -m sero.snapshot save` from the Sero image. It asks OpenBao
for a snapshot, opens it and holds every part to the checksums it carries, stores
it, and compares what the store holds with what it sent. Any failure prints one
line that names the side that refused and fails the Job.

The pod holds no OpenBao token and reads no Secret. It signs in as its own
service account, with a token the cluster makes for OpenBao and that lasts ten
minutes, to a role that can read the snapshot path and nothing else. There is
nothing to store, rotate or leak. In particular it does not use the backend's
token: that token is either far more than a snapshot needs or not allowed to
take one.

## Turning it on

Four steps, in this order. Each is safe to run again.

### 1. Somewhere for the copies

**A bucket** (`gs://<bucket>/<prefix>`). Make the bucket, give it a lifecycle
rule that deletes objects after 30 days, and let one identity add objects to it:
the Kubernetes service account `sero/sero-openbao-snapshot`, through the
cluster's workload identity. The right is "create objects" and nothing more
(`roles/storage.objectCreator`), so the job can add a copy and can neither read,
replace nor delete one. The job writes each copy as
`<prefix>/YYYY/MM/DD/sero-openbao-<time>.snap` and only where nothing exists.
Cloud Storage is the one bucket kind today.

**A directory** (`file:///<dir>`). Any volume mounted into the pod, for a cluster
with no bucket. The job keeps the newest `SNAPSHOT_KEEP` files (default 28, a
week of six-hourly copies) and deletes older ones itself. A volume on the same
disk or the same node as OpenBao protects against a mistake, not against losing
the node.

### 2. The sign-in

Add this to the deployment config and run the root configuration again:

```yaml
deployment:
  openbao:
    snapshot:
      enabled: true
```

```
scripts/sero apply --phase root-config --jwt-discovery-url URL --config deployment.yaml
scripts/sero apply --phase root-config --jwt-discovery-url URL --config deployment.yaml --apply
```

The first command is the dry run. With the snapshot on, the plan gains two
writes in the root namespace, both named `sero-openbao-snapshot`:

- a policy: `read` on `sys/storage/raft/snapshot`, nothing else;
- a role on the workload JWT sign-in (`auth/jwt`): the service account
  `system:serviceaccount:sero:sero-openbao-snapshot`, holding a token made for
  the audience `sero-openbao`, gets that policy for ten minutes and no default
  policy.

Root configuration needs a token that may write policies and auth roles, as it
always has. The job never sees that token.

`namespace` and `service_account` under `snapshot` change who the role names, for
an install that does not use the namespace `sero`; change the manifests to match.

To take the sign-in back out, set `enabled: false` and remove the two by hand
(root configuration adds and updates, it does not delete):
`bao policy delete sero-openbao-snapshot` and
`bao delete auth/jwt/role/sero-openbao-snapshot`.

### 3. The schedule

Fill in the two angle-bracketed values in `cronjob.yaml`, or leave the files as
they are and set both from an overlay of your own:

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - <path-or-url-to>/deploy/openbao/snapshot
patches:
  - patch: |
      apiVersion: batch/v1
      kind: CronJob
      metadata:
        name: sero-openbao-snapshot
        namespace: sero
      spec:
        jobTemplate:
          spec:
            template:
              spec:
                containers:
                  - name: snapshot
                    image: <the image and tag the backend runs>
                    env:
                      - name: SNAPSHOT_TO
                        value: gs://<bucket>/<prefix>
```

For a directory, the same patch also mounts the volume:

```yaml
                containers:
                  - name: snapshot
                    env:
                      - name: SNAPSHOT_TO
                        value: file:///snapshots
                    volumeMounts:
                      - name: snapshots
                        mountPath: /snapshots
                volumes:
                  - name: snapshots
                    persistentVolumeClaim:
                      claimName: <your-claim>
```

Then apply it:

```
kubectl apply -k deploy/openbao/snapshot        # or -k <your overlay>
```

That puts three things in the namespace: the service account, the CronJob, and a
network rule for the job's pod. The rule selects only that pod, so it is safe on
any namespace.

**The fourth thing depends on the namespace.** Run:

```
kubectl -n sero get networkpolicy \
  -o custom-columns='NAME:.metadata.name,PODS:.spec.podSelector,TYPES:.spec.policyTypes'
```

- If a rule other than `sero-openbao-from-snapshot` lists `Ingress` and selects
  the OpenBao pod (an empty selector, shown as `map[]`, selects every pod; the
  base's `sero-default-deny` and `sero-openbao` are two such rules), OpenBao is
  already limited and the job needs letting in:

  ```
  kubectl apply -f deploy/openbao/snapshot/way-in/
  ```

- If no rule does, **do not apply it.** A rule that selects a pod shuts out
  everyone it does not list, and this one lists only the job. Alone, it cuts
  OpenBao off from the backend and from the External Secrets Operator. The job
  reaches OpenBao without it on such a namespace.

On a cluster that answers names at a link-local address on the node, not at the
kube-dns pods, the job's own rule already opens that address on port 53; there
is nothing to change. "DNS under the default deny" in
[../../../docs/deployment-order.md](../../../docs/deployment-order.md) says how
to tell.

### 4. Take one now

```
kubectl -n sero create job --from=cronjob/sero-openbao-snapshot sero-openbao-snapshot-first
kubectl -n sero wait --for=condition=complete --timeout=5m job/sero-openbao-snapshot-first
kubectl -n sero logs job/sero-openbao-snapshot-first
```

A clean run prints one line:

```
saved gs://<bucket>/<prefix>/2026/01/31/sero-openbao-20260131T061700Z.snap: 168 KB, raft index 5260000, sha256 0123456789abcdef
```

A failed run prints `no snapshot saved:` and the side that refused:

| The line says | What it means |
| --- | --- |
| `role "sero-openbao-snapshot" could not be found`, or a 403 from the sign-in | Step 2 has not been run against this OpenBao. |
| `invalid subject` or `invalid audience` | The CronJob and the role disagree about the service account or the audience. |
| `OpenBao, asked to sign the pod in ...: no answer` | The pod cannot reach OpenBao: the way-in rule (step 3) or name resolution. |
| `operation unavailable in namespaces` | Something set a namespace on the request. A snapshot is asked for at the root. |
| `the pod's cloud identity: ...` | The service account has no workload identity on this cluster. |
| `the bucket ...: answered 403` | The identity may not add objects to the bucket (step 1). |
| `... answered 412` | A copy with that name is already there. Copies are never written over. |

Delete the one-off job when you have read it:
`kubectl -n sero delete job sero-openbao-snapshot-first`.

## Turning it off

```
kubectl delete -k deploy/openbao/snapshot
kubectl delete -f deploy/openbao/snapshot/way-in/ --ignore-not-found
```

The copies stay where they are, and so do the policy and the role (step 2 says
how to remove them).

## What it does not cover

- **The other half of a copy.** A snapshot is sealed with OpenBao's own key. It
  is no use without the means to unseal, and those are not in it. See "What a
  copy is, and its other half" in the operating notes.
- **OpenBao's audit log.** The audit device writes to a second volume, which is
  not part of a raft snapshot.
- **Buckets other than Cloud Storage.** An S3-compatible target is the obvious
  next one.
