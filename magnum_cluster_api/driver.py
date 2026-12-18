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

import functools
import time

import pykube  # type: ignore
from magnum import objects as magnum_objects  # type: ignore
from magnum.common import exception as magnum_exception  # type: ignore
from magnum.conductor import scale_manager  # type: ignore
from magnum.drivers.common import driver  # type: ignore
from magnum.objects import fields  # type: ignore
from oslo_log import log as logging  # type: ignore
from oslo_utils import excutils  # type: ignore

from magnum_cluster_api import (
    clients,
    exceptions,
    freeze,
    magnum_cluster_api,
    monitor,
    objects,
    resources,
    sync,
    utils,
)

LOG = logging.getLogger(__name__)

UPDATE_CONFLICT_RETRIES = 3


# Seconds that an operation on a cluster waits for the ones before it.  Callers
# are free to send several at once, such as three new node groups, and each holds
# the lock for some seconds, so the default of 10 failed the last ones.  A lock
# expires after `sync.ClusterLock.DEFAULT_EXPIRE`, so nothing waits forever.
OPERATION_LOCK_TIMEOUT = 300


def _cluster_lock(timeout=None):
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            cluster = args[2]  # Assuming cluster is the second argument
            with sync.ClusterLock(cluster.uuid, timeout=timeout):
                return func(*args, **kwargs)

        return wrapper

    return decorator


# For the operations that a user asked for.
cluster_lock_wrapper = _cluster_lock(OPERATION_LOCK_TIMEOUT)
# For the periodic tasks, which rather skip a round than queue up.
cluster_status_lock_wrapper = _cluster_lock()


# The Cluster of a cluster is also written by Cluster API and by the other
# conductors, so a write can meet a newer object than the one it started from.
CONFLICT_RETRIES = 5


