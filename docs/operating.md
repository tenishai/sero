# Operating

Notes for running a Sero that is already installed. Installing is
[deployment-order.md](deployment-order.md).

## A copy of OpenBao

The optional scheduled snapshot ([../deploy/openbao/snapshot](../deploy/openbao/snapshot/README.md))
stores a raft snapshot of OpenBao every six hours. This section is what a copy
is, how to know one is stale, and how to get the data back.

### What a copy is, and its other half

A raft snapshot is the whole server: every namespace, every secret, every policy
and auth role, as of one moment. It is sealed with OpenBao's own key, the same
way the data on the disk is. So a copy is two halves, and it restores only when
you have both:

1. **The snapshot file**, in the bucket or directory.
2. **The means to unseal it**, which is never in the file:
   - under **auto-unseal**, the cloud KMS key the seal stanza names. The key
     cannot be copied out. It has to still exist, and the restored server's
     identity has to be allowed to use it. Losing or destroying that key makes
     every copy unreadable, for good.
   - under **Shamir**, the unseal keys from the day the server was initialized,
     enough of them to meet the threshold.

Keep the second half outside the blast radius of the first. The identity that
can delete the bucket should not be the one that can destroy the KMS key, and
the unseal keys do not belong in the bucket, in the cluster, or in this
repository. Most clouds delay a key's destruction by days; that delay is the
window to notice, so alert on it if you can.

The recovery keys (auto-unseal) and the initial root token are a third piece.
A restore needs a token that may restore, and when nobody holds one, the
recovery keys are how you make one. They stay where they were put on the day of
`bao operator init`.

Read this the other way round too: someone who can read the bucket but cannot
use the KMS key, or does not hold the unseal keys, has nothing they can open.

### Knowing a copy is stale

A run that cannot take, check or store a snapshot exits non-zero, the Job
fails, and the CronJob's last successful time does not move.

With a metrics stack that scrapes kube-state-metrics, load
[`alerts/stale-copy.rules.yaml`](../deploy/openbao/snapshot/alerts/stale-copy.rules.yaml)
into whatever evaluates your rules. It is a plain Prometheus rule file with two
alerts: the newest clean run is more than a day old, and the job is more than a
day old and has never had a clean run.

Without one, the same fact is one command:

```
kubectl -n sero get cronjob sero-openbao-snapshot \
  -o jsonpath='{.status.lastSuccessfulTime}{"\n"}'
kubectl -n sero logs job/<newest job>       # the one line says what refused
```

An empty answer means no run has succeeded yet.

