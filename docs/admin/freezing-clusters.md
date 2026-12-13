# Freezing clusters

An administrator can freeze a cluster, for example while its bills are not paid.
Nothing of a frozen cluster runs, and all of its data stays.  This needs a
Magnum with the freeze API (microversion 1.15 of the `fivetime` fork), upstream
Magnum doesn't have it.

| Request | Effect |
| --- | --- |
| `POST /v1/clusters/{id}/actions/freeze`, body `{"reason": "..."}` or `{}` | Freeze |
| `POST /v1/clusters/{id}/actions/unfreeze` | Unfreeze |

Both answer with the status 202, also for a cluster that already is what the
request asks for.  The work goes on in the background:

| `freeze_status` | `status` | |
| --- | --- | --- |
| `FREEZING` | `UPDATE_IN_PROGRESS` | `status_reason` says what it waits for |
| `FROZEN` | `UPDATE_COMPLETE` | |
| `UNFREEZING` | `UPDATE_IN_PROGRESS` | `status_reason` says what it waits for |
| `null` | `UPDATE_IN_PROGRESS`, then `UPDATE_COMPLETE` | Not frozen any more |

An error doesn't end the operation.  It is shown in `status_reason`, and the
driver tries again.  A cluster can be unfrozen while it is being frozen, and the
other way round.

Nodes that are just being created join the cluster before anything is stopped,
since they can't do that later.  The freeze waits up to 15 minutes for them.
Magnum already refuses changes in the meantime.

## What happens to a frozen cluster

- Cluster API is paused for the cluster, so the health checks don't replace the
  nodes that are down.
- The autoscaler is removed.  It comes back with the cluster.
- All servers are stopped, and locked by the administrator, so the owner can't
  start or delete them.
- A [hosted control plane](hosted-control-planes.md) has no pods.
- Volumes, addresses and load balancers stay, and keep using quota.
- The health status is `UNKNOWN`.

The driver looks at frozen clusters regularly, and stops servers that somebody
started.

The owner can read and delete a frozen cluster.  Magnum refuses all other
changes with the status 409, also those of administrators.

## Unfreezing

The driver starts the control plane and the nodes together, and waits until all
nodes are ready.  Only then it resumes Cluster API, since the health checks would
replace every node that isn't back yet.  It doesn't wait longer than
`unfreeze_timeout` in the [`[freeze]` section](../user/configs.md#freeze).  The
health checks then replace the nodes that are still not ready, unless these are
more than 80% of a node group.

The driver reads the state of the nodes from the Kubernetes API of the cluster.
When the Magnum conductor can't connect to it, every unfreeze takes the whole
`unfreeze_timeout`.

Keep the project and the user who created the cluster while it is frozen.
Cluster API needs the application credential of that user to delete the cluster.
