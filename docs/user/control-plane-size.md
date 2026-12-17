# Size of the control plane

A bigger cluster needs a bigger control plane.  Adding control plane nodes
doesn't help much, because each of them keeps the whole state of the cluster.
Give them a flavor with more CPU and memory instead.

This needs a Magnum release with the microversion 1.16 of the API.  Resize the
node group `default-master` with its current number of nodes and the new flavor:

```bash
curl -X POST "$MAGNUM_URL/v1/clusters/$CLUSTER/actions/resize" \
  -H "X-Auth-Token: $TOKEN" \
  -H "Content-Type: application/json" \
  -H "OpenStack-API-Version: container-infra 1.16" \
  -d '{"nodegroup": "default-master", "node_count": 3, "flavor_id": "m1.xlarge"}'
```

The status of the cluster is `UPDATE_IN_PROGRESS` until all the nodes have the
new flavor.

## What happens

Cluster API replaces the control plane nodes one after the other.  It creates a
node with the new flavor, waits until it has joined the cluster, and then removes
an old one.  The Kubernetes version, the worker nodes and the applications don't
change.

- The API server stays available behind its load balancer.  Connections to a node
  that is removed are closed, so clients like `kubectl get --watch` have to
  connect again.
- The project needs quota for one more control plane node during that time.
- Everything that somebody changed by hand on the old nodes is lost.

The same request with the old flavor goes back, also while the update can't finish
because there is no host for the new flavor.  It replaces the nodes again.  Smaller flavors are possible
too, from 2 VCPUs and 1700 MB of memory on.

## Limits

- The cluster needs a load balancer for the API server (`master_lb_enabled`).
  Without it, the address of the API server belongs to a node.
- The flavor has to be for the same CPU architecture.
- The flavor of worker nodes can't change.  Create another node group with the
  new flavor, move the applications there and delete the old node group.
- With a [hosted control plane](../admin/hosted-control-planes.md) there are no
  nodes, and its pods get more resources.  This only works if the operator has
  turned it on.
