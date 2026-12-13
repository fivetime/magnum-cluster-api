# Copyright (c) 2026 VEXXHOST, Inc.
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

"""
Freeze clusters, for example while their bills are not paid.

A frozen cluster keeps its volumes, addresses and load balancers, but nothing
of it runs:

* Cluster API doesn't touch it (``spec.paused``), otherwise the machine health
  checks would replace the nodes that are down.
* Its autoscaler is gone, which would otherwise run on the management cluster.
* Its servers are stopped, and locked by an administrator, so that the owner
  can't start them.
* A hosted control plane has no pods.

``freeze`` and ``unfreeze`` do one step, without waiting, and are called again
until they return ``None``. Each starts by looking at what there is, so it
doesn't matter where the previous call stopped, or on which conductor.
"""

import datetime
import time

import openstack.exceptions as sdk_exceptions  # type: ignore
import pykube  # type: ignore
import yaml
from magnum import objects as magnum_objects  # type: ignore
from magnum.common import context as magnum_context  # type: ignore
from oslo_config import cfg  # type: ignore
from oslo_log import log as logging  # type: ignore
from oslo_serialization import base64  # type: ignore
from oslo_utils import timeutils  # type: ignore

from magnum_cluster_api import clients, objects, resources, utils

CONF = cfg.CONF
LOG = logging.getLogger(__name__)

FREEZING = "FREEZING"
FROZEN = "FROZEN"
UNFREEZING = "UNFREEZING"

# What a server can be without using any CPU.
HALTED_STATUSES = (
    "SHUTOFF",
    "SUSPENDED",
    "PAUSED",
    "SHELVED",
    "SHELVED_OFFLOADED",
    "SOFT_DELETED",
    "DELETED",
)
# Nova's numbers for "no state" and "shut down".
HALTED_POWER_STATES = (0, 4)

# A server that was being created when Cluster API was paused shows up in Nova
# within this time.
SETTLE_SECONDS = 30

# How long a freeze waits for new nodes to join the cluster. That happens once,
# in their first boot, so one that is stopped before will never join. The health
# checks replace such a node, but not the first one of a new control plane.
JOIN_SECONDS = 900

# How long one call goes on sending requests for servers. The lock of the
# cluster expires after a minute.
MAX_SECONDS = 30


def now() -> str:
    return timeutils.utcnow().replace(microsecond=0).isoformat() + "Z"


def parse_time(value: str) -> datetime.datetime:
    return timeutils.normalize_time(timeutils.parse_isotime(value))


def _summary(names: list[str]) -> str:
    shown = ", ".join(sorted(names)[:5])
    return shown if len(names) <= 5 else f"{shown} and {len(names) - 5} more"


def _is_halted(server) -> bool:
    if server.status == "ERROR":
        return server.power_state in HALTED_POWER_STATES
    return server.status in HALTED_STATUSES


