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

import types

import openstack.exceptions as sdk_exceptions
import pytest
from magnum.common import exception as magnum_exception
from magnum.objects import fields
from oslo_utils import fixture as timeutils_fixture

from magnum_cluster_api import driver, freeze, objects
from magnum_cluster_api.conf import CONF

STATUS = fields.ClusterStatus


class FakeCompute:
    """Servers that take one more look to stop or start."""

    def __init__(self, *servers):
        self._servers = {server.id: server for server in servers}
        self.actions = []

    def servers(self, all_projects, project_id):
        assert all_projects and project_id
        for server in self._servers.values():
            yield types.SimpleNamespace(**vars(server))
            if server.task_state:
                server.status = server.task_state
                server.task_state = None

    def _act(self, action, server_id, **values):
        self.actions.append((action, server_id))
        for key, value in values.items():
            setattr(self._servers[server_id], key, value)

    def lock_server(self, server_id):
        self._act("lock", server_id, is_locked=True)

    def unlock_server(self, server_id):
        self._act("unlock", server_id, is_locked=False)

    def stop_server(self, server_id):
        # Nobody else can start it in between.
        assert self._servers[server_id].is_locked
        self._act("stop", server_id, task_state="SHUTOFF")

    def start_server(self, server_id):
        self._act("start", server_id, task_state="ACTIVE")


def server(name, status="ACTIVE", **kwargs):
    return types.SimpleNamespace(
        **{
            "id": f"id-{name}",
            "name": name,
            "status": status,
            "power_state": 1,
            "task_state": None,
            "is_locked": False,
            **kwargs,
        }
    )


@pytest.fixture
def clock():
    with timeutils_fixture.TimeFixture() as fixture:
        yield fixture


@pytest.fixture
def capi_cluster(mocker):
    """The Cluster API object, which takes merge patches of the spec."""
    obj = {"metadata": {"name": "kube-abcde"}, "spec": {}}
    cluster = mocker.Mock(obj=obj)
    cluster.patch.side_effect = lambda body: obj["spec"].update(body["spec"])
    mocker.patch.object(
        objects.Cluster, "for_magnum_cluster_or_none", return_value=cluster
    )
    return cluster


@pytest.fixture
def autoscaler(mocker):
    return mocker.patch("magnum_cluster_api.resources.ClusterAutoscalerHelmRelease")


@pytest.fixture
def compute(mocker):
    compute = FakeCompute(
        server("kube-abcde-cp"),
        # The owner can rename a server, but not hide it.
        server("renamed", id="id-kube-abcde-worker"),
        server("unrelated"),
    )
    clients = mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    clients.return_value.compute.return_value = compute
    return compute


@pytest.fixture
def nodes(mocker):
    return mocker.patch.object(
        freeze.Freezer, "get_waiting_nodes", return_value="Waiting for nodes: a"
    )


@pytest.fixture
def cluster(mocker, cluster_obj, clock):
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.status = STATUS.CREATE_COMPLETE
    cluster_obj.freeze = None
    cluster_obj.refresh = mocker.MagicMock()
    cluster_obj.save = mocker.MagicMock()

    machines = [
        objects.OpenStackMachine(
            None,
            {
                "metadata": {"name": name, "namespace": "magnum-system"},
                "spec": {"providerID": f"openstack:///id-{name}"},
            },
        )
        for name in ("kube-abcde-cp", "kube-abcde-worker")
    ]
    cluster_obj.machines = [
        objects.Machine(
            None,
            {
                "metadata": {"name": f"machine-{name}", "namespace": "magnum-system"},
                "spec": {"infrastructureRef": {"name": name}},
                "status": {"nodeRef": {"name": name}},
            },
        )
        for name in ("kube-abcde-cp", "kube-abcde-worker")
    ]
    found = {
        objects.OpenStackMachine: machines,
        objects.Machine: cluster_obj.machines,
    }
    mocker.patch.object(freeze.Freezer, "_objects", side_effect=found.get)
    return cluster_obj


