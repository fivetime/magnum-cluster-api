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

import pytest
from magnum.objects import fields
from magnum.tests.unit.objects import utils as magnum_test_utils
from openstack.compute.v2 import flavor as sdk_flavor

from magnum_cluster_api import (
    driver,
    exceptions,
    magnum_cluster_api,
    objects,
    resources,
    utils,
)
from magnum_cluster_api.conf import CONF

HOSTED = {"control_plane_provider": "kamaji", "kube_tag": "v1.36.7"}


@pytest.fixture
def kamaji():
    CONF.set_override("enabled", True, group="kamaji")
    CONF.set_override("max_kubernetes_version", "v1.36", group="kamaji")
    yield
    CONF.clear_override("enabled", group="kamaji")
    CONF.clear_override("max_kubernetes_version", group="kamaji")


@pytest.mark.parametrize("labels", [None, {}, {"control_plane_provider": "kubeadm"}])
def test_kubeadm_control_plane_is_always_allowed(labels):
    utils.validate_control_plane_provider(labels)


def test_hosted_control_plane_is_off_by_default():
    with pytest.raises(exceptions.HostedControlPlaneDisabled):
        utils.validate_control_plane_provider(HOSTED)


def test_existing_hosted_control_plane_can_be_upgraded_when_off():
    utils.validate_control_plane_provider(HOSTED, new=False)


def test_unknown_control_plane_provider(kamaji):
    with pytest.raises(exceptions.InvalidControlPlaneProvider):
        utils.validate_control_plane_provider({"control_plane_provider": "Kamaji"})


@pytest.mark.parametrize(
    "labels",
    [
        {"audit_log_enabled": "true"},
        {"keystone_auth_enabled": "True"},
        {"kubelet_serving_cert_verification_enabled": "true"},
        {"api_server_floating_ip": "192.0.2.1"},
        {"control_plane_availability_zones": "az1,az2"},
        {"etcd_volume_size": "10"},
    ],
    ids=lambda labels: next(iter(labels)),
)
def test_hosted_control_plane_refuses_labels_without_effect(kamaji, labels):
    with pytest.raises(exceptions.UnsupportedHostedControlPlaneLabel):
        utils.validate_control_plane_provider({**HOSTED, **labels})


def test_hosted_control_plane_accepts_labels_that_turn_it_off(kamaji):
    utils.validate_control_plane_provider(
        {**HOSTED, "keystone_auth_enabled": "false", "etcd_volume_size": "0"}
    )


@pytest.mark.parametrize(
    "kube_tag,allowed",
    [("v1.35.9", True), ("v1.36.7", True), ("v1.37.0", False), ("v1.37.3", False)],
)
def test_hosted_control_plane_version_limit(kamaji, kube_tag, allowed):
    labels = {**HOSTED, "kube_tag": kube_tag}
    if allowed:
        utils.validate_control_plane_provider(labels)
        return
    with pytest.raises(exceptions.UnsupportedHostedControlPlaneVersion):
        utils.validate_control_plane_provider(labels)


def test_upgrade_checks_version_against_provider_of_cluster(mocker, kamaji):
    drv = driver.UbuntuDriver()
    template = mocker.Mock(network_driver="calico", labels={"kube_tag": "v1.37.3"})

    drv.validate_cluster_upgrade(
        None, mocker.Mock(labels={"kube_tag": "v1.36.7"}), template, 1, None
    )
    with pytest.raises(exceptions.UnsupportedHostedControlPlaneVersion):
        drv.validate_cluster_upgrade(
            None, mocker.Mock(labels=HOSTED), template, 1, None
        )


def test_keystone_auth_needs_control_plane_nodes(mocker):
    assert utils.get_keystone_auth_enabled(mocker.Mock(labels={})) is True
    assert utils.get_keystone_auth_enabled(mocker.Mock(labels=HOSTED)) is False


@pytest.mark.parametrize("labels,expected", [({}, False), (HOSTED, True)])
def test_hosted_control_plane_gets_authority_under_kamaji_keys(
    context, mocker, labels, expected
):
    cluster = magnum_test_utils.get_test_cluster(
        context, labels=labels, ca_cert_ref="ref"
    )
    mocker.patch(
        "magnum.conductor.handlers.common.cert_manager.get_cluster_ca_certificate"
    ).return_value.get_certificate.return_value = "certificate"
    mocker.patch("magnum.common.x509.operations.decrypt_key", return_value="key")

    data = resources.ApiCertificateAuthoritySecret(
        context, None, None, cluster
    ).get_object()["stringData"]

    assert data["tls.crt"] == "certificate"
    assert data["tls.key"] == "key"
    # Byte for byte what Kamaji writes to its kubeconfigs.
    assert (data.get("ca.crt") == "certificate\n") is expected
    assert (data.get("ca.key") == "key") is expected