def retry_on_conflict(func):
    """Start over, from a fresh read of the Cluster, when a write hits a conflict."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        for attempt in range(1, CONFLICT_RETRIES + 1):
            try:
                return func(*args, **kwargs)
            except pykube.exceptions.HTTPError as e:
                if e.code != 409 or attempt == CONFLICT_RETRIES:
                    raise
                LOG.info("Conflict in %s, attempt %d", func.__name__, attempt)
                time.sleep(attempt)

    wrapper.retries_on_conflict = True
    return wrapper


class BaseDriver(driver.Driver):
    needs_trust = False

    def __init__(self):
        self._k8s_api = None
        self._rust_driver = None

    @property
    def k8s_api(self):
        if getattr(self, "_k8s_api", None) is None:
            self._k8s_api = clients.get_pykube_api()
        return self._k8s_api

    @k8s_api.setter
    def k8s_api(self, value):
        self._k8s_api = value

    @property
    def rust_driver(self):
        if getattr(self, "_rust_driver", None) is None:
            self._rust_driver = utils.tpool_wrap(
                magnum_cluster_api.Driver("magnum-system")
            )
        return self._rust_driver

    @rust_driver.setter
    def rust_driver(self, value):
        self._rust_driver = value

    @property
    def kube_client(self):
        if not hasattr(self, "_kube_client"):
            self._kube_client = utils.tpool_wrap(magnum_cluster_api.KubeClient())
        return self._kube_client

    def _clear_empty_failure_domains(self, cluster: magnum_objects.Cluster):
        """
        Remove `failureDomain: ""` from the Cluster API objects of a cluster.

        Clusters created by older releases carry it, and Cluster API v1.10+
        rejects it. On management clusters without CRD validation ratcheting
        (Kubernetes < 1.30) every update to those objects fails until it is
        removed, so call this before reading or updating them.
        """
        self.rust_driver.clear_empty_failure_domains(cluster.stack_id)

    def create_cluster(
        self, context, cluster: magnum_objects.Cluster, cluster_create_timeout: int
    ):
        """
        Create cluster.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        utils.validate_cluster(context, cluster)
        utils.validate_control_plane_provider(cluster.labels)

        # NOTE(mnaser): We want to set the `stack_id` as early as possible to
        #               make sure we can use it in the cluster creation.
        cluster.stack_id = utils.generate_cluster_api_name(self.k8s_api)
        cluster.save()

        self.rust_driver.create_cluster(cluster)

        return self._create_cluster(context, cluster)

    @cluster_lock_wrapper
    def _create_cluster(
        self,
        context,
        cluster: magnum_objects.Cluster,
    ):
        osc = clients.get_openstack_api(context)

        credential = osc.create_application_credential(
            user_id=cluster.user_id,
            name=cluster.uuid,
            description=f"Magnum cluster ({cluster.uuid})",
        )

        resources.CloudConfigSecret(
            context,
            self.kube_client,
            cluster,
            osc.cinder_region_name(),
            credential,
        ).apply()

        resources.ApiCertificateAuthoritySecret(
            context, self.kube_client, self.k8s_api, cluster
        ).apply()
        # NOTE: Kamaji has its own secrets for everything but the authority that
        #       signs the credentials of the users.
        if not utils.is_control_plane_hosted(cluster):
            resources.EtcdCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).apply()
            resources.FrontProxyCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).apply()
            resources.ServiceAccountCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).apply()

        resources.apply_cluster_from_magnum_cluster(
            context,
            self.kube_client,
            self.k8s_api,
            cluster,
            skip_auto_scaling_release=True,
        )
        resources.Cluster(
            context,
            self.kube_client,
            self.k8s_api,
            cluster,
            rust_driver=self.rust_driver,
        ).apply(),

    def _get_cluster_status_reason(self, capi_cluster):
        capi_cluster_status_reason = ""
        capi_ops_cluster_status_reason = ""

        # Get the latest event message of the CAPI Cluster
        capi_cluster_events = capi_cluster.events
        if capi_cluster_events:
            capi_cluster_status_reason += utils.format_event_message(
                list(capi_cluster_events)[-1]
            )

        # Get the latest event message of the CAPI OpenstackCluster
        capi_ops_cluster_events = []
        capi_ops_cluster = capi_cluster.openstack_cluster
        if capi_ops_cluster:
            capi_ops_cluster_events = capi_ops_cluster.events
        if capi_ops_cluster_events:
            capi_ops_cluster_status_reason += utils.format_event_message(
                list(capi_ops_cluster_events)[-1]
            )

        return "CAPI Cluster status: %s. CAPI OpenstackCluster status reason: %s" % (
            capi_cluster_status_reason,
            capi_ops_cluster_status_reason,
        )

    def _control_plane_spec_is_current(self, cluster, kcp) -> bool:
        """Whether the status of the control plane is about the requested spec."""
        capi_cluster = objects.Cluster.for_magnum_cluster_or_none(self.k8s_api, cluster)
        if capi_cluster is None:
            return False

        if not kcp.is_current(capi_cluster.obj["spec"]["topology"]["version"]):
            return False

        # NOTE: After a change of the flavor, the status is about the old nodes until
        #       the topology controller has handed the new one down.
        if utils.is_control_plane_hosted(cluster):
            return (kcp.obj["spec"].get("apiServer", {}).get("resources") or {}) == (
                (capi_cluster.get_variable("hostedControlPlane") or {}).get(
                    "apiServerResources"
                )
                or {}
            )

        flavor = capi_cluster.get_variable("controlPlaneFlavor")
        machines = objects.OpenStackMachine.objects(
            self.k8s_api, namespace="magnum-system"
        ).filter(
            selector={
                "cluster.x-k8s.io/cluster-name": cluster.stack_id,
                "cluster.x-k8s.io/control-plane": "",
            },
        )
        return all(machine.obj["spec"]["flavor"] == flavor for machine in machines)

    def update_cluster_control_plane_status(
        self,
        context,
        cluster: magnum_objects.Cluster,
    ):
        nodegroup = cluster.default_ng_master
        action = nodegroup.status.split("_")[0]

        kcp = resources.get_control_plane(self.k8s_api, cluster)
        if kcp is None:
            return nodegroup

        # NOTE: The spec of a Kamaji control plane changes during the creation,
        #       when the provider writes the endpoint to it.
        generation = kcp.obj.get("status", {}).get("observedGeneration", 1)
        if generation > 1 and not utils.is_control_plane_hosted(cluster):
            action = "UPDATE"

        ready = kcp.obj.get("status", {}).get("ready", False)
        ready_replicas = kcp.obj.get("status", {}).get("readyReplicas", 0)
        failure_message = kcp.obj.get("status", {}).get("failureMessage")

        updated_replicas = kcp.updated_replicas
        replicas = kcp.obj.get("status", {}).get("replicas")

        if updated_replicas != replicas:
            nodegroup.status = f"{action}_IN_PROGRESS"
        elif (
            updated_replicas == replicas
            and nodegroup.node_count == replicas
            and ready
            # `ready` only says that the API server answers, which is the case
            # from the first control plane node on.
            and ready_replicas == replicas
            and self._control_plane_spec_is_current(cluster, kcp)
        ):
            nodegroup.status = f"{action}_COMPLETE"
        nodegroup.status_reason = failure_message

        nodegroup.save()

        return nodegroup

    @cluster_status_lock_wrapper
    def update_cluster_status(
        self, context, cluster: magnum_objects.Cluster, use_admin_ctx: bool = False
    ):
        # NOTE(mnaser): We may be called with a stale cluster object, so we
        #               need to refresh it to make sure we have the latest data.
        cluster.refresh()

        if utils.is_frozen(cluster):
            return self._update_frozen_cluster(cluster)

        # TODO: watch for topology change instead
        node_groups = [
            self.update_cluster_control_plane_status(context, cluster)
        ] + self.update_nodegroups_status(context, cluster)
        osc = clients.get_openstack_api(context)

        capi_cluster = resources.Cluster(
            context,
            self.kube_client,
            self.k8s_api,
            cluster,
            rust_driver=self.rust_driver,
        ).get_or_none()

        if cluster.status in (
            fields.ClusterStatus.CREATE_IN_PROGRESS,
            fields.ClusterStatus.UPDATE_IN_PROGRESS,
        ):
            # NOTE(mnaser): It's possible we run a cluster status update before
            #               the cluster is created. In that case, we don't want
            #               to update the cluster status.
            if capi_cluster is None:
                return

            capi_cluster.reload()
            status_map = {
                c["type"]: c["status"]
                for c in capi_cluster.obj.get("status", {}).get("conditions", [])
            }

            for condition in ("ControlPlaneReady", "InfrastructureReady", "Ready"):
                if status_map.get(condition) != "True":
                    cluster.status_reason = self._get_cluster_status_reason(
                        capi_cluster
                    )
                    cluster.save()
                    return

            api_endpoint = capi_cluster.obj["spec"]["controlPlaneEndpoint"]
            cluster.api_address = (
                f"https://{api_endpoint['host']}:{api_endpoint['port']}"
            )
            cluster.coe_version = capi_cluster.obj["spec"]["topology"]["version"]

            for ng in node_groups:
                if not ng.status.endswith("_COMPLETE"):
                    return
                if ng.status == fields.ClusterStatus.DELETE_COMPLETE:
                    should_destroy = (
                        not ng.is_default
                        or cluster.status == fields.ClusterStatus.DELETE_IN_PROGRESS
                    )
                    if should_destroy:
                        ng.destroy()
                    continue

            # NOTE(oleks): To avoid autoscaler crashes, we deploy it after the
            #              cluster api endpoint is reachable.  The first node group
            #              that scales can also be added to an existing cluster.
            if cluster.status in (
                fields.ClusterStatus.CREATE_IN_PROGRESS,
                fields.ClusterStatus.UPDATE_IN_PROGRESS,
            ) and utils.has_auto_scaling_node_group(cluster):
                resources.ClusterAutoscalerHelmRelease(self.k8s_api, cluster).apply()

            if cluster.status == fields.ClusterStatus.CREATE_IN_PROGRESS:
                cluster.status_reason = None
                cluster.status = fields.ClusterStatus.CREATE_COMPLETE
            if cluster.status == fields.ClusterStatus.UPDATE_IN_PROGRESS:
                cluster.status_reason = None
                cluster.status = fields.ClusterStatus.UPDATE_COMPLETE

            cluster.save()

        if cluster.status == fields.ClusterStatus.DELETE_IN_PROGRESS:
            if capi_cluster and capi_cluster.exists():
                cluster.status_reason = self._get_cluster_status_reason(capi_cluster)
                cluster.save()
                return

            # NOTE(mnaser): We delete the application credentials at this stage
            #               to make sure CAPI doesn't lose access to OpenStack.
            # NOTE(maximmonin): Keystone policy may forbid extraction of project
            #                   application credentials with admin rights.
            osc.delete_application_credential(
                user_id=cluster.user_id,
                name=cluster.uuid,
            )

            resources.CloudConfigSecret(context, self.kube_client, cluster).delete()
            resources.ApiCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).delete()
            resources.EtcdCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).delete()
            resources.FrontProxyCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).delete()
            resources.ServiceAccountCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).delete()
            resources.ClusterServerGroups(context, cluster).delete()

            cluster.status_reason = None
            cluster.status = fields.ClusterStatus.DELETE_COMPLETE
            cluster.save()

    @cluster_lock_wrapper
    def update_cluster(
        self,
        context,
        cluster: magnum_objects.Cluster,
        scale_manager=None,
        rollback=False,
    ):
        """
        Update cluster.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        raise NotImplementedError()

    @cluster_lock_wrapper
    @retry_on_conflict
    def resize_cluster(
        self,
        context,
        cluster: magnum_objects.Cluster,
        resize_manager: scale_manager.ScaleManager,
        node_count: int,
        nodes_to_remove: list[str],
        nodegroup: magnum_objects.NodeGroup = None,
        flavor_id: str | None = None,
    ):
        """
        Resize cluster (primarily add or remove nodes).

        With a `flavor_id`, Cluster API replaces the nodes by ones with that flavor.

        The cluster object passed to this method is already not in `UPDATE_IN_PROGRESS`
        state and the node group object passed to this method is in `UPDATE_IN_PROGRESS`
        state and saved.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        utils.validate_cluster(context, cluster)
        self._clear_empty_failure_domains(cluster)

        if nodes_to_remove:
            machines = objects.Machine.objects(self.k8s_api).filter(
                namespace="magnum-system",
                selector={
                    "cluster.x-k8s.io/cluster-name": cluster.stack_id,
                    "topology.cluster.x-k8s.io/deployment-name": nodegroup.name,
                },
            )

            for machine in machines:
                if machine.server_id in nodes_to_remove:
                    machine.obj["metadata"].setdefault("annotations", {})
                    machine.obj["metadata"]["annotations"][
                        "cluster.x-k8s.io/delete-machine"
                    ] = "yes"
                    utils.kube_apply_patch(machine)

        self._update_nodegroup(context, cluster, nodegroup, flavor_id=flavor_id)

    @cluster_lock_wrapper
    def upgrade_cluster(
        self,
        context,
        cluster: magnum_objects.Cluster,
        cluster_template: magnum_objects.ClusterTemplate,
        max_batch_size,
        nodegroup: magnum_objects.NodeGroup,
        scale_manager=None,
        rollback=False,
    ):
        """
        Upgrade a cluster to a new version of Kubernetes.

        The only label that we change during the upgrade is the `kube_tag` label.

        Historically, the upgrade cluster has been a "hammer" that was used to sync the
        Kubernetes Cluster API objects with the Magnum objects.  However, by doing this,
        we're losing the ability to maintain the existing labels of the cluster.

        For now, upgrade cluster simply modifies the labels that are necessary for the
        upgrade, nothing else.  For the future, we can perhaps use the `update_cluster`
        API.

        This method is called synchonously by the Magnum API, therefore it will be blocking
        the Magnum API, so it should be as fast as possible.
        """
        # XXX(mnaser): The Magnum API historically only did upgrade one node group at a
        #              time.  This is a limitation of the Magnum API and not the Magnum
        #              Cluster API since doing multiple rolling upgrades was not very
        #              well supported in the past.
        #
        #              The Magnum Cluster API does not have this limitation in this case
        #              we ignore the `nodegroup` parameter and upgrade the entire cluster
        #              at once.
        self._validate_upgrade(cluster, cluster_template)

        kube_tag = cluster_template.labels["kube_tag"]
        node_groups = cluster.nodegroups
        before = [
            (obj, {field: getattr(obj, field) for field in names})
            for obj, names in [(cluster, ("cluster_template_id", "labels"))]
            + [(ng, ("status", "image_id", "labels")) for ng in node_groups]
        ]

        try:
            cluster.cluster_template_id = cluster_template.uuid
            # NOTE: A change inside of the dictionary would not be saved.
            cluster.labels = {**cluster.labels, "kube_tag": kube_tag}

            for ng in node_groups:
                ng.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
                ng.image_id = cluster_template.image_id
                ng.labels = {**(ng.labels or {}), "kube_tag": kube_tag}
                ng.save()

            self._apply_upgrade(context, cluster)
        except Exception:
            # NOTE: Magnum saves the cluster after a failure too, and the cluster
            #       still runs what it ran before.
            with excutils.save_and_reraise_exception():
                for obj, values in before:
                    for field, value in values.items():
                        setattr(obj, field, value)
                for ng in node_groups:
                    ng.save()

    def _apply_upgrade(self, context, cluster: magnum_objects.Cluster):
        # NOTE(mnaser): We run a full apply on the cluster regardless of the changes, since
        #               the expectation is that running an upgrade operation will change
        #               the cluster in some way.
        self._clear_empty_failure_domains(cluster)
        self.rust_driver.upgrade_cluster(cluster)
        resources.apply_cluster_from_magnum_cluster(
            context, self.kube_client, self.k8s_api, cluster
        )
        self.kube_client.update_cluster(
            "magnum-system",
            cluster.stack_id,
            resources.Cluster(
                context,
                self.kube_client,
                self.k8s_api,
                cluster,
                rust_driver=self.rust_driver,
            ).get_object(),
        )

        # NOTE(mnaser): We do not save the cluster object here because the Magnum driver
        #               will save the object that it passed to us here.

    def _set_freeze(self, cluster: magnum_objects.Cluster, **values):
        now = freeze.now()
        cluster.freeze = {
            **(cluster.freeze or {"at": now}),
            "changed_at": now,
            **{key: value for key, value in values.items() if value is not None},
        }
        cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        cluster.status_reason = None
        cluster.save()

    def _refresh_to_freeze(self, cluster: magnum_objects.Cluster):
        # NOTE: The cluster may have changed while this waited for the lock.
        cluster.refresh()
        if cluster.status in (
            fields.ClusterStatus.DELETE_IN_PROGRESS,
            fields.ClusterStatus.DELETE_COMPLETE,
        ):
            raise magnum_exception.ClusterFreezeNotAllowed(
                cluster=cluster.uuid, status=cluster.status
            )

    @cluster_lock_wrapper
    def freeze_cluster(
        self, context, cluster: magnum_objects.Cluster, reason: str | None = None
    ):
        """
        Stop everything that the cluster runs, and keep all of its data.

        This only says what to do, `update_cluster_status` does it.
        """
        self._refresh_to_freeze(cluster)

        if not cluster.freeze:
            self._set_freeze(
                cluster,
                status=freeze.FREEZING,
                reason=reason,
                status_before=cluster.status,
                status_reason_before=cluster.status_reason,
            )
        elif cluster.freeze["status"] == freeze.UNFREEZING:
            self._set_freeze(
                cluster, status=freeze.FREEZING, reason=reason, at=freeze.now()
            )

    @cluster_lock_wrapper
    def unfreeze_cluster(self, context, cluster: magnum_objects.Cluster):
        """
        Start a frozen cluster again.

        This only says what to do, `update_cluster_status` does it.
        """
        self._refresh_to_freeze(cluster)

        if cluster.freeze and cluster.freeze["status"] != freeze.UNFREEZING:
            self._set_freeze(cluster, status=freeze.UNFREEZING)

    def _update_frozen_cluster(self, cluster: magnum_objects.Cluster) -> str | None:
        """
        Take the next step of a freeze or unfreeze, or keep the cluster frozen.

        An error is shown in the status reason, and the step is tried again.

        Returns `freeze` or `unfreeze` if this step was the last one.
        """
        # NOTE: An operation that was still running when the cluster was frozen
        #       may have failed since.
        if cluster.status.endswith("_FAILED"):
            cluster.freeze = {
                **cluster.freeze,
                "status_before": cluster.status,
                "status_reason_before": cluster.status_reason or "",
            }

        try:
            waiting = self._take_freeze_step(cluster)
        except Exception as e:
            LOG.exception("Failed to freeze or unfreeze cluster %s", cluster.uuid)
            waiting = str(e)

        completed = None
        status = cluster.freeze["status"]
        if status == freeze.FROZEN:
            if waiting:
                LOG.warning("Frozen cluster %s: %s", cluster.uuid, waiting)
            cluster.status = fields.ClusterStatus.UPDATE_COMPLETE
            cluster.status_reason = waiting
        elif waiting:
            cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
            cluster.status_reason = waiting
        elif status == freeze.FREEZING:
            cluster.freeze = {
                **cluster.freeze,
                "status": freeze.FROZEN,
                "changed_at": freeze.now(),
            }
            cluster.status = fields.ClusterStatus.UPDATE_COMPLETE
            cluster.status_reason = None
            completed = "freeze"
        else:
            before = cluster.freeze.get("status_before", "")
            if before.endswith("_FAILED"):
                cluster.status = before
                cluster.status_reason = cluster.freeze.get("status_reason_before")
            else:
                # NOTE: This also starts the autoscaler again.
                cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
                cluster.status_reason = None
            cluster.freeze = None
            completed = "unfreeze"
        cluster.save()

        return completed

    def _take_freeze_step(self, cluster: magnum_objects.Cluster) -> str | None:
        capi_cluster = None
        if cluster.stack_id:
            capi_cluster = objects.Cluster.for_magnum_cluster_or_none(
                self.k8s_api, cluster
            )

        if capi_cluster is None:
            # NOTE: There is nothing to stop, unless it is just being created.
            if cluster.freeze.get("status_before") == (
                fields.ClusterStatus.CREATE_IN_PROGRESS
            ):
                return "Waiting for the cluster to be created"
            return None
        if capi_cluster.obj["metadata"].get("deletionTimestamp"):
            # NOTE: Cluster API never finishes the deletion of a paused cluster.
            return "The cluster is being deleted"

        freezer = freeze.Freezer(self.k8s_api, cluster)
        if cluster.freeze["status"] == freeze.UNFREEZING:
            return freezer.unfreeze(capi_cluster)
        return freezer.freeze(capi_cluster)

    @cluster_lock_wrapper
    def delete_cluster(self, context, cluster: magnum_objects.Cluster):
        """
        Delete cluster.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        if cluster.stack_id is None:
            return
        # NOTE(mnaser): This should be removed when this is fixed:
        #
        #               https://github.com/kubernetes-sigs/cluster-api-provider-openstack/issues/842
        #               https://github.com/kubernetes-sigs/cluster-api-provider-openstack/pull/990
        utils.delete_loadbalancers(context, cluster)
        utils.delete_ingress_secrets(context, cluster)

        freezer = None
        if getattr(cluster, "freeze", None):
            freezer = freeze.Freezer(self.k8s_api, cluster)
            freezer.release()

        if (cluster.labels or {}).get("kube_tag"):
            self.rust_driver.delete_cluster(cluster)
        resources.Cluster(
            context,
            self.kube_client,
            self.k8s_api,
            cluster,
            rust_driver=self.rust_driver,
        ).delete()
        resources.ClusterAutoscalerHelmRelease(self.k8s_api, cluster).delete()

        if freezer is not None:
            # NOTE: Only now, so that Cluster API goes straight to the deletion.
            capi_cluster = objects.Cluster.for_magnum_cluster_or_none(
                self.k8s_api, cluster
            )
            if capi_cluster is not None:
                freezer.set_paused(capi_cluster, False)
            cluster.freeze = None
            cluster.save()

    # magnum-cluster-api driver supports control plane resize
    def validate_master_resize(self, node_count):
        if node_count % 2 == 0 or node_count < 1:
            raise magnum_exception.MasterNGSizeInvalid(requested_size=node_count)

    def validate_nodegroup_flavor(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
        flavor_id: str,
        node_count: int,
    ):
        utils.validate_control_plane_flavor(
            context, cluster, nodegroup, flavor_id, node_count
        )

    def validate_cluster_template_create(
        self, context, cluster_template: magnum_objects.ClusterTemplate
    ):
        utils.validate_network_driver(cluster_template.network_driver)
        utils.validate_kube_tag(cluster_template.labels, required=False)
        utils.validate_control_plane_provider(cluster_template.labels)

    def validate_cluster_template_update(
        self,
        context,
        cluster_template: magnum_objects.ClusterTemplate,
        changed_fields: set[str],
    ):
        driver_changed = bool(
            changed_fields & {"driver", "server_type", "cluster_distro", "coe"}
        )
        if driver_changed or "network_driver" in changed_fields:
            utils.validate_network_driver(cluster_template.network_driver)
        if driver_changed or "labels" in changed_fields:
            utils.validate_kube_tag(cluster_template.labels, required=False)
            utils.validate_control_plane_provider(cluster_template.labels)

    def validate_cluster_create(
        self,
        context,
        cluster: magnum_objects.Cluster,
        master_count: int | None = None,
        node_count: int | None = None,
    ):
        utils.validate_cluster(context, cluster, master_count=master_count)
        utils.validate_control_plane_provider(cluster.labels)

    def validate_cluster_upgrade(
        self,
        context,
        cluster: magnum_objects.Cluster,
        cluster_template: magnum_objects.ClusterTemplate,
        max_batch_size,
        nodegroup: magnum_objects.NodeGroup,
    ):
        self._validate_upgrade(cluster, cluster_template)

    def _validate_upgrade(
        self,
        cluster: magnum_objects.Cluster,
        cluster_template: magnum_objects.ClusterTemplate,
    ):
        utils.validate_kube_tag(cluster_template.labels)
        utils.validate_network_driver(cluster_template.network_driver)
        utils.validate_upgrade_path(cluster, cluster_template.labels["kube_tag"])
        # NOTE: The upgrade only takes the version from the template, so what
        #       runs the control plane stays the same.
        utils.validate_control_plane_provider(
            {**cluster.labels, "kube_tag": cluster_template.labels["kube_tag"]},
            new=False,
        )

    def validate_nodegroup_create(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        utils.validate_nodegroup(nodegroup)

    @cluster_lock_wrapper
    @retry_on_conflict
    def create_nodegroup(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        """
        Create node group.

        The cluster object passed to this method is already in `UPDATE_IN_PROGRESS` state
        and the node group object passed to this method is in `CREATE_IN_PROGRESS` state.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        utils.validate_nodegroup(nodegroup)
        utils.ensure_worker_server_group(
            ctx=context, cluster=cluster, node_group=nodegroup
        )
        self._clear_empty_failure_domains(cluster)

        cluster_resource = objects.Cluster.for_magnum_cluster(self.k8s_api, cluster)
        topology = cluster_resource.obj["spec"]["topology"]
        machine_deployment = resources.mutate_machine_deployment(
            context, cluster, nodegroup
        )

        # NOTE: The cluster may still be on the ClusterClass of an older release,
        #       which does not have this variable and would reject it.
        if "serverMetadata" not in {v["name"] for v in topology.get("variables", [])}:
            machine_deployment["variables"]["overrides"] = [
                override
                for override in machine_deployment["variables"]["overrides"]
                if override["name"] != "serverMetadata"
            ]

        topology["workers"]["machineDeployments"].append(machine_deployment)

        utils.kube_apply_patch(cluster_resource)

    def update_nodegroups_status(
        self, context, cluster: magnum_objects.Cluster
    ) -> list[magnum_objects.NodeGroup]:
        cluster_resource = objects.Cluster.for_magnum_cluster_or_none(
            self.k8s_api, cluster
        )
        if cluster_resource is None:
            return cluster.nodegroups

        node_groups = []
        for node_group in cluster.nodegroups:
            # NOTE(mnaser): Nothing to do if the node group is in `DELETE_COMPLETE`
            #               state and skip work if it's a master node group.
            if node_group.role == "master":
                continue

            if node_group.status == fields.ClusterStatus.DELETE_COMPLETE:
                should_destroy = (
                    not node_group.is_default
                    or cluster.status == fields.ClusterStatus.DELETE_IN_PROGRESS
                )
                if should_destroy:
                    node_group.destroy()
                continue

            node_groups.append(node_group)

            md = objects.MachineDeployment.for_node_group_or_none(
                self.k8s_api, cluster, node_group
            )

            # NOTE(mnaser): If the cluster is in `DELETE_IN_PROGRESS` state, we need to
            #               wait for the `MachineDeployment` to be deleted before we can
            #               mark the node group as `DELETE_COMPLETE`.
            if (
                node_group.status == fields.ClusterStatus.DELETE_IN_PROGRESS
                and md is None
            ):
                utils.delete_worker_server_group(
                    ctx=context, cluster=cluster, node_group=node_group
                )
                node_group.status = fields.ClusterStatus.DELETE_COMPLETE
                node_group.save()
                continue

            md_is_rolled_out = md is not None and md.is_rolled_out(
                cluster_resource.obj["spec"]["topology"].get("version")
            )

            # NOTE(mnaser): If the node group is in `CREATE_IN_PROGRESS` state, we need to
            #               wait for all the machines of the `MachineDeployment` to be
            #               ready before we can mark the node group as `CREATE_COMPLETE`.
            if (
                node_group.status == fields.ClusterStatus.CREATE_IN_PROGRESS
                and md_is_rolled_out
            ):
                node_group.status = fields.ClusterStatus.CREATE_COMPLETE
                node_group.save()
                continue

            # NOTE: Nothing more to tell about a node group that is not in the
            #       cluster, such as one whose creation failed.  Looking for it
            #       below raised, and that ended the sync of the whole cluster.
            if md is None or not cluster_resource.has_machine_deployment(
                node_group.name
            ):
                continue

            # Get list of all of the OpenStackMachine objects for this node group
            machines = objects.OpenStackMachine.objects(
                self.k8s_api, namespace="magnum-system"
            ).filter(
                selector={
                    "cluster.x-k8s.io/cluster-name": cluster.stack_id,
                    "topology.cluster.x-k8s.io/deployment-name": node_group.name,
                },
            )

            # Ensure that the image ID from the spec matches all of the OpenStackMachine objects
            # for this node group
            md_spec = cluster_resource.get_machine_deployment_spec(node_group.name)
            md_variables = {
                i["name"]: i["value"] for i in md_spec["variables"]["overrides"]
            }
            image_id_match = all(
                [
                    machine.obj["spec"]["image"]["id"] == md_variables["imageUUID"]
                    for machine in machines
                ]
            )

            # Ensure that the flavor from the spec matches all of the OpenStackMachine objects
            # for this node group (while vertical resizing group)
            flavor_match = all(
                [
                    machine.obj["spec"]["flavor"] == md_variables["flavor"]
                    for machine in machines
                ]
            )

            # NOTE(mnaser): If the cluster is in `UPDATE_IN_PROGRESS` state, we need to
            #               wait for the `MachineDeployment` to match the desired state
            #               from the `Cluster` resource and for its machines to be
            #               ready, with the surplus ones gone, before we can mark the node group as `UPDATE_COMPLETE`.
            if (
                node_group.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
                and md_is_rolled_out
                and len(machines) == md.obj["spec"]["replicas"]
                and md.equals_spec(
                    cluster_resource.get_machine_deployment_spec(node_group.name)
                )
                and image_id_match
                and flavor_match
            ):
                node_group.status = fields.ClusterStatus.UPDATE_COMPLETE
                node_group.save()
                continue

        return node_groups

    @cluster_lock_wrapper
    @retry_on_conflict
    def update_nodegroup(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        """
        Update node group (primarily resize it)

        This cluster object passed to this method is already in `UPDATE_IN_PROGRESS` state
        and the node group object passed to this method is in `UPDATE_IN_PROGRESS` state
        but it's not saved.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        self._clear_empty_failure_domains(cluster)
        self._update_nodegroup(context, cluster, nodegroup)

    def _update_nodegroup(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
        flavor_id: str | None = None,
    ):
        # NOTE: The topology controller writes to the Cluster, too, such as while a
        #       previous change rolls out. Read it again and repeat after a conflict.
        for attempt in range(UPDATE_CONFLICT_RETRIES):
            try:
                return self._update_nodegroup_once(
                    context, cluster, nodegroup, flavor_id=flavor_id
                )
            except pykube.exceptions.HTTPError as e:
                if e.code != 409 or attempt == UPDATE_CONFLICT_RETRIES - 1:
                    raise
                LOG.info("Conflict while updating %s, retrying", cluster.stack_id)

    def _update_nodegroup_once(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
        flavor_id: str | None = None,
    ):
        utils.validate_nodegroup(nodegroup)

        cluster_resource = objects.Cluster.for_magnum_cluster(self.k8s_api, cluster)

        if nodegroup.role == "master":
            topology = cluster_resource.obj["spec"]["topology"]
            changed = topology["controlPlane"]["replicas"] != nodegroup.node_count
            topology["controlPlane"]["replicas"] = nodegroup.node_count

            # NOTE: Only for a request to change it.  Nobody expects that adding a
            #       node replaces the others, such as after a flavor was renamed.
            if flavor_id:
                flavor = utils.lookup_flavor(
                    clients.get_openstack_api(context), flavor_id
                )
                if cluster_resource.set_variable("controlPlaneFlavor", flavor.name):
                    changed = True
                if utils.is_control_plane_hosted(
                    cluster
                ) and cluster_resource.set_variable(
                    "hostedControlPlane", utils.get_hosted_control_plane_config(flavor)
                ):
                    changed = True

            if not changed:
                if flavor_id:
                    self._delete_failed_control_plane_machines(cluster)
                return
        else:
            utils.ensure_worker_server_group(
                ctx=context, cluster=cluster, node_group=nodegroup
            )

            current_md_spec = cluster_resource.get_machine_deployment_spec(
                nodegroup.name
            )
            target_md_spec = resources.mutate_machine_deployment(
                context,
                cluster,
                nodegroup,
                cluster_resource.get_machine_deployment_spec(nodegroup.name),
            )

            if current_md_spec == target_md_spec:
                return

            # Normal update for other changes
            cluster_resource.set_machine_deployment_spec(nodegroup.name, target_md_spec)

        utils.kube_apply_patch(cluster_resource)

        if nodegroup.role == "master" and flavor_id:
            self._delete_failed_control_plane_machines(cluster)

        nodegroup.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        nodegroup.save()

        cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        cluster.save()

    def _delete_failed_control_plane_machines(self, cluster: magnum_objects.Cluster):
        """
        Delete the control plane machines whose server could not be created.

        The control plane provider does nothing while it waits for such a machine, not
        even after a change to a flavor that works. Only the health check would delete
        it, after some time and unless auto healing is off.
        """
        machines = objects.Machine.objects(
            self.k8s_api, namespace="magnum-system"
        ).filter(
            selector={
                "cluster.x-k8s.io/cluster-name": cluster.stack_id,
                "cluster.x-k8s.io/control-plane": "",
            },
        )
        for machine in machines:
            if machine.server_failed:
                LOG.info("Deleting machine %s, it has no server", machine.name)
                machine.delete()

    @cluster_lock_wrapper
    @retry_on_conflict
    def delete_nodegroup(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        """
        Delete node group.

        The cluster resource that is passed to this method is already in `UPDATE_IN_PROGRESS`
        however the node group object passed to this method is in `DELETE_IN_PROGRESS` state
        but it's not saved.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """

        # NOTE(mnaser): We want to switch the node group to `DELETE_IN_PROGRESS` state
        #               as soon as possible to make sure that the Magnum API knows that
        #               the node group is being deleted.
        nodegroup.status = fields.ClusterStatus.DELETE_IN_PROGRESS
        nodegroup.save()

        self._clear_empty_failure_domains(cluster)
        cluster_resource = objects.Cluster.for_magnum_cluster(self.k8s_api, cluster)

        try:
            md_index = cluster_resource.get_machine_deployment_index(nodegroup.name)
        except exceptions.MachineDeploymentNotFound:
            # NOTE: Such as a node group whose creation failed before it reached
            #       the cluster.  Magnum takes any error for a failed delete, and
            #       the node group could then never be removed, so it is reported
            #       as deleted and the status sync removes it.
            utils.delete_worker_server_group(
                ctx=context, cluster=cluster, node_group=nodegroup
            )
            nodegroup.status = fields.ClusterStatus.DELETE_COMPLETE
            nodegroup.save()
            return

        # NOTE: The autoscaler goes with the last node group that it manages.
        if utils.get_node_group_auto_scaling_enabled(
            cluster, nodegroup
        ) and not utils.has_auto_scaling_node_group(cluster, ignore=nodegroup.uuid):
            resources.ClusterAutoscalerHelmRelease(self.k8s_api, cluster).delete()

        del cluster_resource.obj["spec"]["topology"]["workers"]["machineDeployments"][
            md_index
        ]

        utils.kube_apply_patch(cluster_resource)

    @cluster_status_lock_wrapper
    def get_monitor(self, context, cluster: magnum_objects.Cluster):
        return monitor.Monitor(context, cluster, driver=self)

    # def rotate_ca_certificate(self, context, cluster):
    #     raise exception.NotSupported(
    #         "'rotate_ca_certificate' is not supported by this driver.")

    def create_federation(self, context, federation):
        raise NotImplementedError()

    def update_federation(self, context, federation):
        raise NotImplementedError()

    def delete_federation(self, context, federation):
        raise NotImplementedError()


class UbuntuDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "ubuntu", "coe": "kubernetes"},
        ]


class UbuntuFocalDriver(UbuntuDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "ubuntu-focal", "coe": "kubernetes"},
        ]


class DebianDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "debian", "coe": "kubernetes"},
        ]


class FlatcarDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "flatcar", "coe": "kubernetes"},
        ]


class RockyLinuxDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "rockylinux", "coe": "kubernetes"},
        ]


class AlmaLinuxDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "almalinux", "coe": "kubernetes"},
        ]