@pytest.fixture
def magnum_driver(mocker, ubuntu_driver):
    ubuntu_driver.k8s_api = mocker.Mock()
    return ubuntu_driver


def test_freeze_and_unfreeze(
    context, clock, magnum_driver, cluster, capi_cluster, compute, autoscaler, nodes
):
    magnum_driver.freeze_cluster(context, cluster, reason="unpaid")
    requested_at = cluster.freeze["at"]
    assert cluster.freeze["status"] == "FREEZING"
    assert cluster.freeze["reason"] == "unpaid"
    assert cluster.status == STATUS.UPDATE_IN_PROGRESS

    magnum_driver.update_cluster_status(context, cluster)
    assert capi_cluster.obj["spec"]["paused"] is True
    autoscaler.return_value.delete.assert_called_with()
    assert compute.actions == [
        ("lock", "id-kube-abcde-cp"),
        ("stop", "id-kube-abcde-cp"),
        ("lock", "id-kube-abcde-worker"),
        ("stop", "id-kube-abcde-worker"),
    ]
    assert cluster.status == STATUS.UPDATE_IN_PROGRESS
    assert cluster.status_reason == (
        "Waiting for servers to stop: kube-abcde-cp, renamed"
    )

    magnum_driver.update_cluster_status(context, cluster)
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.status_reason == "Waiting for servers that are being created"
    clock.advance_time_seconds(freeze.SETTLE_SECONDS)
    # Only one of the calls says that it is done.
    results = [magnum_driver.update_cluster_status(context, cluster) for _ in "ab"]
    assert results == ["freeze", None]
    assert cluster.freeze["status"] == "FROZEN"
    assert cluster.status == STATUS.UPDATE_COMPLETE
    assert cluster.status_reason is None
    assert len(compute.actions) == 4

    magnum_driver.unfreeze_cluster(context, cluster)
    assert cluster.freeze["status"] == "UNFREEZING"
    assert cluster.freeze["at"] == requested_at
    assert cluster.status == STATUS.UPDATE_IN_PROGRESS
    del compute.actions[:]
    magnum_driver.update_cluster_status(context, cluster)
    assert compute.actions == [
        ("start", "id-kube-abcde-cp"),
        ("unlock", "id-kube-abcde-cp"),
        ("start", "id-kube-abcde-worker"),
        ("unlock", "id-kube-abcde-worker"),
    ]
    assert cluster.status_reason == "Waiting for nodes: a"
    # Or the health checks would replace the nodes that aren't back yet.
    assert capi_cluster.obj["spec"]["paused"] is True

    nodes.return_value = None
    assert magnum_driver.update_cluster_status(context, cluster) == "unfreeze"
    assert capi_cluster.obj["spec"]["paused"] is False
    assert cluster.freeze is None
    assert cluster.status == STATUS.UPDATE_IN_PROGRESS
    assert len(compute.actions) == 4


def set_freeze(cluster, status, **kwargs):
    cluster.status = STATUS.UPDATE_IN_PROGRESS
    cluster.freeze = {
        "status": status,
        "at": freeze.now(),
        "changed_at": freeze.now(),
        "status_before": STATUS.CREATE_COMPLETE,
        **kwargs,
    }


def test_new_nodes_join_first(
    context, clock, magnum_driver, cluster, capi_cluster, compute, autoscaler
):
    cluster.machines[0].obj["status"] = {}
    set_freeze(cluster, "FREEZING")
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.status == STATUS.UPDATE_IN_PROGRESS
    assert cluster.status_reason == (
        "Waiting for new nodes to join first: kube-abcde-cp"
    )
    assert compute.actions == []
    capi_cluster.patch.assert_not_called()

    # This one never joins.
    clock.advance_time_seconds(freeze.JOIN_SECONDS)
    magnum_driver.update_cluster_status(context, cluster)
    assert capi_cluster.obj["spec"]["paused"] is True
    assert ("stop", "id-kube-abcde-cp") in compute.actions


