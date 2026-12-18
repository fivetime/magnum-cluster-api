# Copyright (c) 2023 VEXXHOST, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

from magnum.i18n import _
from oslo_config import cfg

auto_healing_group = cfg.OptGroup(name="auto_healing", title="Options for auto healing")

auto_scaling_group = cfg.OptGroup(name="auto_scaling", title="Options for auto scaling")

capi_client_group = cfg.OptGroup(
    name="capi_client", title="Options for the Cluster API client"
)

freeze_group = cfg.OptGroup(name="freeze", title="Options for freezing clusters")

kamaji_group = cfg.OptGroup(
    name="kamaji", title="Options for control planes that Kamaji hosts"
)

manila_client_group = cfg.OptGroup(
    name="manila_client", title="Options for the Manila client"
)

manila_csi_group = cfg.OptGroup(
    name="manila_csi", title="Options for the Manila CSI driver of the clusters"
)

proxy_group = cfg.OptGroup(name="proxy", title="Options for Cluster API proxy")


auto_healing_opts = [
    cfg.StrOpt(
        "evacuation_metadata_key",
        default="HA_Enabled",
        help=_(
            "Nova metadata key that is set to True on the servers of the node "
            "groups without auto healing, so that Masakari evacuates them when "
            "their host fails. It must be the ha_enabled_instance_metadata_key "
            "of Masakari. The servers that Cluster API replaces never get it, "
            "as both would recover the same server. Nothing is set when empty."
        ),
    ),
]

auto_scaling_opts = [
    cfg.StrOpt(
        "image_repository",
        default="registry.k8s.io/autoscaling",
        help="Image repository for the cluster auto-scaler.",
    )
]


capi_client_opts = [
    cfg.StrOpt(
        "endpoint_type",
        default="publicURL",
        help=_(
            "Type of endpoint in Identity service catalog to use "
            "for communication with the OpenStack service."
        ),
    ),
]


freeze_opts = [
    cfg.IntOpt(
        "unfreeze_timeout",
        default=1200,
        min=0,
        help=_(
            "Seconds to wait for the nodes of a cluster that is unfrozen. After "
            "that, Cluster API takes over again and replaces the nodes that are "
            "still not ready."
        ),
    ),
]


kamaji_opts = [
    cfg.BoolOpt(
        "enabled",
        default=False,
        help=_(
            "Allow clusters with the label control_plane_provider=kamaji, whose "
            "control plane runs as pods on the management cluster. Requires Kamaji "
            "and its Cluster API control plane provider there."
        ),
    ),
    cfg.StrOpt(
        "max_kubernetes_version",
        help=_(
            "Newest Kubernetes minor version that the installed Kamaji supports, "
            "such as v1.36. Clusters that ask for a newer one are refused, instead "
            "of never becoming ready. No limit when unset."
        ),
    ),
    cfg.StrOpt(
        "datastore",
        default="default",
        help=_("Kamaji DataStore that holds the state of the clusters."),
    ),
    cfg.DictOpt(
        "service_labels",
        default={},
        help=_("Labels of the load balancer service of each control plane."),
    ),
    cfg.DictOpt(
        "service_annotations",
        default={},
        help=_("Annotations of the load balancer service of each control plane."),
    ),
    cfg.DictOpt(
        "node_selector",
        default={},
        help=_("Nodes of the management cluster that run the control planes."),
    ),
    cfg.DictOpt(
        "api_server_requests",
        default={"cpu": "100m", "memory": "512Mi"},
        help=_("Resource requests of each kube-apiserver."),
    ),
    cfg.DictOpt(
        "api_server_limits",
        default={"cpu": "2", "memory": "2Gi"},
        help=_("Resource limits of each kube-apiserver."),
    ),
    cfg.DictOpt(
        "controller_manager_requests",
        default={"cpu": "50m", "memory": "128Mi"},
        help=_("Resource requests of each kube-controller-manager."),
    ),
    cfg.DictOpt(
        "controller_manager_limits",
        default={"cpu": "1", "memory": "1Gi"},
        help=_("Resource limits of each kube-controller-manager."),
    ),
    cfg.DictOpt(
        "scheduler_requests",
        default={"cpu": "20m", "memory": "64Mi"},
        help=_("Resource requests of each kube-scheduler."),
    ),
    cfg.DictOpt(
        "scheduler_limits",
        default={"cpu": "500m", "memory": "512Mi"},
        help=_("Resource limits of each kube-scheduler."),
    ),
    cfg.BoolOpt(
        "scale_with_master_flavor",
        default=False,
        help=_(
            "Give bigger control planes to the clusters with a bigger master flavor. "
            "The limits of kube-apiserver are the VCPUs and the memory of the flavor, "
            "and the other requests and limits grow by the same factor. The resources "
            "in this section are the minimum. By default, they apply to every cluster."
        ),
    ),
]