@pytest.fixture
def capi_cluster(context, mocker):
    def build(labels, **kwargs):
        cluster = magnum_test_utils.get_test_cluster(
            context, labels=labels, keypair="key", **kwargs
        )
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context, network_driver="calico", cluster_distro="ubuntu"
        )
        mocker.patch.object(
            type(cluster),
            "default_ng_master",
            mocker.Mock(image_id="image", role="master", node_count=3),
        )
        mocker.patch.object(type(cluster), "master_count", 3)
        mocker.patch.object(type(cluster), "flavor_id", "flavor")
        mocker.patch.object(type(cluster), "master_flavor_id", "flavor")
        mocker.patch("magnum_cluster_api.clients.get_openstack_api")
        mocker.patch(
            "magnum_cluster_api.resources.generate_machine_deployments_for_cluster",
            return_value=[],
        )
        for name in ("get_external_network_id", "get_fixed_subnet_id"):
            mocker.patch(f"magnum.common.neutron.{name}", return_value="id")
        for name in ("lookup_flavor", "get_fixed_network_id", "get_node_bootstrap"):
            mocker.patch(f"magnum_cluster_api.utils.{name}")
        mocker.patch("magnum_cluster_api.utils.lookup_image", return_value={})
        mocker.patch(
            "magnum_cluster_api.integrations.cinder.get_default_boot_volume_type"
        )
        server_group = mocker.patch(
            "magnum_cluster_api.utils.ensure_controlplane_server_group",
            return_value="group",
        )
        rust_driver = mocker.Mock()
        rust_driver.resolve_immutable_fields = lambda _name, _labels, v: v

        obj = resources.Cluster(context, None, None, cluster, rust_driver).get_object()
        topology = obj["spec"]["topology"]
        variables = {v["name"]: v["value"] for v in topology["variables"]}
        return topology, variables, server_group

    return build


def test_cluster_with_hosted_control_plane(capi_cluster):
    topology, variables, server_group = capi_cluster(HOSTED, master_lb_enabled=True)

    assert topology["class"] == magnum_cluster_api.KAMAJI_CLUSTER_CLASS_NAME
    assert topology["controlPlane"]["replicas"] == 3
    assert "machineHealthCheck" not in topology["controlPlane"]
    assert variables["apiServerLoadBalancer"] == {"enabled": False}
    assert variables["disableAPIServerFloatingIP"] is True
    assert variables["disableAPIServerFloatingIPManaged"] is True
    assert variables["enableKeystoneAuth"] is False
    assert variables["serverGroupId"] == ""
    assert variables["hostedControlPlane"]["dataStoreName"] == "default"
    assert variables["hostedControlPlane"]["apiServerResources"] == {
        "requests": {"cpu": "100m", "memory": "512Mi"},
        "limits": {"cpu": "2", "memory": "2Gi"},
    }
    server_group.assert_not_called()


def test_cluster_with_kubeadm_control_plane(capi_cluster):
    topology, variables, _ = capi_cluster(
        {"kube_tag": "v1.36.7"}, master_lb_enabled=True
    )

    assert topology["class"] == magnum_cluster_api.CLUSTER_CLASS_NAME
    assert topology["controlPlane"]["machineHealthCheck"] == {"enable": True}
    assert variables["apiServerLoadBalancer"] == {"enabled": True}
    assert variables["disableAPIServerFloatingIP"] is False
    assert variables["enableKeystoneAuth"] is True
    assert variables["serverGroupId"] == "group"
    assert "hostedControlPlane" not in variables