class Freezer:
    def __init__(self, k8s_api: pykube.HTTPClient, cluster: magnum_objects.Cluster):
        self.k8s_api = k8s_api
        self.cluster = cluster
        self._compute = None
        self._deadline = time.monotonic() + MAX_SECONDS
        # Whether a server didn't get the request that it should have got.
        self._postponed = False

    @property
    def compute(self):
        # NOTE: The owner could undo what is done with their own credentials.
        if self._compute is None:
            self._compute = clients.get_openstack_api(
                magnum_context.get_admin_context()
            ).compute()
        return self._compute

    @property
    def age(self) -> float:
        """Seconds since the freeze or the unfreeze was requested."""
        return timeutils.delta_seconds(
            parse_time(self.cluster.freeze["changed_at"]), timeutils.utcnow()
        )

    def _objects(self, kind):
        return kind.objects(self.k8s_api, namespace="magnum-system").filter(
            selector={"cluster.x-k8s.io/cluster-name": self.cluster.stack_id}
        )

    def get_servers(self) -> list:
        """The servers of the cluster, whatever the owner has named them."""
        names, ids = set(), set()
        for machine in self._objects(objects.OpenStackMachine):
            names.add(machine.name)
            ids.add((machine.obj["spec"].get("providerID") or "").split("/")[-1])

        if not names:
            return []
        return [
            server
            for server in self.compute.servers(
                all_projects=True, project_id=self.cluster.project_id
            )
            if server.id in ids or server.name in names
        ]

    def _try(self, action: str, server) -> None:
        """Do something with a server, and leave it to the next call if busy."""
        if time.monotonic() > self._deadline:
            self._postponed = True
            return
        try:
            getattr(self.compute, f"{action}_server")(server.id)
        except sdk_exceptions.NotFoundException:
            pass
        except sdk_exceptions.ConflictException as e:
            LOG.info("Can not %s server %s now: %s", action, server.id, e)
            self._postponed = True

    def set_paused(self, capi_cluster: objects.Cluster, paused: bool) -> None:
        if bool(capi_cluster.obj["spec"].get("paused")) != paused:
            capi_cluster.patch({"spec": {"paused": paused}})

    def scale_hosted_control_plane(self, replicas: int) -> int:
        """Scale the pods, and return how many there are now."""
        # NOTE: The provider is paused with the rest of Cluster API, so this
        #       goes to Kamaji itself.
        control_plane = objects.TenantControlPlane.objects(
            self.k8s_api, namespace="magnum-system"
        ).get_or_none(name=self.cluster.stack_id)
        if control_plane is None:
            return replicas

        if control_plane.replicas != replicas:
            control_plane.patch(
                {"spec": {"controlPlane": {"deployment": {"replicas": replicas}}}}
            )
        return control_plane.current_replicas

    def get_joining_servers(self, servers: list) -> list[str]:
        """The servers that run, but are not nodes of the cluster yet."""
        names = {
            machine.obj["spec"]["infrastructureRef"]["name"]
            for machine in self._objects(objects.Machine)
            if not machine.obj.get("status", {}).get("nodeRef")
        }
        return [
            server.name
            for server in servers
            if server.name in names and server.status in ("BUILD", "ACTIVE")
        ]

    def freeze(self, capi_cluster: objects.Cluster) -> str | None:
        """Stop the cluster, and return what there is to wait for."""
        freezing = self.cluster.freeze["status"] == FREEZING
        servers = self.get_servers()

        # NOTE: Cluster API doesn't notice new nodes any more once it is paused.
        if (
            freezing
            and not capi_cluster.obj["spec"].get("paused")
            and self.age < JOIN_SECONDS
        ):
            joining = self.get_joining_servers(servers)
            if joining:
                return f"Waiting for new nodes to join first: {_summary(joining)}"

        self.set_paused(capi_cluster, True)

        if freezing:
            resources.ClusterAutoscalerHelmRelease(self.k8s_api, self.cluster).delete()

        pods = 0
        if utils.is_control_plane_hosted(self.cluster):
            pods = self.scale_hosted_control_plane(0)

        running = []
        for server in servers:
            # NOTE: The lock comes first. It doesn't apply to administrators.
            if not server.is_locked:
                self._try("lock", server)
            if not _is_halted(server):
                running.append(server.name)
                if not server.task_state:
                    self._try("stop", server)

        if running:
            return f"Waiting for servers to stop: {_summary(running)}"
        if pods:
            return f"Waiting for {pods} control plane pods to stop"
        if self._postponed:
            return "Waiting for servers to be locked"
        if freezing and self.age < SETTLE_SECONDS:
            return "Waiting for servers that are being created"
        return None

    def unfreeze(self, capi_cluster: objects.Cluster) -> str | None:
        """Start the cluster, and return what there is to wait for."""
        if utils.is_control_plane_hosted(self.cluster):
            control_plane = resources.get_control_plane(self.k8s_api, self.cluster)
            if control_plane is not None:
                self.scale_hosted_control_plane(control_plane.obj["spec"]["replicas"])

        for server in self.get_servers():
            if server.status == "SHUTOFF" and not server.task_state:
                self._try("start", server)
            if server.is_locked:
                self._try("unlock", server)

        # NOTE: The nodes were last seen before the freeze. The health checks
        #       would replace all that aren't back when Cluster API resumes.
        waiting = self.get_waiting_nodes()
        if not waiting and self._postponed:
            waiting = "Waiting for servers to be unlocked"
        if waiting:
            if self.age < CONF.freeze.unfreeze_timeout:
                return waiting
            LOG.warning(
                "Resuming Cluster API for cluster %s, which is not ready after "
                "%d seconds. %s",
                self.cluster.uuid,
                self.age,
                waiting,
            )

        self.set_paused(capi_cluster, False)
        return None

    def release(self) -> None:
        """Let Cluster API delete the servers with the owner's credentials."""
        for server in self.get_servers():
            if server.is_locked:
                self._try("unlock", server)

    def _get_tenant_api(self) -> pykube.HTTPClient:
        secret = pykube.Secret.objects(self.k8s_api, namespace="magnum-system").get(
            name=f"{self.cluster.stack_id}-kubeconfig"
        )
        config = yaml.safe_load(base64.decode_as_text(secret.obj["data"]["value"]))
        return pykube.HTTPClient(pykube.KubeConfig(config), timeout=10)

    def get_waiting_nodes(self) -> str | None:
        """What is missing until all nodes are ready again, if anything."""
        expected = {
            machine.obj["status"]["nodeRef"]["name"]
            for machine in self._objects(objects.Machine)
            if machine.obj.get("status", {}).get("nodeRef")
        }
        if not expected:
            return None

        try:
            api = self._get_tenant_api()
            nodes = list(pykube.Node.objects(api))
            leases = list(objects.Lease.objects(api, namespace="kube-node-lease"))
        except Exception as e:
            LOG.info("No answer from the API of cluster %s: %s", self.cluster.uuid, e)
            return "Waiting for the Kubernetes API"

        # NOTE: A node can be ready in what the API server remembers from before
        #       the freeze. Only one that has renewed its lease really is.
        since = parse_time(self.cluster.freeze["changed_at"])
        alive = {
            lease.name
            for lease in leases
            if lease.obj["spec"].get("renewTime")
            and parse_time(lease.obj["spec"]["renewTime"]) > since
        }
        ready = {
            node.name
            for node in nodes
            if any(
                condition["type"] == "Ready" and condition["status"] == "True"
                for condition in node.obj.get("status", {}).get("conditions", [])
            )
        }

        missing = expected - (alive & ready)
        return f"Waiting for nodes: {_summary(list(missing))}" if missing else None
