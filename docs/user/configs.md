# Configuration Options

The Cluster API driver for Magnum extends magnum configuration by adding these
driver-specific configuration options.

## auto_healing
Options under this group are used for the node groups without auto healing.

`evacuation_metadata_key`

:   Nova metadata key that is set to `True` on the servers of the node groups with
    the label `auto_healing_enabled=false`, so that Masakari evacuates them when
    their host fails. It must be the `ha_enabled_instance_metadata_key` of Masakari.
    Nothing is set when empty.
    **Type**: `string`
    **Default value**: `HA_Enabled`

## auto_scaling
Options under this group are used for auto scaling.

`image_repository`

:   Image repository for the cluster auto-scaler.
    **Type**: `string`
    **Default value**: `registry.k8s.io/autoscaling`

`v1_22_image`

:   Image for the cluster auto-scaler for Kubernetes v1.22.
    **Type**: `string`
    **Default value**: `$image_repository/cluster-autoscaler:v1.22.3`

`v1_23_image`

:   Image for the cluster auto-scaler for Kubernetes v1.23.
    **Type**: `string`
    **Default value**: `$image_repository/cluster-autoscaler:v1.23.1`

`v1_24_image`

:   Image for the cluster auto-scaler for Kubernetes v1.24.
    **Type**: `string`
    **Default value**: `$image_repository/cluster-autoscaler:v1.24.2`

`v1_25_image`

:   Image for the cluster auto-scaler for Kubernetes v1.25.
    **Type**: `string`
    **Default value**: `$image_repository/cluster-autoscaler:v1.25.2`

`v1_26_image`

:   Image for the cluster auto-scaler for Kubernetes v1.26.
    **Type**: `string`
    **Default value**: `$image_repository/cluster-autoscaler:v1.26.3`

`v1_27_image`

:   Image for the cluster auto-scaler for Kubernetes v1.27.
    **Type**: `string`
    **Default value**: `$image_repository/cluster-autoscaler:v1.27.2`

## freeze
Options under this group are used for frozen clusters, see
[Freezing clusters](../admin/freezing-clusters.md).

`unfreeze_timeout`

:   Seconds to wait for the nodes of a cluster that is unfrozen. After that, Cluster API
    takes over again and replaces the nodes that are still not ready.
    **Type**: `integer`
    **Default value**: `1200`

## kamaji
Options under this group are used for control planes that Kamaji hosts, see
[Hosted control planes](../admin/hosted-control-planes.md).

`enabled`

:   Allow clusters with the label `control_plane_provider=kamaji`.
    **Type**: `boolean`
    **Default value**: `False`

`max_kubernetes_version`

:   Newest Kubernetes minor version that the installed Kamaji supports, such as
    `v1.36`. Clusters that ask for a newer one are refused. No limit when unset.
    **Type**: `string`

`datastore`

:   Kamaji DataStore that holds the state of the clusters.
    **Type**: `string`
    **Default value**: `default`

`service_labels`

:   Labels of the load balancer service of each control plane.
    **Type**: `dict`

`service_annotations`

:   Annotations of the load balancer service of each control plane.
    **Type**: `dict`

`node_selector`

:   Nodes of the management cluster that run the control planes.
    **Type**: `dict`

`api_server_requests`

:   Resource requests of each kube-apiserver.
    **Type**: `dict`
    **Default value**: `cpu:100m,memory:512Mi`

`api_server_limits`

:   Resource limits of each kube-apiserver.
    **Type**: `dict`
    **Default value**: `cpu:2,memory:2Gi`

`controller_manager_requests`

:   Resource requests of each kube-controller-manager.
    **Type**: `dict`
    **Default value**: `cpu:50m,memory:128Mi`

`controller_manager_limits`

:   Resource limits of each kube-controller-manager.
    **Type**: `dict`
    **Default value**: `cpu:1,memory:1Gi`

`scheduler_requests`

:   Resource requests of each kube-scheduler.
    **Type**: `dict`
    **Default value**: `cpu:20m,memory:64Mi`

`scheduler_limits`

:   Resource limits of each kube-scheduler.
    **Type**: `dict`
    **Default value**: `cpu:500m,memory:512Mi`

`scale_with_master_flavor`

:   Give bigger control planes to the clusters with a bigger master flavor. The
    limits of kube-apiserver are the VCPUs and the memory of the flavor, and the
    other requests and limits grow by the same factor. The resources in this
    section are the minimum. By default, they apply to every cluster.
    **Type**: `boolean`
    **Default value**: `False`

## manila_client
Options under this group are used for configuring Manila client.

`region_name`

:   Region in Identity service catalog to use for communication with the OpenStack service.
    **Type**: `string`

`endpoint_type`

:   Type of endpoint in Identity service catalog to use for communication with the OpenStack service.
    **Type**: `string`
    **Default value**: `publicURL`

`api_version`

:   Version of Manila API to use in manilaclient.
    **Type**: `string`
    **Default value**: `3`

`ca_file`

:   Optional CA cert file to use in SSL connections.
    **Type**: `string`

`cert_file`

:   Optional PEM-formatted certificate chain file.
    **Type**: `string`

`key_file`

:   Optional PEM-formatted file that contains the private key.
    **Type**: `string`

`insecure`

:   If set, then the server's certificate will not be verified.
    **Type**: `boolean`
    **Default value**: `False`

## capi_client
Options under this group are used for configuring Openstack authentication for CAPO.

`endpoint_type`

:   Type of endpoint in Identity service catalog to use for communication with the OpenStack service.
    **Type**: `string`
    **Default value**: `publicURL`

`ca_file`

:   Optional CA cert file to use in SSL connections.
    **Type**: `string`

`insecure`

:   If set, then the server's certificate will not be verified.
    **Type**: `boolean`
    **Default value**: `False`
