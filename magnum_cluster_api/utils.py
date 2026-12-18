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

from __future__ import annotations

import decimal
import json
import math
import re
import string
import sys
import textwrap
import time
import typing

import pykube  # type: ignore
import semver
import shortuuid
import yaml
from magnum import objects as magnum_objects  # type: ignore
from magnum.api import attr_validator  # type: ignore
from magnum.common import context, exception, neutron, octavia  # type: ignore
from magnum.common import utils as magnum_utils
from openstack.compute.v2 import flavor as sdk_flavor  # type: ignore
from openstack.load_balancer.v2 import (
    load_balancer as sdk_load_balancer,  # type: ignore
)
from oslo_config import cfg  # type: ignore
from oslo_log import log as logging  # type: ignore
from oslo_serialization import base64  # type: ignore
from oslo_utils import strutils, uuidutils  # type: ignore
from tenacity import retry, retry_if_exception_type

from magnum_cluster_api import clients
from magnum_cluster_api import exceptions as mcapi_exceptions
from magnum_cluster_api import image_utils, images, objects
from magnum_cluster_api.cache import ServerGroupCache

AVAILABLE_OPERATING_SYSTEMS = ["ubuntu", "debian", "flatcar", "rockylinux", "almalinux"]
DEFAULT_SERVER_GROUP_POLICIES = ["soft-anti-affinity"]
AVAILABLE_SERVER_GROUP_POLICIES = [
    "affinity",
    "anti-affinity",
    "soft-affinity",
    "soft-anti-affinity",
]
QUANTITY_SUFFIXES = {
    "m": decimal.Decimal("0.001"),
    "": 1,
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "T": 10**12,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
    "Ti": 2**40,
}

# What kubeadm asks for, it refuses to start a control plane node with less.
CONTROL_PLANE_MIN_VCPUS = 2
CONTROL_PLANE_MIN_RAM = 1700

CONF = cfg.CONF
LOG = logging.getLogger(__name__)


g_server_group_cache = ServerGroupCache()


_T = typing.TypeVar("_T")


def concurrency_mode_threading() -> bool:
    """Return True when Magnum runs on native threads instead of eventlet.

    Magnum 2026.1 and older monkey-patch their services with eventlet, while
    2026.2 dropped eventlet and runs on native threads. This driver supports
    both, and it does not own the patching, so it reads eventlet's patcher
    state. If eventlet was never imported, nothing has been patched, and
    eventlet is not imported here either.
    """
    patcher = sys.modules.get("eventlet.patcher")
    return patcher is None or not patcher.is_monkey_patched("thread")


def tpool_wrap(obj: _T) -> _T:
    """Keep blocking calls on obj from stalling the conductor.

    Under eventlet, a blocking call made on the hub stops every green thread,
    so obj is wrapped in tpool.Proxy and its methods run on eventlet's native
    thread pool. On native threads obj is returned unchanged: tpool delivers
    results through the hub of the thread that first used the pool, so a call
    from any other native thread would never return. This matches
    nova.utils.tpool_wrap and cinder.utils.tpool_wrap.
    """
    if concurrency_mode_threading():
        return obj

    from eventlet import tpool  # type: ignore

    return typing.cast(_T, tpool.Proxy(obj))


def get_cluster_api_cloud_config_secret_name(cluster: magnum_objects.Cluster) -> str:
    return f"{cluster.stack_id}-cloud-config"


def get_or_generate_cluster_api_cloud_config_secret_name(
    api: pykube.HTTPClient, cluster: magnum_objects.Cluster
) -> str:
    return f"{get_or_generate_cluster_api_name(api, cluster)}-cloud-config"


def get_or_generate_cluster_api_name(
    api: pykube.HTTPClient, cluster: magnum_objects.Cluster
) -> str:
    if cluster.stack_id is None:
        cluster.stack_id = generate_cluster_api_name(api)
        cluster.save()
    return cluster.stack_id


@retry(retry=retry_if_exception_type(exception.Conflict))
def generate_cluster_api_name(
    api: pykube.HTTPClient,
) -> str:
    alphabet = string.ascii_lowercase + string.digits
    su = shortuuid.ShortUUID(alphabet=alphabet)

    name = "kube-%s" % (su.random(length=5))
    if cluster_exists(api, name):
        raise exception.Conflict("Generated name already exists")
    return name


def cluster_exists(api: pykube.HTTPClient, name: str) -> bool:
    try:
        objects.Cluster.objects(api, namespace="magnum-system").get(name=name)
        return True
    except pykube.exceptions.ObjectDoesNotExist:
        return False


def get_capi_client_ca_cert() -> str:
    ca_file = CONF.capi_client.ca_file

    if ca_file:
        with open(ca_file) as fd:
            return fd.read()
    else:
        return ""


