# Hosted control planes

By default, the control plane of a cluster runs on virtual machines in the
project of the user.  The driver can also run it as pods on the management
cluster, with [Kamaji][kamaji].  Users select this with the label
`control_plane_provider=kamaji`, usually in a cluster template.  Their cluster
then only has worker nodes, and starts faster.

The default control plane doesn't change: it has the same `ClusterClass` as
before.  Clusters with a hosted control plane use a second `ClusterClass`, whose
name ends with `-kamaji`.  The driver only creates it when somebody creates such
a cluster, so nothing depends on Kamaji until then.

[kamaji]: https://kamaji.clastix.io

## Requirements

- Kamaji, and its [Cluster API control plane provider][provider] v0.22 or newer,
  on the management cluster.
- A Kamaji `DataStore`.  All the hosted clusters keep their state there, so give
  it fast disks, backups and alerts.  Don't share it with other users of Kamaji.
- Load balancer services on the management cluster.  Every control plane gets one
  address.  The worker nodes and the users connect to it, and so does Magnum.
- Permissions for Magnum on `kamajicontrolplanes` and
  `kamajicontrolplanetemplates` in the API group
  `controlplane.cluster.x-k8s.io`.

Then enable it in the [`[kamaji]` section](../user/configs.md#kamaji) of the
Magnum configuration.  Set `max_kubernetes_version` to the newest version that
the installed Kamaji supports.  Kamaji refuses anything newer.

[provider]: https://github.com/clastix/cluster-api-control-plane-provider-kamaji

## Security

The API servers run in the network of the management cluster, and their users
decide about some of the connections that they open.  For example, the API server
calls the URL of every admission webhook that a user registers.  Use a network
policy for the pods with the label `kamaji.clastix.io/component=deployment` in
the `magnum-system` namespace, which only allows what they need:

- the data store,
- the cluster DNS service,
- the internet, without the networks of the cloud, if the webhooks and the OpenID
  Connect providers of the users are there.

The connections of the API server to nodes, pods and services of the cluster
don't leave from these pods.  They go through the konnectivity tunnel, which the
nodes open.

## Differences for the users

- `master_count` is the number of replicas of the control plane.
  `master_flavor` has no effect.
- The label `master_lb_floating_ip_enabled` has no effect.
- There are no Keystone tokens for the Kubernetes API, because the webhook that
  checks them runs on control plane nodes.  Users get their credentials with
  `openstack coe cluster config`.
- These labels are refused: `api_server_floating_ip`, `audit_log_enabled`,
  `control_plane_availability_zones`, `etcd_volume_size`,
  `keystone_auth_enabled`, `kubelet_serving_cert_verification_enabled`.
- The type of control plane of an existing cluster can't change.