def test_machine_without_server_is_not_waited_for(
    context, magnum_driver, cluster, capi_cluster, compute, autoscaler
):
    cluster.machines[0].obj["status"] = {}
    cluster.machines[0].obj["spec"]["infrastructureRef"]["name"] = "kube-abcde-none"
    set_freeze(cluster, "FREEZING")
    magnum_driver.update_cluster_status(context, cluster)
    assert capi_cluster.obj["spec"]["paused"] is True


def test_status_reason_right_after_the_freeze(
    mocker, context, magnum_driver, cluster, capi_cluster, autoscaler
):
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api"
    ).return_value.compute.return_value = FakeCompute()
    set_freeze(cluster, "FROZEN")
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.status_reason is None


def test_frozen_cluster_is_kept_frozen(
    context, magnum_driver, cluster, capi_cluster, compute, autoscaler
):
    set_freeze(cluster, "FROZEN")
    cluster.status = STATUS.UPDATE_COMPLETE

    magnum_driver.update_cluster_status(context, cluster)

    assert ("stop", "id-kube-abcde-cp") in compute.actions
    assert ("stop", "id-unrelated") not in compute.actions
    assert cluster.freeze["status"] == "FROZEN"
    assert cluster.status == STATUS.UPDATE_COMPLETE
    autoscaler.assert_not_called()


def test_repeated_requests(context, clock, magnum_driver, cluster):
    magnum_driver.unfreeze_cluster(context, cluster)
    assert not cluster.freeze
    assert cluster.status == STATUS.CREATE_COMPLETE

    magnum_driver.freeze_cluster(context, cluster, reason="unpaid")
    before = dict(cluster.freeze)
    clock.advance_time_seconds(60)
    magnum_driver.freeze_cluster(context, cluster, reason="other")
    assert cluster.freeze == before

    magnum_driver.unfreeze_cluster(context, cluster)
    magnum_driver.freeze_cluster(context, cluster)
    assert cluster.freeze["status"] == "FREEZING"
    assert cluster.freeze["at"] != before["at"]
    assert cluster.freeze["status_before"] == STATUS.CREATE_COMPLETE


@pytest.mark.skipif(
    not hasattr(magnum_exception, "ClusterFreezeNotAllowed"),
    reason="needs Magnum with the freeze API",
)
@pytest.mark.parametrize("method", ["freeze_cluster", "unfreeze_cluster"])
def test_deleted_while_waiting_for_the_lock(context, magnum_driver, cluster, method):
    cluster.refresh.side_effect = lambda: setattr(
        cluster, "status", STATUS.DELETE_IN_PROGRESS
    )
    with pytest.raises(magnum_exception.ClusterFreezeNotAllowed):
        getattr(magnum_driver, method)(context, cluster)
    assert not cluster.freeze


def test_cluster_that_is_being_deleted_is_not_paused(
    context, magnum_driver, cluster, capi_cluster, compute, autoscaler
):
    set_freeze(cluster, "FREEZING")
    capi_cluster.obj["metadata"]["deletionTimestamp"] = "2026-12-12T10:00:00Z"

    magnum_driver.update_cluster_status(context, cluster)

    capi_cluster.patch.assert_not_called()
    assert compute.actions == []


def test_error_is_shown_and_tried_again(
    mocker, context, magnum_driver, cluster, capi_cluster, compute, autoscaler
):
    set_freeze(cluster, "FREEZING")
    mocker.patch.object(compute, "servers", side_effect=Exception("no answer"))
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.status == STATUS.UPDATE_IN_PROGRESS
    assert cluster.status_reason == "no answer"
    assert cluster.freeze["status"] == "FREEZING"


def test_busy_server(mocker, context, clock, magnum_driver, cluster, capi_cluster):
    compute = FakeCompute(server("kube-abcde-cp", "SHUTOFF"))
    mocker.patch.object(
        compute, "lock_server", side_effect=sdk_exceptions.ConflictException("busy")
    )
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api"
    ).return_value.compute.return_value = compute
    mocker.patch("magnum_cluster_api.resources.ClusterAutoscalerHelmRelease")
    set_freeze(cluster, "FREEZING")
    clock.advance_time_seconds(freeze.SETTLE_SECONDS)

    magnum_driver.update_cluster_status(context, cluster)

    assert cluster.freeze["status"] == "FREEZING"
    assert cluster.status_reason == "Waiting for servers to be locked"