def generate_cloud_controller_manager_config(
    ctx: context.RequestContext,
    api: pykube.HTTPClient,
    cluster: magnum_objects.Cluster,
) -> str:
    """
    Generate coniguration for openstack-cloud-controller-manager if it does
    already exist.
    """

    osc = clients.get_openstack_api(ctx)
    data = pykube.Secret.objects(api, namespace="magnum-system").get_by_name(
        get_cluster_api_cloud_config_secret_name(cluster)
    )
    clouds_yaml = base64.decode_as_text(data.obj["data"]["clouds.yaml"])
    cloud_config = yaml.safe_load(clouds_yaml)

    octavia_provider = cluster.labels.get("octavia_provider", "amphorav2")
    octavia_lb_algorithm = cluster.labels.get("octavia_lb_algorithm")
    octavia_lb_healthcheck = cluster.labels.get("octavia_lb_healthcheck", True)

    if octavia_provider in ("amphora", "amphorav2") and octavia_lb_algorithm is None:
        octavia_lb_algorithm = "ROUND_ROBIN"
    elif octavia_provider == "ovn" and octavia_lb_algorithm is None:
        octavia_lb_algorithm = "SOURCE_IP_PORT"
    elif octavia_provider == "ovn" and octavia_lb_algorithm != "SOURCE_IP_PORT":
        raise mcapi_exceptions.InvalidOctaviaLoadBalancerAlgorithm(
            octavia_lb_algorithm=octavia_lb_algorithm
        )

    return textwrap.dedent(
        f"""\
        [Global]
        auth-url={osc.url_for(service_type="identity", interface="public")}
        region={cloud_config["clouds"]["default"]["region_name"]}
        application-credential-id={cloud_config["clouds"]["default"]["auth"]["application_credential_id"]}
        application-credential-secret={cloud_config["clouds"]["default"]["auth"]["application_credential_secret"]}
        tls-insecure={"false" if CONF.drivers.verify_ca else "true"}
        {"ca-file=/etc/config/ca.crt" if magnum_utils.get_openstack_ca() else ""}
        [LoadBalancer]
        lb-provider={octavia_provider}
        lb-method={octavia_lb_algorithm}
        create-monitor={octavia_lb_healthcheck}
        """
    )


def generate_manila_csi_cloud_config(
    ctx: context.RequestContext,
    api: pykube.HTTPClient,
    cluster: magnum_objects.Cluster,
) -> dict[str, str]:
    """
    Generate coniguration of Openstack authentication  for manila csi
    """
    osc = clients.get_openstack_api(ctx)
    data = pykube.Secret.objects(api, namespace="magnum-system").get_by_name(
        get_cluster_api_cloud_config_secret_name(cluster)
    )
    clouds_yaml = base64.decode_as_text(data.obj["data"]["clouds.yaml"])
    cloud_config = yaml.safe_load(clouds_yaml)

    config = {
        "os-authURL": osc.url_for(service_type="identity", interface="public"),
        "os-region": cloud_config["clouds"]["default"]["region_name"],
        "os-applicationCredentialID": cloud_config["clouds"]["default"]["auth"][
            "application_credential_id"
        ],
        "os-applicationCredentialSecret": cloud_config["clouds"]["default"]["auth"][
            "application_credential_secret"
        ],
        "os-TLSInsecure": (
            ("false" if CONF.drivers.verify_ca else "true")
            if cloud_config["clouds"]["default"]["verify"]
            else "true"
        ),
    }

    if magnum_utils.get_openstack_ca():
        config["os-certAuthorityPath"] = "/etc/config/ca.crt"

    return config


def get_kube_tag(cluster: magnum_objects.Cluster) -> str:
    return cluster.labels.get("kube_tag", "v1.25.3")


def image_has_kubernetes(image) -> bool:
    """Whether this image already carries the Kubernetes node stack.

    The node images built by openstack-magnum-images record the version they
    were built with as the Glance property ``k8s_version``; a plain
    distribution image - which is the only kind that exists for bare metal -
    has no such property. So the image's own record answers the question, and
    nothing has to be configured for the common case to stay correct.

    Unknown Glance properties reach us either as attributes on the SDK Image or
    inside its ``properties`` dict, depending on the SDK version, so look in
    both rather than depending on which.
    """
    if image is None:
        return True

    value = image.get("k8s_version")
    if not value:
        value = (image.get("properties") or {}).get("k8s_version")

    return bool(value)


def get_node_bootstrap(
    cluster: magnum_objects.Cluster,
    image,
    labels: dict | None = None,
) -> dict:
    """Build the ``nodeBootstrap`` ClusterClass variable.

    ``labels`` is the node group's labels where there is a node group, and the
    cluster's otherwise, so a single node group can be forced either way
    without changing the rest of the cluster.

    The default is taken from the image, and every way of not knowing resolves
    to disabled - which is the behaviour that existed before this variable did.
    """
    if labels is None:
        labels = cluster.labels

    override = labels.get("node_bootstrap")
    if override is not None:
        enabled = strutils.bool_from_string(override, strict=False)
    else:
        enabled = not image_has_kubernetes(image)

    return {
        "enabled": enabled,
        # The script installs this exact version; the leading "v" that
        # kube_tag carries is not part of the dl.k8s.io path.
        "kubernetesVersion": get_kube_tag(cluster).lstrip("v"),
        "mirror": labels.get(
            "node_bootstrap_mirror",
            cluster.labels.get("node_bootstrap_mirror", ""),
        ),
    }