A copy can also be checked by hand. Download it with your own identity (the
job's identity can add objects and cannot read them), then:

```
python -m sero.snapshot check <file>.snap
```

It prints `whole:`, the size, the raft index and the start of the checksum, or
says what is wrong with the file. `python src/sero/snapshot.py check <file>.snap`
does the same from a checkout with no install.

### Getting it back

Every case needs the `bao` CLI, the snapshot file on the machine or in the pod
where `bao` runs, and a token that may restore: the root token, or one made with
the recovery keys or unseal keys (`bao operator generate-root`). Type the token
at a prompt that does not echo. Do not put it on a command line or in a file.

```
read -rs BAO_TOKEN && export BAO_TOKEN
```

Everything written after the snapshot was taken is undone by a restore: secrets,
policies, roles, and any token issued since. Workloads that signed in after the
snapshot sign in again; nothing has to be done for them.

#### The server is running and something in it was lost or wrongly changed

The same server, the same keys. Proved on OpenBao 2.5.5: a deleted secret came
back and one written after the snapshot was gone.

```
bao operator raft snapshot restore <file>.snap
```

#### The disk is gone: a new server, Shamir

Proved on OpenBao 2.5.5, into a brand new server with its own keys.

1. Install OpenBao again as it was installed before, and run `bao operator init`
   on the empty server. It hands out new unseal keys and a new root token, good
   only until the restore.
2. Unseal with the new keys, then restore with the new root token. Without
   `-force` the server refuses (`could not verify hash file`), because the
   snapshot was sealed under the old server's keys:

   ```
   bao operator raft snapshot restore -force <file>.snap
   ```

3. The server takes the snapshot and seals itself. It is the old server now:
   unseal it with the **old** unseal keys. The old root token and every token
   from before the snapshot work; the new root token and the new unseal keys
   are dead.

#### The disk is gone: a new server, auto-unseal

This is the case most installs are in, and it has **not been run end to end
yet**. The steps follow from how the seal works and from the Shamir run above;
the rehearsal below is how to prove them before the day you need them.

1. Install OpenBao again with the same values and the same seal overlay, so the
   server names the **same KMS key** and runs as an identity allowed to use it
   (step 2a of the single-node path in
   [deployment-order.md](deployment-order.md)).
2. Run `bao operator init` on the empty server. Under auto-unseal it is already
   unsealed and hands out new recovery keys and a new root token, good only
   until the restore.
3. Restore with the new root token:

   ```
   bao operator raft snapshot restore -force <file>.snap
   ```

4. Restart the pod. The data is now the old server's, whose own key is wrapped
   by the same KMS key, so it should come back unsealed with nobody typing
   anything:

   ```
   kubectl -n sero delete pod sero-openbao-0
   kubectl -n sero exec sero-openbao-0 -- bao status
   ```

   `Sealed false` is the proof that the KMS half of the copy was the right one.
   A server that stays sealed here cannot reach or use the key the old server
   used.
5. It is the old server now: the old root token and the old recovery keys
   apply, and the ones from step 2 are dead.

### Rehearsing a restore under auto-unseal

A restore you have never run is a hope. This rehearsal proves both halves of a
copy against a scratch server and leaves the real one alone. Nothing in it
writes to the real OpenBao or reads a token from the cluster.

The scratch server holds every real secret while it exists. Treat it as the
real thing, keep it reachable by nobody, and remove it the same day.

1. **Get the newest copy and check it**, on your own machine, with your own
   identity:

   ```
   python -m sero.snapshot check <file>.snap
   ```

2. **Stand up a scratch server** in a namespace of its own, from the same
   pinned chart, with the same seal overlay as the real one and a different
   release name. One node, a new volume. Never give it the real server's
   volume claim. Its service account needs the same right to use the KMS key
   that the real one has; grant it for the rehearsal and note it for step 7.

   ```
   kubectl create namespace sero-restore-rehearsal
   helm upgrade --install rehearsal-openbao openbao/openbao \
     --version <pinned-chart-version> \
     --namespace sero-restore-rehearsal \
     -f deploy/openbao/values/values-base.yaml \
     -f <your single-node overlay> \
     -f <the rendered seal overlay>
   ```

   Give the namespace a default-deny network rule before the pod starts, with
   egress only for names, the identity address and https (the KMS). Nothing
   needs to reach the scratch server: every command below runs inside its pod.

3. **Initialize it.** It unseals itself through the KMS key and prints
   recovery keys and a root token that are the scratch server's own. They die
   in step 5; until then they are still real credentials to a real server.

   ```
   kubectl -n sero-restore-rehearsal exec -it rehearsal-openbao-0 -- bao operator init
   ```

4. **Restore the copy into it.**

   ```
   kubectl -n sero-restore-rehearsal cp <file>.snap rehearsal-openbao-0:/tmp/restore.snap
   kubectl -n sero-restore-rehearsal exec -it rehearsal-openbao-0 -- sh
   # inside the pod:
   read -rs BAO_TOKEN && export BAO_TOKEN        # the scratch root token from step 3
   bao operator raft snapshot restore -force /tmp/restore.snap
   rm /tmp/restore.snap
   ```

5. **Restart it and read the result.**

   ```
   kubectl -n sero-restore-rehearsal delete pod rehearsal-openbao-0
   kubectl -n sero-restore-rehearsal exec rehearsal-openbao-0 -- bao status
   ```

   The rehearsal passes when both hold:

   - `Initialized true` and `Sealed false` with nobody typing a key: the KMS
     key opened the old server's data.
   - The scratch root token from step 3 is refused
     (`bao token lookup` answers `permission denied`): the data is no longer
     the scratch server's, it is the copy's.

   Do not compare raft indexes: a restore gives the data a new index on the
   server that took it, so the number `check` printed is not the number
   `bao status` shows afterwards.

   To go one step further, sign in the way an operator signs in to the real
   server and read the metadata of one secret you know exists. Do not fetch
   the real root token for this; the two checks above need no token from the
   real server.

6. **Write down what happened**: the date, the copy's name and raft index, how
   long each step took, and anything that did not go as written here. The time
   from "the disk is gone" to "unsealed" is the number worth knowing.

7. **Remove it, the same day.**

   ```
   helm -n sero-restore-rehearsal uninstall rehearsal-openbao
   kubectl delete namespace sero-restore-rehearsal
   ```

   Confirm the volume is gone with the namespace (a retained volume still
   holds every secret), take back the scratch identity's right to use the KMS
   key, and delete the copy from your machine.

If step 5 leaves the server sealed, the copy is not at fault: the scratch
server could not use the key. Check that its seal overlay names the same key
and that its identity has the grant, before trusting the same overlay on the
day it matters.