def test_many_servers_take_more_than_one_call(
    mocker, context, magnum_driver, cluster, capi_cluster, compute, autoscaler
):
    set_freeze(cluster, "FREEZING")
    mocker.patch.object(freeze, "MAX_SECONDS", -1)
    magnum_driver.update_cluster_status(context, cluster)
    assert compute.actions == []
    assert cluster.freeze["status"] == "FREEZING"


@pytest.mark.parametrize(
    "status,power_state,halted",
    [
        ("ACTIVE", 1, False),
        ("RESCUE", 1, False),
        ("BUILD", 0, False),
        ("ERROR", 1, False),
        ("ERROR", 4, True),
        ("ERROR", 0, True),
        ("SHUTOFF", 4, True),
        ("SHELVED_OFFLOADED", 4, True),
    ],
)
def test_is_halted(status, power_state, halted):
    assert freeze._is_halted(server("a", status, power_state=power_state)) is halted


def test_unfreeze_timeout(
    context, clock, magnum_driver, cluster, capi_cluster, compute, nodes
):
    set_freeze(cluster, "UNFREEZING")
    capi_cluster.obj["spec"]["paused"] = True
    clock.advance_time_seconds(CONF.freeze.unfreeze_timeout - 1)
    magnum_driver.update_cluster_status(context, cluster)
    assert capi_cluster.obj["spec"]["paused"] is True

    clock.advance_time_seconds(1)
    magnum_driver.update_cluster_status(context, cluster)
    assert capi_cluster.obj["spec"]["paused"] is False
    assert cluster.freeze is None


def test_failed_cluster_is_failed_again(mocker, context, magnum_driver, cluster):
    mocker.patch.object(
        objects.Cluster, "for_magnum_cluster_or_none", return_value=None
    )
    cluster.status = STATUS.CREATE_FAILED
    cluster.status_reason = "no such flavor"
    magnum_driver.freeze_cluster(context, cluster)
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.freeze["status"] == "FROZEN"

    magnum_driver.unfreeze_cluster(context, cluster)
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.freeze is None
    assert cluster.status == STATUS.CREATE_FAILED
    assert cluster.status_reason == "no such flavor"


def test_cluster_whose_creation_is_on_its_way(mocker, context, magnum_driver, cluster):
    mocker.patch.object(
        objects.Cluster, "for_magnum_cluster_or_none", return_value=None
    )
    cluster.status = STATUS.CREATE_IN_PROGRESS
    magnum_driver.freeze_cluster(context, cluster)
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.freeze["status"] == "FREEZING"

    cluster.status = STATUS.CREATE_FAILED
    cluster.status_reason = "no such flavor"
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.freeze["status"] == "FROZEN"
    assert cluster.freeze["status_before"] == STATUS.CREATE_FAILED


@pytest.fixture
def hosted(mocker, cluster):
    obj = {
        "spec": {"controlPlane": {"deployment": {"replicas": 3}}},
        "status": {"kubernetesResources": {"deployment": {"replicas": 3}}},
    }
    cluster.labels["control_plane_provider"] = "kamaji"
    control_plane = objects.TenantControlPlane(None, obj)
    control_plane.patch = mocker.Mock(side_effect=obj.update)
    mocker.patch.object(
        objects.TenantControlPlane, "objects"
    ).return_value.get_or_none.return_value = control_plane
    mocker.patch("magnum_cluster_api.resources.get_control_plane").return_value.obj = {
        "spec": {"replicas": 3}
    }
    return control_plane