@pytest.mark.parametrize(
    "spec_version,status,observed,expected",
    [
        ("v1.36.7", {}, 2, "CREATE_COMPLETE"),
        ("v1.36.7", {"ready": False}, 2, "CREATE_IN_PROGRESS"),
        ("v1.36.7", {"upToDateReplicas": 1}, 2, "CREATE_IN_PROGRESS"),
        ("v1.36.7", {"version": "v1.36.3"}, 2, "CREATE_IN_PROGRESS"),
        ("v1.36.3", {}, 2, "CREATE_IN_PROGRESS"),
        ("v1.36.7", {}, 1, "CREATE_IN_PROGRESS"),
    ],
)
@pytest.mark.parametrize("same_resources", [True, False])
def test_hosted_control_plane_status(
    context, mocker, spec_version, status, observed, expected, same_resources
):
    if not same_resources:
        # The topology controller did not hand them down yet
        expected = "CREATE_IN_PROGRESS"
    api_server_resources = {"limits": {"cpu": "4"}}
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    cluster = mocker.Mock(labels=HOSTED)
    cluster.default_ng_master = mocker.Mock(
        node_count=3, status=fields.ClusterStatus.CREATE_IN_PROGRESS
    )
    mocker.patch(
        "magnum_cluster_api.objects.Cluster.for_magnum_cluster_or_none",
        return_value=objects.Cluster(
            None,
            {
                "spec": {
                    "topology": {
                        "version": "v1.36.7",
                        "variables": [
                            {
                                "name": "hostedControlPlane",
                                "value": {"apiServerResources": api_server_resources},
                            }
                        ],
                    }
                }
            },
        ),
    )
    control_planes = mocker.patch(
        "magnum_cluster_api.objects.KamajiControlPlane.objects"
    )
    control_planes.return_value.filter.return_value = [
        objects.KamajiControlPlane(
            None,
            {
                "metadata": {"generation": 2},
                "spec": {
                    "version": spec_version,
                    "apiServer": {
                        "resources": api_server_resources if same_resources else {}
                    },
                },
                "status": {
                    "ready": True,
                    "version": "v1.36.7",
                    "replicas": 3,
                    "upToDateReplicas": 3,
                    "readyReplicas": 3,
                    "conditions": [
                        {"type": "Available", "observedGeneration": observed}
                    ],
                    **status,
                },
            },
        )
    ]

    drv.update_cluster_control_plane_status(context, cluster)

    assert cluster.default_ng_master.status == expected


@pytest.mark.parametrize(
    "quantity,expected",
    [("2", 2), ("0.5", 0.5), ("100m", 0.1), ("512Mi", 2**29), ("1G", 10**9)],
)
def test_parse_quantity(quantity, expected):
    assert float(utils.parse_quantity(quantity)) == expected


@pytest.mark.parametrize(
    "resource,quantity,expected",
    [
        ("cpu", "4000m", "4"),
        ("cpu", "1500m", "1500m"),
        ("cpu", "0.0001", "1m"),
        ("memory", "8192Mi", "8Gi"),
        ("memory", "1536Mi", "1536Mi"),
        ("memory", "2048Gi", "2Ti"),
        ("memory", "1M", "1Mi"),
    ],
)
def test_format_quantity(resource, quantity, expected):
    assert utils.format_quantity(resource, utils.parse_quantity(quantity)) == expected


def test_parse_quantity_invalid():
    with pytest.raises(ValueError):
        utils.parse_quantity("2 GB")


@pytest.mark.parametrize(
    "enabled,vcpus,ram,expected",
    [
        (False, 4, 8192, ("100m", "512Mi", "2", "2Gi", "1", "512Mi")),
        (True, 4, 8192, ("200m", "2Gi", "4", "8Gi", "2", "2Gi")),
        # Only the memory grows
        (True, 2, 4096, ("100m", "1Gi", "2", "4Gi", "1", "1Gi")),
        # The configuration is the minimum
        (True, 1, 1024, ("100m", "512Mi", "2", "2Gi", "1", "512Mi")),
    ],
)
def test_hosted_control_plane_scales_with_flavor(enabled, vcpus, ram, expected):
    CONF.set_override("scale_with_master_flavor", enabled, group="kamaji")
    try:
        config = utils.get_hosted_control_plane_config(
            sdk_flavor.Flavor(vcpus=vcpus, ram=ram)
        )
    finally:
        CONF.clear_override("scale_with_master_flavor", group="kamaji")

    api_server = config["apiServerResources"]
    assert (
        api_server["requests"]["cpu"],
        api_server["requests"]["memory"],
        api_server["limits"]["cpu"],
        api_server["limits"]["memory"],
        config["controllerManagerResources"]["limits"]["cpu"],
        config["schedulerResources"]["limits"]["memory"],
    ) == expected