manila_client_opts = [
    cfg.StrOpt(
        "region_name",
        help=_(
            "Region in Identity service catalog to use for "
            "communication with the OpenStack service."
        ),
    ),
    cfg.StrOpt(
        "endpoint_type",
        default="publicURL",
        help=_(
            "Type of endpoint in Identity service catalog to use "
            "for communication with the OpenStack service."
        ),
    ),
    cfg.StrOpt(
        "api_version",
        default="3",
        help=_("Version of Manila API to use in manilaclient."),
    ),
]


manila_csi_opts = [
    cfg.ListOpt(
        "client_certificate_share_types",
        default=[],
        help=_(
            "NFS share types whose back end admits clients by TLS client "
            "certificate. If set, clusters get a storage class for these share "
            "types only, named share-<type>-cert, and every node gets a "
            "certificate for the project of the cluster from Manila. Requires "
            "Manila API 2.100 and nodes with Linux 6.5 or later."
        ),
    ),
    cfg.StrOpt(
        "client_certificate_image_repository",
        default="ghcr.io/fivetime",
        help=_(
            "Repository of the manila-csi-plugin and nfs-tlshd images that "
            "support client certificates. Used if client_certificate_share_types "
            "is set."
        ),
    ),
    cfg.StrOpt(
        "client_certificate_image_tag",
        default="v1.37.0-fivetime.3",
        help=_(
            "Tag of the manila-csi-plugin and nfs-tlshd images that support "
            "client certificates. Used instead of the label "
            "manila_csi_plugin_tag if client_certificate_share_types is set."
        ),
    ),
]


proxy_opts = [
    cfg.StrOpt(
        "haproxy_pid_path",
        default="/var/run/haproxy.pid",
        help=_("Path to HAProxy PID file."),
    ),
]


common_security_opts = [
    cfg.StrOpt("ca_file", help=_("Optional CA cert file to use in SSL connections.")),
    cfg.StrOpt("cert_file", help=_("Optional PEM-formatted certificate chain file.")),
    cfg.StrOpt(
        "key_file",
        help=_("Optional PEM-formatted file that contains the private key."),
    ),
    cfg.BoolOpt(
        "insecure",
        default=False,
        help=_("If set, then the server's certificate will not be verified."),
    ),
]

ALL_GROUPS = [
    auto_healing_group,
    auto_scaling_group,
    capi_client_group,
    freeze_group,
    kamaji_group,
    manila_client_group,
    manila_csi_group,
    proxy_group,
]

ALL_OPTS = [
    (auto_healing_group, auto_healing_opts),
    (auto_scaling_group, auto_scaling_opts),
    (capi_client_group, capi_client_opts),
    (capi_client_group, common_security_opts),
    (freeze_group, freeze_opts),
    (kamaji_group, kamaji_opts),
    (manila_client_group, manila_client_opts),
    (manila_client_group, common_security_opts),
    (manila_csi_group, manila_csi_opts),
    (proxy_group, proxy_opts),
]


CONF = cfg.CONF

for group in ALL_GROUPS:
    CONF.register_group(group)

for group, opts in ALL_OPTS:
    CONF.register_opts(opts, group=group)


def list_opts():
    return ALL_OPTS