def test_hosted_control_plane(
    context, clock, magnum_driver, cluster, hosted, capi_cluster, compute, autoscaler
):
    set_freeze(cluster, "FREEZING")
    clock.advance_time_seconds(freeze.SETTLE_SECONDS)
    for _ in range(3):
        magnum_driver.update_cluster_status(context, cluster)
    assert hosted.replicas == 0
    assert cluster.status_reason == "Waiting for 3 control plane pods to stop"
    hosted.patch.assert_called_once()

    hosted.obj["status"]["kubernetesResources"]["deployment"] = {}
    magnum_driver.update_cluster_status(context, cluster)
    assert cluster.freeze["status"] == "FROZEN"

    set_freeze(cluster, "UNFREEZING")
    magnum_driver.update_cluster_status(context, cluster)
    assert hosted.replicas == 3


@pytest.mark.parametrize("frozen", [True, False])
def test_delete(mocker, context, magnum_driver, cluster, capi_cluster, compute, frozen):
    calls = []
    mocker.patch("magnum_cluster_api.utils.delete_loadbalancers")
    mocker.patch("magnum_cluster_api.utils.delete_ingress_secrets")
    mocker.patch("magnum_cluster_api.resources.ClusterAutoscalerHelmRelease")
    magnum_driver._kube_client = mocker.Mock()
    magnum_driver.rust_driver = mocker.Mock()
    mocker.patch("magnum_cluster_api.resources.Cluster").return_value.delete = (
        lambda: calls.append(("delete", capi_cluster.obj["spec"].get("paused")))
    )
    if frozen:
        set_freeze(cluster, "FROZEN")
        capi_cluster.obj["spec"]["paused"] = True
        for item in compute._servers.values():
            item.is_locked = True

    magnum_driver.delete_cluster(context, cluster)

    # It is never active again before it is deleted.
    assert calls == [("delete", True if frozen else None)]
    if frozen:
        assert capi_cluster.obj["spec"]["paused"] is False
        assert cluster.freeze is None
        assert compute.actions == [
            ("unlock", "id-kube-abcde-cp"),
            ("unlock", "id-kube-abcde-worker"),
        ]
    else:
        capi_cluster.patch.assert_not_called()
        assert compute.actions == []


def test_deletion_goes_on_as_usual(mocker, context, magnum_driver, cluster):
    set_freeze(cluster, "FROZEN")
    cluster.status = STATUS.DELETE_IN_PROGRESS
    step = mocker.patch.object(driver.BaseDriver, "_take_freeze_step")
    mocker.patch.object(
        driver.BaseDriver, "update_cluster_control_plane_status", side_effect=KeyError
    )
    with pytest.raises(KeyError):
        magnum_driver.update_cluster_status(context, cluster)
    step.assert_not_called()


def test_waiting_nodes(mocker, clock, cluster):
    def make(kind, name, **obj):
        return kind(None, {"metadata": {"name": name}, **obj})

    def node(name, ready):
        conditions = [{"type": "Ready", "status": ready}]
        return make(objects.pykube.Node, name, status={"conditions": conditions})

    def lease(name, time):
        return make(objects.Lease, name, spec={"renewTime": time})

    set_freeze(cluster, "UNFREEZING", changed_at="2026-12-12T10:00:00Z")
    machines = [
        make(objects.Machine, name, status={"nodeRef": {"name": name}})
        for name in ("good", "unknown", "stale", "gone")
    ] + [make(objects.Machine, "never-joined", status={})]
    mocker.patch.object(freeze.Freezer, "_objects", return_value=machines)
    freezer = freeze.Freezer(None, cluster)

    api = mocker.patch.object(freezer, "_get_tenant_api", side_effect=OSError)
    assert freezer.get_waiting_nodes() == "Waiting for the Kubernetes API"

    api.side_effect = None
    after, before = "2026-12-12T10:00:01.000000Z", "2026-12-12T09:59:59.000000Z"
    nodes = mocker.patch.object(objects.pykube.Node, "objects")
    nodes.return_value = [
        node("good", "True"),
        node("unknown", "Unknown"),
        node("stale", "True"),
    ]
    leases = mocker.patch.object(objects.Lease, "objects")
    leases.return_value = [
        lease("good", after),
        lease("unknown", after),
        lease("stale", before),
    ]
    assert freezer.get_waiting_nodes() == "Waiting for nodes: gone, stale, unknown"

    machines[1:4] = []
    assert freezer.get_waiting_nodes() is None