def get_server_metadata(
    cluster: magnum_objects.Cluster,
    role: str,
    node_group_name: str,
    labels: dict | None,
    evacuate: bool = False,
) -> list[dict]:
    """Build the Nova metadata of the servers of a node group.

    The ``server_metadata`` label, a JSON object of strings, is passed through.
    The ``magnum_`` keys say which cluster and node group a server belongs to,
    so the label cannot set them.

    With ``evacuate``, the servers also ask Masakari to move them off a host
    that fails.  This is for the servers that Cluster API does not replace:
    one that both recover would be evacuated while it is being deleted, so the
    label cannot ask for it either.
    """
    metadata = validate_server_metadata(labels)

    evacuation_key = CONF.auto_healing.evacuation_metadata_key
    if evacuation_key:
        metadata.pop(evacuation_key, None)
        if evacuate:
            metadata[evacuation_key] = "True"

    metadata.update(
        {
            "magnum_cluster_uuid": cluster.uuid,
            "magnum_nodegroup": node_group_name,
            "magnum_role": role,
        }
    )

    # Sorted, so that the same metadata never rolls the machines.
    return [{"key": key, "value": metadata[key]} for key in sorted(metadata)]


def get_auto_scaling_enabled(cluster: magnum_objects.Cluster) -> bool:
    return get_cluster_label_as_bool(cluster, "auto_scaling_enabled", False)


def get_node_group_auto_scaling_enabled(
    cluster: magnum_objects.Cluster, node_group: magnum_objects.NodeGroup
) -> bool:
    """
    Tell if the autoscaler manages the size of a node group.

    The label of the node group wins over the one of the cluster, so a cluster can
    mix node groups of a fixed size with node groups that scale.
    """
    if node_group.role == "master":
        return False
    if "auto_scaling_enabled" in (node_group.labels or {}):
        return get_node_group_label_as_bool(node_group, "auto_scaling_enabled", False)
    return get_auto_scaling_enabled(cluster)


def has_auto_scaling_node_group(
    cluster: magnum_objects.Cluster, ignore: typing.Optional[str] = None
) -> bool:
    """
    Tell if the cluster needs an autoscaler.

    Node groups that are going away, and the one with the UUID `ignore`, do not count.
    """
    return any(
        get_node_group_auto_scaling_enabled(cluster, node_group)
        for node_group in cluster.nodegroups
        if node_group.uuid != ignore
        and not (node_group.status or "").startswith("DELETE_")
    )


def get_auto_healing_enabled(cluster: magnum_objects.Cluster) -> bool:
    return get_cluster_label_as_bool(cluster, "auto_healing_enabled", True)


def get_node_group_auto_healing_enabled(
    cluster: magnum_objects.Cluster, node_group: magnum_objects.NodeGroup
) -> bool:
    """
    Tell if Cluster API replaces the nodes of a node group that stay not ready.

    The label of the node group wins over the one of the cluster, so a cluster can
    keep the nodes of one node group, such as those with local data, and still heal
    the others.
    """
    if "auto_healing_enabled" in (node_group.labels or {}):
        return get_node_group_label_as_bool(node_group, "auto_healing_enabled", True)
    return get_auto_healing_enabled(cluster)


def get_cluster_container_infra_prefix(cluster: magnum_objects.Cluster) -> str:
    return cluster.labels.get("container_infra_prefix", "")


def get_control_plane_provider(labels: dict | None) -> str:
    """Get what runs the control plane, ``kubeadm`` unless a label says otherwise."""
    return (labels or {}).get("control_plane_provider", "kubeadm")


def is_control_plane_hosted(cluster: magnum_objects.Cluster) -> bool:
    """Whether the control plane runs on the management cluster, without nodes."""
    return get_control_plane_provider(cluster.labels) == "kamaji"


def is_frozen(cluster: magnum_objects.Cluster) -> bool:
    """Whether the cluster is frozen, or about to be frozen or unfrozen."""
    # NOTE: Only Magnum releases with the freeze API have this field. The
    #       deletion of a frozen cluster is like any other.
    return bool(getattr(cluster, "freeze", None)) and not cluster.status.startswith(
        "DELETE"
    )


def get_keystone_auth_enabled(cluster: magnum_objects.Cluster) -> bool:
    """
    Whether the API server accepts Keystone tokens.

    The webhook that checks them runs on the control plane nodes, so there is
    none for a hosted control plane.
    """
    return not is_control_plane_hosted(cluster) and get_cluster_label_as_bool(
        cluster, "keystone_auth_enabled", True
    )


def parse_quantity(quantity: str) -> decimal.Decimal:
    """Parse a Kubernetes quantity, such as ``100m`` or ``512Mi``."""
    match = re.fullmatch(r"([0-9.]+)([A-Za-z]*)", quantity.strip())
    if not match or match[2] not in QUANTITY_SUFFIXES:
        raise ValueError(f"Invalid quantity: {quantity}")
    return decimal.Decimal(match[1]) * QUANTITY_SUFFIXES[match[2]]


def format_quantity(resource: str, value: decimal.Decimal) -> str:
    """
    Format CPU or memory in the canonical form of Kubernetes, rounded up.

    The Kamaji control plane provider writes quantities back in that form. With any
    other, it and the topology controller would overwrite each other forever.
    """
    if resource == "cpu":
        cpu = math.ceil(value * 1000)
        return f"{cpu}m" if cpu % 1000 else str(cpu // 1000)

    memory = math.ceil(value / 2**20)
    suffixes = ["Mi", "Gi", "Ti"]
    while memory % 1024 == 0 and len(suffixes) > 1:
        memory //= 1024
        suffixes.pop(0)
    return f"{memory}{suffixes[0]}"


def get_hosted_control_plane_config(flavor: sdk_flavor.Flavor | None = None) -> dict:
    """
    Get the value of the ``hostedControlPlane`` variable of the ClusterClass.

    :param flavor: The master flavor of the cluster.
    """
    factors = {}
    if CONF.kamaji.scale_with_master_flavor and flavor is not None:
        limits = CONF.kamaji.api_server_limits
        for resource, size in (("cpu", flavor.vcpus), ("memory", flavor.ram * 2**20)):
            # NOTE: Without a limit, the API server can already take what it needs.
            if resource in limits:
                factors[resource] = max(size / parse_quantity(limits[resource]), 1)

    def scale(resource: str, quantity: str) -> str:
        if factors.get(resource, 1) == 1:
            return quantity
        return format_quantity(resource, parse_quantity(quantity) * factors[resource])

    def resources(component: str) -> dict:
        # Without empty maps, see the patches of the ClusterClass.
        return {
            kind: {
                resource: scale(resource, quantity)
                for resource, quantity in CONF.kamaji[f"{component}_{kind}"].items()
            }
            for kind in ("requests", "limits")
            if CONF.kamaji[f"{component}_{kind}"]
        }

    return {
        "dataStoreName": CONF.kamaji.datastore,
        "serviceLabels": dict(CONF.kamaji.service_labels),
        "serviceAnnotations": dict(CONF.kamaji.service_annotations),
        "nodeSelector": dict(CONF.kamaji.node_selector),
        "apiServerResources": resources("api_server"),
        "controllerManagerResources": resources("controller_manager"),
        "schedulerResources": resources("scheduler"),
    }


def get_cluster_floating_ip_disabled(cluster: magnum_objects.Cluster) -> bool:
    # A hosted control plane has no port in the network of the cluster.
    return is_control_plane_hosted(cluster) or not get_cluster_label_as_bool(
        cluster, "master_lb_floating_ip_enabled", True
    )


def generate_containerd_config(
    cluster: magnum_objects.Cluster,
):
    image_repository = get_cluster_container_infra_prefix(cluster)
    sandbox_image = image_utils.get_image(images.PAUSE, image_repository)

    return textwrap.dedent(
        """\
        # Use config version 2 to enable new configuration fields.
        # Config file is parsed as version 1 by default.
        version = 2

        imports = ["/etc/containerd/conf.d/*.toml"]

        [plugins]
        [plugins."io.containerd.grpc.v1.cri"]
            sandbox_image = "{sandbox_image}"
        [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc]
            runtime_type = "io.containerd.runc.v2"
        [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc.options]
            SystemdCgroup = true
        """
    ).format(sandbox_image=sandbox_image)


def generate_systemd_proxy_config(cluster: magnum_objects.Cluster):
    if (
        cluster.cluster_template.http_proxy is not None
        or cluster.cluster_template.https_proxy is not None
    ):
        return textwrap.dedent(
            """\
            [Service]
            Environment="http_proxy={http_proxy}"
            Environment="HTTP_PROXY={http_proxy}"
            Environment="https_proxy={https_proxy}"
            Environment="HTTPS_PROXY={https_proxy}"
            Environment="no_proxy={no_proxy}"
            Environment="NO_PROXY={no_proxy}"
            """
        ).format(
            http_proxy=cluster.cluster_template.http_proxy,
            https_proxy=cluster.cluster_template.https_proxy,
            no_proxy=cluster.cluster_template.no_proxy,
        )
    else:
        return ""


def generate_apt_proxy_config(cluster: magnum_objects.Cluster):
    if (
        cluster.cluster_template.http_proxy is not None
        or cluster.cluster_template.https_proxy is not None
    ):
        return textwrap.dedent(
            """\
            Acquire::http::Proxy "{http_proxy}";
            Acquire::https::Proxy "{https_proxy}";
            """
        ).format(
            http_proxy=cluster.cluster_template.http_proxy,
            https_proxy=cluster.cluster_template.https_proxy,
        )
    else:
        return ""


def get_node_group_max_node_count(
    node_group: magnum_objects.NodeGroup,
) -> int:
    if node_group.max_node_count is None:
        return get_node_group_label_as_int(
            node_group,
            "max_node_count",
            node_group.min_node_count + 1,
        )
    return node_group.max_node_count


def get_node_group_label_as_bool(
    node_group: magnum_objects.NodeGroup,
    key: str,
    default: bool,
) -> bool:
    value = node_group.labels.get(key, default)
    return strutils.bool_from_string(value, strict=True)


def get_node_group_label_as_int(
    node_group: magnum_objects.NodeGroup,
    key: str,
    default: int,
) -> int:
    value = node_group.labels.get(key, str(default))
    return strutils.validate_integer(value, key)


def get_cluster_label_as_int(
    cluster: magnum_objects.Cluster, key: str, default: int
) -> int:
    value = cluster.labels.get(key, default)
    return strutils.validate_integer(value, key)


def get_cluster_label_as_bool(
    cluster: magnum_objects.Cluster, key: str, default: bool
) -> bool:
    value = cluster.labels.get(key, default)
    return strutils.bool_from_string(value, strict=True)


def delete_loadbalancers(ctx, cluster):
    # NOTE(mnaser): This code is duplicated from magnum.common.octavia
    #               since the original code is very Heat-specific.
    pattern = r"Kubernetes .+ from cluster %s" % cluster.uuid

    admin_ctx = context.get_admin_context()
    admin_clients = clients.get_openstack_api(admin_ctx)
    user_clients = clients.get_openstack_api(ctx)

    candidates = set()

    try:
        octavia_admin_client = admin_clients.octavia()
        octavia_client = user_clients.octavia()

        # Get load balancers created for service/ingress
        lbs = [
            lb
            for lb in user_clients.list_load_balancers()
            if re.match(pattern, _get_loadbalancer_description(lb))
        ]
        if hasattr(octavia_client, "load_balancer_list"):
            deleted = octavia._delete_loadbalancers(
                ctx, lbs, cluster, octavia_admin_client, remove_fip=True
            )
        else:
            deleted = _delete_sdk_loadbalancers(ctx, lbs, cluster, octavia_client)
        candidates.update(deleted)

        if not candidates:
            return

        if hasattr(octavia_client, "load_balancer_list"):
            octavia.wait_for_lb_deleted(octavia_client, candidates)
        else:
            _wait_for_sdk_loadbalancers_deleted(octavia_client, candidates)
    except Exception as e:
        raise exception.PreDeletionFailed(cluster_uuid=cluster.uuid, msg=str(e))


def delete_ingress_secrets(ctx, cluster):
    """Delete the certificates that octavia-ingress-controller stored in Barbican.

    It deletes them along with an ingress, but when the cluster is deleted there is
    nobody left to do it.  They don't keep anything from being deleted, so a failure
    must not block the deletion of the cluster.
    """
    prefix = f"kube_ingress_{cluster.uuid}_"

    try:
        key_manager = clients.get_openstack_api(ctx).key_manager()
        if key_manager is None:
            return
        for secret in list(key_manager.secrets()):
            if (secret.name or "").startswith(prefix):
                # NOTE: The id is the whole reference, with which the SDK builds a
                #       wrong URL and takes the 404 for an already deleted secret.
                key_manager.delete_secret(secret.secret_id, ignore_missing=True)
    except Exception:
        LOG.warning(
            "Failed to delete the ingress certificates of cluster %s from Barbican",
            cluster.uuid,
            exc_info=True,
        )


def _get_loadbalancer_attr(lb, name):
    if isinstance(lb, dict):
        return lb.get(name)
    return getattr(lb, name, None)


def _get_loadbalancer_description(lb):
    return _get_loadbalancer_attr(lb, "description") or ""


def _delete_sdk_loadbalancers(ctx, lbs, cluster, octavia_client):
    candidates = set()

    for lb in lbs:
        status = _get_loadbalancer_attr(lb, "provisioning_status")
        if status in ("PENDING_DELETE", "DELETED"):
            continue

        lb_id = _get_loadbalancer_attr(lb, "id")
        if hasattr(octavia_client, "delete_load_balancer"):
            octavia_client.delete_load_balancer(
                lb,
                ignore_missing=True,
                cascade=True,
            )
        else:
            lb.cascade = True
            octavia_client._delete(
                sdk_load_balancer.LoadBalancer,
                lb,
                ignore_missing=True,
            )
        candidates.add(lb_id)

        vip_port_id = _get_loadbalancer_attr(lb, "vip_port_id")
        if vip_port_id:
            neutron.delete_floatingip(ctx, vip_port_id, cluster)

    return candidates


def _sdk_loadbalancers(octavia_client):
    if hasattr(octavia_client, "load_balancers"):
        return octavia_client.load_balancers()

    return octavia_client._list(sdk_load_balancer.LoadBalancer)


def _wait_for_sdk_loadbalancers_deleted(octavia_client, deleted_lbs):
    timeout = CONF.cluster.pre_delete_lb_timeout
    start_time = time.time()

    while True:
        lb_ids = {
            _get_loadbalancer_attr(lb, "id")
            for lb in _sdk_loadbalancers(octavia_client)
            if _get_loadbalancer_attr(lb, "provisioning_status") != "DELETED"
        }
        if not (deleted_lbs & lb_ids):
            break

        if time.time() - start_time > timeout:
            raise Exception(
                "Timeout waiting for the load balancers %s to be deleted." % deleted_lbs
            )

        time.sleep(1)


def format_event_message(event: pykube.Event):
    return "%s: %s" % (
        event.obj["reason"],
        event.obj["message"],
    )


def lookup_flavor(
    cli: clients.OpenStackClients, flavor: str | None
) -> sdk_flavor.Flavor | None:
    """Lookup a flavor either by name or id."""

    if flavor is None:
        return
    flavor_list = cli.list_flavors()
    for f in flavor_list:
        if f.name == flavor or f.id == flavor:
            return f
    raise exception.FlavorNotFound(flavor=flavor)


def validate_control_plane_flavor(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
    nodegroup: magnum_objects.NodeGroup,
    flavor_id: str,
    node_count: int,
):
    """
    Check if the control plane nodes can be replaced by ones with another flavor.

    Cluster API creates a new node before it removes an old one, so without these
    checks a bad request would only show up as an update that never finishes.

    A hosted control plane has no nodes. Its pods get other resources instead, if the
    operator allows that.
    """

    def refuse(reason: str):
        raise mcapi_exceptions.UnsupportedFlavorChange(reason=reason)

    if nodegroup.role != "master":
        refuse("only the control plane supports this, add a node group instead")
    if is_control_plane_hosted(cluster):
        if not CONF.kamaji.scale_with_master_flavor:
            refuse("all the hosted control planes in this cloud have the same size")
        return
    if not cluster.master_lb_enabled:
        refuse(
            "without a load balancer, the address of the API server belongs to the "
            "node that would be replaced"
        )

    osc = clients.get_openstack_api(ctx)
    flavor = lookup_flavor(osc, flavor_id)
    if flavor.vcpus < CONTROL_PLANE_MIN_VCPUS or flavor.ram < CONTROL_PLANE_MIN_RAM:
        refuse(
            f"a control plane node needs {CONTROL_PLANE_MIN_VCPUS} VCPUs and "
            f"{CONTROL_PLANE_MIN_RAM} MB of memory"
        )

    try:
        current = lookup_flavor(osc, nodegroup.flavor_id or cluster.master_flavor_id)
    except exception.FlavorNotFound:
        # NOTE: The operator may have retired the flavor.
        current = None
    if current is not None and current.id == flavor.id:
        return

    # NOTE: The image tells best what the nodes need. Flavors often have no
    #       architecture.
    image_id = nodegroup.image_id or cluster.cluster_template.image_id
    needed = getattr(lookup_image(osc, image_id), "architecture", None) or (
        (current.extra_specs or {}).get("hw:architecture") if current else None
    )
    offered = (flavor.extra_specs or {}).get("hw:architecture")
    if needed and offered and needed != offered:
        refuse(f"the nodes run on {needed}, the flavor is for {offered}")

    # NOTE: The quota that an administrator sees is the one of their own project.
    if ctx.project_id != cluster.project_id:
        return
    # NOTE: Going back to the old flavor has to work while the change is stuck, and
    #       it may not need a new node.
    if not cluster.status.endswith("_COMPLETE"):
        return
    limits = osc.get_compute_limits()
    nodes = 1 + max(node_count - nodegroup.node_count, 0)
    for name, needed, limit, used in (
        ("instances", nodes, limits.instances, limits.instances_used),
        ("VCPUs", nodes * flavor.vcpus, limits.total_cores, limits.total_cores_used),
        ("MB of memory", nodes * flavor.ram, limits.total_ram, limits.total_ram_used),
    ):
        if limit is None or limit < 0:
            continue
        if limit - (used or 0) < needed:
            refuse(
                f"the new nodes need {needed} {name} at first, the quota has "
                f"{max(limit - (used or 0), 0)} left"
            )


def lookup_image(cli: clients.OpenStackClients, image_ref: str) -> dict:
    """
    Get image object from image ref

    :param image_ref: Image id or name
    """
    return attr_validator.validate_image(cli, image_ref)


def validate_network_driver(network_driver: str | None):
    if network_driver not in ["cilium", "calico"]:
        raise mcapi_exceptions.UnsupportedCNI(network_driver=network_driver)


def validate_kube_tag(labels: dict | None, required: bool = True) -> str | None:
    kube_tag = (labels or {}).get("kube_tag")
    if kube_tag is None or kube_tag == "":
        if required:
            raise mcapi_exceptions.KubeTagRequired()
        return None
    if (
        not isinstance(kube_tag, str)
        or kube_tag != kube_tag.strip()
        or not kube_tag.startswith("v")
    ):
        raise mcapi_exceptions.InvalidKubeTag(kube_tag=kube_tag)
    try:
        semver.VersionInfo.parse(kube_tag[1:])
    except ValueError:
        raise mcapi_exceptions.InvalidKubeTag(kube_tag=kube_tag)
    return kube_tag


def validate_upgrade_path(cluster: magnum_objects.Cluster, kube_tag: str) -> None:
    """
    Refuse the versions that the webhook of Cluster API would refuse.

    The webhook only answers once the upgrade is on its way.  Like the webhook, this
    looks at neither the pre-release nor the build of a version.
    """
    target = semver.VersionInfo.parse(kube_tag[1:])
    # NOTE: The label was not updated by the upgrades of older releases.
    for current in (cluster.coe_version, (cluster.labels or {}).get("kube_tag")):
        try:
            version = semver.VersionInfo.parse(current.lstrip("v"))
        except (AttributeError, TypeError, ValueError):
            continue
        if (
            target.to_tuple()[:3] < version.to_tuple()[:3]
            or target.major != version.major
            or target.minor > version.minor + 1
        ):
            raise mcapi_exceptions.UnsupportedUpgradePath(
                current=current, target=kube_tag
            )
        return


def validate_control_plane_provider(labels: dict | None, new: bool = True) -> None:
    """
    Validate the labels of a cluster or template that select the control plane.

    :param new: whether this is for a new cluster. Existing clusters can still be
                upgraded after the operator stopped offering hosted control planes.
    """
    labels = labels or {}
    provider = get_control_plane_provider(labels)

    if provider not in ("kubeadm", "kamaji"):
        raise mcapi_exceptions.InvalidControlPlaneProvider(provider=provider)
    if provider == "kubeadm":
        return
    if new and not CONF.kamaji.enabled:
        raise mcapi_exceptions.HostedControlPlaneDisabled()

    # These configure the control plane nodes or files on them.
    for label in (
        "audit_log_enabled",
        "keystone_auth_enabled",
        "kubelet_serving_cert_verification_enabled",
    ):
        if strutils.bool_from_string(labels.get(label, False)):
            raise mcapi_exceptions.UnsupportedHostedControlPlaneLabel(label=label)
    for label in ("api_server_floating_ip", "control_plane_availability_zones"):
        if labels.get(label):
            raise mcapi_exceptions.UnsupportedHostedControlPlaneLabel(label=label)
    if labels.get("etcd_volume_size", "0") not in ("", "0", 0):
        raise mcapi_exceptions.UnsupportedHostedControlPlaneLabel(
            label="etcd_volume_size"
        )

    maximum = CONF.kamaji.max_kubernetes_version
    kube_tag = labels.get("kube_tag")
    if maximum and kube_tag:
        newest = tuple(int(i) for i in maximum.lstrip("v").split(".")[:2])
        version = semver.VersionInfo.parse(kube_tag.lstrip("v"))
        if (version.major, version.minor) > newest:
            raise mcapi_exceptions.UnsupportedHostedControlPlaneVersion(
                maximum=maximum, kube_tag=kube_tag
            )


def validate_server_metadata(labels: dict | None) -> dict:
    """Parse the ``server_metadata`` label, within the limits of Nova."""
    value = (labels or {}).get("server_metadata")
    if not value:
        return {}

    try:
        metadata = json.loads(value)
    except (TypeError, ValueError):
        raise mcapi_exceptions.InvalidServerMetadata(reason="it is not valid JSON")
    if not isinstance(metadata, dict):
        raise mcapi_exceptions.InvalidServerMetadata(reason="it is not a JSON object")

    for key, item in metadata.items():
        if re.fullmatch(r"[a-zA-Z0-9\-_:. ]{1,255}", key) is None:
            raise mcapi_exceptions.InvalidServerMetadata(
                reason=f"key {key!r} is not accepted by Nova"
            )
        if key.startswith("magnum_"):
            raise mcapi_exceptions.InvalidServerMetadata(
                reason=f"key {key!r} is reserved, it starts with magnum_"
            )
        if not isinstance(item, str) or len(item) > 255:
            raise mcapi_exceptions.InvalidServerMetadata(
                reason=f"the value of {key!r} is not a string of at most 255 characters"
            )

    return metadata


def validate_cluster(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
    master_count: int | None = None,
):
    # Check network driver
    validate_network_driver(cluster.cluster_template.network_driver)

    # Check required kube_tag label
    validate_kube_tag(cluster.labels)

    validate_server_metadata(cluster.labels)

    # Check master count
    effective_master_count = (
        cluster.master_count if master_count is None else master_count
    )
    if (effective_master_count % 2) == 0 or effective_master_count < 1:
        raise mcapi_exceptions.ClusterMasterCountEven()

    # Check if fixed_network exists
    if cluster.fixed_network:
        if uuidutils.is_uuid_like(cluster.fixed_network):
            neutron.get_network(
                ctx,
                cluster.fixed_network,
                source="id",
                target="name",
                external=False,
            )
        else:
            neutron.get_network(
                ctx,
                cluster.fixed_network,
                source="name",
                target="id",
                external=False,
            )

    # Check if fixed_subnet exists
    if cluster.fixed_subnet:
        if uuidutils.is_uuid_like(cluster.fixed_subnet):
            neutron.get_subnet(ctx, cluster.fixed_subnet, source="id", target="name")
        else:
            neutron.get_subnet(ctx, cluster.fixed_subnet, source="name", target="id")


def validate_nodegroup_name(nodegroup: magnum_objects.NodeGroup):
    # Machine requires a lowercase RFC 1123 subdomain name.
    rgx = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*"
    if re.fullmatch(rgx, nodegroup.name) is None:
        raise mcapi_exceptions.MachineInvalidName(name=nodegroup.name)


def validate_nodegroup(nodegroup: magnum_objects.NodeGroup):
    validate_nodegroup_name(nodegroup)
    validate_server_metadata(nodegroup.labels)


def get_operating_system(cluster: magnum_objects.Cluster):
    cluster_distro = cluster.cluster_template.cluster_distro
    for ops in AVAILABLE_OPERATING_SYSTEMS:
        if cluster_distro.startswith(ops):
            return ops
    return None


def convert_to_rfc1123(input: str) -> str:
    """
    Convert a given string to RFC1123 format.

    :param input: The string to be converted.
    :type input: str

    :return: The converted string in RFC1123 format.
    :rtype: str
    """
    return re.sub(r"[^a-zA-Z0-9]+", "-", input).lower()


def get_keystone_auth_default_policy(cluster: magnum_objects.Cluster):
    default_policy = [
        {
            "resource": {
                "verbs": ["list"],
                "resources": ["pods", "services", "deployments", "pvc"],
                "version": "*",
                "namespace": "default",
            },
            "match": [
                {"type": "role", "values": ["member"]},
                {"type": "project", "values": [cluster.project_id]},
            ],
        }
    ]

    try:
        with open(CONF.kubernetes.keystone_auth_default_policy) as f:
            return json.loads(f.read().replace("$PROJECT_ID", cluster.project_id))
    except Exception:
        return default_policy


def kube_apply_patch(resource):
    if "metadata" in resource.obj:
        resource.obj["metadata"]["managedFields"] = None

    resp = resource.api.patch(
        **resource.api_kwargs(
            headers={
                "Content-Type": "application/apply-patch+yaml",
            },
            params={
                "fieldManager": "atmosphere-operator",
                "force": True,
            },
            data=json.dumps(resource.obj),
        )
    )

    resource.api.raise_for_status(resp)
    resource.set_obj(resp.json())


def generate_api_cert_san_list(cluster: magnum_objects.Cluster):
    cert_sans = cluster.labels.get("api_server_cert_sans", "")
    additional_cert_sans_list = cert_sans.split(",")

    # Add the additional cert SANs to the template
    return "\n".join(f"- {san}" for san in additional_cert_sans_list if san)


def get_server_group_id(
    ctx: context.RequestContext,
    name: str,
    project_id: typing.Optional[str] = None,
):
    if g_server_group_cache.get(project_id, name):
        return g_server_group_cache.get(project_id, name)

    # Check if the server group exists already
    osc = clients.get_openstack_api(ctx)
    server_groups = osc.list_server_groups(all_projects=ctx.is_admin)
    server_group_id_list = []
    for sg in server_groups:
        if sg.name == name:
            server_group_id_list.append(sg.id)

    if len(server_group_id_list) == 1:
        g_server_group_cache.set(project_id, name, server_group_id_list[0])
        return server_group_id_list[0]

    if len(server_group_id_list) > 1:
        raise exception.Conflict(f"too many server groups with name {name} were found")

    return None


def _get_node_group_server_group_policies(
    node_group: magnum_objects.NodeGroup,
    cluster: magnum_objects.Cluster,
):
    policies = node_group.labels.get("server_group_policies", "")
    policies = [s for s in policies.split(",") if s in AVAILABLE_SERVER_GROUP_POLICIES]
    if policies:
        return policies
    else:
        return _get_controlplane_server_group_policies(cluster)


def _get_controlplane_server_group_policies(
    cluster: magnum_objects.Cluster,
):
    policies = cluster.labels.get("server_group_policies", "")
    policies = [s for s in policies.split(",") if s in AVAILABLE_SERVER_GROUP_POLICIES]
    if policies:
        return policies
    else:
        return DEFAULT_SERVER_GROUP_POLICIES


def is_node_group_different_failure_domain(
    node_group: magnum_objects.NodeGroup,
    cluster: magnum_objects.Cluster,
) -> bool:
    res = get_node_group_label_as_bool(node_group, "different_failure_domain", False)
    if not res:
        res = is_controlplane_different_failure_domain(cluster)
    return res


def is_controlplane_different_failure_domain(
    cluster: magnum_objects.Cluster,
) -> bool:
    return get_cluster_label_as_bool(cluster, "different_failure_domain", False)


def ensure_controlplane_server_group(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
):
    return _ensure_server_group(
        name=cluster.stack_id,
        ctx=ctx,
        policies=_get_controlplane_server_group_policies(cluster),
        project_id=cluster.project_id,
    )


def ensure_worker_server_group(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
    node_group: magnum_objects.NodeGroup,
):
    return _ensure_server_group(
        name=f"{cluster.stack_id}-{node_group.name}",
        ctx=ctx,
        policies=_get_node_group_server_group_policies(node_group, cluster),
        project_id=cluster.project_id,
    )


def delete_controlplane_server_group(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
):
    _delete_server_group(
        name=cluster.stack_id,
        ctx=ctx,
        project_id=cluster.project_id,
    )


def delete_worker_server_group(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
    node_group: magnum_objects.NodeGroup,
):
    _delete_server_group(
        name=f"{cluster.stack_id}-{node_group.name}",
        ctx=ctx,
        project_id=cluster.project_id,
    )


def _ensure_server_group(
    name: str,
    ctx: context.RequestContext,
    policies: typing.List[str] = None,
    project_id: typing.Optional[str] = None,
):
    # Retrieve existing server group id
    server_group_id = get_server_group_id(ctx, name, project_id)
    if server_group_id:
        return server_group_id

    # Create a new server group
    osc = clients.get_openstack_api(ctx)
    if not policies:
        policies = DEFAULT_SERVER_GROUP_POLICIES

    # NOTE(oleks): Requires API microversion 2.15 or later for soft-affinity and soft-anti-affinity policy rules.
    server_group = osc.create_server_group(name=name, policies=policies)
    g_server_group_cache.set(project_id, name, server_group.id)
    return server_group.id


def _delete_server_group(
    name: str,
    ctx: context.RequestContext,
    project_id: typing.Optional[str] = None,
):
    server_group_id = get_server_group_id(ctx, name, project_id)
    if server_group_id is None:
        return

    osc = clients.get_openstack_api(ctx)
    osc.delete_server_group(server_group_id)


def get_fixed_network_id(context, network):
    if network and not uuidutils.is_uuid_like(network):
        return neutron.get_network(
            context, network, source="name", target="id", external=False
        )
    else:
        return network
