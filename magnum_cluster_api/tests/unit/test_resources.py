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

import subprocess
from unittest import mock

import pytest
import yaml
from magnum.objects import fields
from magnum.tests.unit.objects import utils
from openstack.compute.v2 import flavor as sdk_flavor  # type: ignore

from magnum_cluster_api import resources


def test_generate_machine_deployments_for_cluster_with_deleting_node_group(
    context, mocker
):
    cluster_template = mocker.Mock()
    cluster_template.labels = {"kube_tag": "v1.26.2"}

    cluster = mocker.Mock()
    cluster.cluster_template = cluster_template
    cluster.labels = {}
    cluster.nodegroups = [
        mocker.Mock(
            name="creating-worker",
            status=fields.ClusterStatus.CREATE_IN_PROGRESS,
            labels={},
        ),
        mocker.Mock(
            name="created-worker",
            status=fields.ClusterStatus.CREATE_COMPLETE,
            labels={},
        ),
        mocker.Mock(
            name="deleting-worker",
            status=fields.ClusterStatus.DELETE_IN_PROGRESS,
            labels={},
        ),
        mocker.Mock(
            name="deleted-worker",
            status=fields.ClusterStatus.DELETE_COMPLETE,
            labels={},
        ),
    ]

    cluster_get_by_uuid = mocker.patch("magnum.objects.Cluster.get_by_uuid")
    cluster_get_by_uuid.return_value = cluster

    mock_get_default_boot_volume_type = mocker.patch(
        "magnum_cluster_api.integrations.cinder.get_default_boot_volume_type"
    )
    mock_get_default_boot_volume_type.return_value = "foo"

    mock_lookup_image = mocker.patch("magnum_cluster_api.utils.lookup_image")
    mock_lookup_image.return_value = {"id": "foo"}

    mock_lookup_flavor = mocker.patch("magnum_cluster_api.utils.lookup_flavor")
    mock_lookup_flavor.return_value = sdk_flavor.Flavor(
        name="fake-flavor", disk=10, ram=1024, vcpus=1
    )

    mock_ensure_worker_server_group = mocker.patch(
        "magnum_cluster_api.utils.ensure_worker_server_group"
    )
    mock_ensure_worker_server_group.return_value = "foo"

    mds = resources.generate_machine_deployments_for_cluster(
        context,
        cluster,
    )

    assert len(mds) == 2


@pytest.mark.parametrize(
    "auto_scaling_enabled",
    [True, False, None],
    ids=lambda x: f"auto_scaling_enabled={x}",
)
@pytest.mark.parametrize(
    "auto_healing_enabled",
    [True, False, None],
    ids=lambda x: f"auto_healing_enabled={x}",
)
class TestExistingMutateMachineDeployment:
    @pytest.fixture(autouse=True)
    def setup(self, auto_scaling_enabled, auto_healing_enabled, context, mocker):
        self.cluster = utils.get_test_cluster(context, labels={})
        if auto_scaling_enabled is not None:
            self.cluster.labels["auto_scaling_enabled"] = str(auto_scaling_enabled)

        if auto_healing_enabled is not None:
            self.cluster.labels["auto_healing_enabled"] = str(auto_healing_enabled)

        self.node_group = utils.get_test_nodegroup(context, labels={})
        if auto_scaling_enabled is not None:
            self.node_group.min_node_count = 1
            self.node_group.max_node_count = 3

        mock_lookup_image = mocker.patch("magnum_cluster_api.utils.lookup_image")
        mock_lookup_image.return_value = {"id": "foo"}

        mock_lookup_flavor = mocker.patch("magnum_cluster_api.utils.lookup_flavor")
        mock_lookup_flavor.return_value = sdk_flavor.Flavor(
            name="fake-flavor", disk=10, ram=1024, vcpus=1
        )

    def _assert_no_mutations(self, md):
        assert md["name"] == self.node_group.name
        assert "class" not in md

    def _assert_common_machine_deployment_values(self, md):
        assert md["name"] == self.node_group.name
        assert md["metadata"]["labels"] == {
            f"node-role.kubernetes.io/{self.node_group.role}": "",
            "node.cluster.x-k8s.io/nodegroup": self.node_group.name,
        }
        assert (
            md["nodeVolumeDetachTimeout"]
            == resources.CLUSTER_CLASS_NODE_VOLUME_DETACH_TIMEOUT
        )

    def test_mutate_machine_deployment(self, context, auto_scaling_enabled):
        md = resources.mutate_machine_deployment(
            context,
            self.cluster,
            self.node_group,
            {
                "name": self.node_group.name,
            },
        )

        self._assert_common_machine_deployment_values(md)
        self._assert_no_mutations(md)

        if auto_scaling_enabled:
            assert "replicas" not in md
            assert md["metadata"]["annotations"][
                resources.AUTOSCALE_ANNOTATION_MIN
            ] == str(self.node_group.min_node_count)
            assert md["metadata"]["annotations"][
                resources.AUTOSCALE_ANNOTATION_MAX
            ] == str(self.node_group.max_node_count)
            assert md["metadata"]["annotations"][
                "capacity.cluster-autoscaler.kubernetes.io/labels"
            ] == (
                f"node-role.kubernetes.io/{self.node_group.role}=,"
                f"node.cluster.x-k8s.io/nodegroup={self.node_group.name}"
            )
        else:
            assert md["replicas"] == self.node_group.node_count
            assert md["metadata"]["annotations"] == {}

    def test_mutate_machine_deployment_removes_empty_failure_domain(self, context):
        md = resources.mutate_machine_deployment(
            context,
            self.cluster,
            self.node_group,
            {
                "name": self.node_group.name,
                "failureDomain": "",
            },
        )

        assert "failureDomain" not in md

    def test_mutate_machine_deployment_updates_empty_failure_domain(self, context):
        self.node_group.labels["availability_zone"] = "nova"

        md = resources.mutate_machine_deployment(
            context,
            self.cluster,
            self.node_group,
            {
                "name": self.node_group.name,
                "failureDomain": "",
            },
        )

        assert md["failureDomain"] == "nova"


def _patch_new_machine_deployment_dependencies(mocker):
    mocker.patch("magnum_cluster_api.utils.lookup_image", return_value={"id": "foo"})
    mocker.patch(
        "magnum_cluster_api.utils.lookup_flavor",
        return_value=sdk_flavor.Flavor(name="bm-flavor", disk=0, ram=4096, vcpus=4),
    )
    mocker.patch(
        "magnum_cluster_api.integrations.cinder.get_default_boot_volume_type",
        return_value="rbd1",
    )
    mocker.patch(
        "magnum_cluster_api.utils.ensure_worker_server_group",
        return_value="server-group",
    )


def test_new_machine_deployment_omits_unset_failure_domain(context, mocker):
    cluster = utils.get_test_cluster(context, labels={})
    node_group = utils.get_test_nodegroup(context, labels={})
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    assert "failureDomain" not in md


def test_new_machine_deployment_omits_replicas_when_autoscaling_enabled(
    context, mocker
):
    cluster = utils.get_test_cluster(context, labels={"auto_scaling_enabled": "true"})
    node_group = utils.get_test_nodegroup(context, labels={})
    node_group.min_node_count = 1
    node_group.max_node_count = 3
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    assert "replicas" not in md


def test_new_machine_deployment_sets_failure_domain(context, mocker):
    cluster = utils.get_test_cluster(context, labels={})
    node_group = utils.get_test_nodegroup(
        context,
        labels={"availability_zone": "nova"},
    )
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    assert md["failureDomain"] == "nova"


class TestCloudProviderClusterResourcesSecretVolumeBindingMode:
    @pytest.fixture(autouse=True)
    def setup(self, context, mocker):
        self.context = context

        volume_type = mock.MagicMock()
        volume_type.name = "standard"

        mock_osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api")
        mock_osc.return_value.list_volume_types.return_value = [volume_type]
        mock_osc.return_value.get_default_volume_type.return_value.name = "other"

        mocker.patch(
            "magnum_cluster_api.integrations.cinder.is_enabled", return_value=True
        )
        mocker.patch(
            "magnum_cluster_api.integrations.manila.is_enabled", return_value=False
        )
        mocker.patch(
            "magnum_cluster_api.magnum_cluster_api.Driver"
            ".get_cloud_provider_cluster_resource_secret_data",
            return_value={},
        )
        mocker.patch(
            "magnum_cluster_api.magnum_cluster_api.Driver"
            ".get_cinder_csi_cluster_resource_secret_data",
            return_value={},
        )
        mocker.patch(
            "magnum_cluster_api.utils.generate_cloud_controller_manager_config",
            return_value="",
        )
        mocker.patch("magnum.common.utils.get_openstack_ca", return_value="")

    def _get_storage_class(self, cluster_labels):
        cluster = mock.MagicMock()
        cluster.labels = cluster_labels

        secret = resources.CloudProviderClusterResourcesSecret(
            self.context,
            mock.MagicMock(),
            mock.MagicMock(),
            cluster,
        )
        obj = secret.get_object()
        sc_yaml = obj["stringData"]["storageclass-block-standard.yaml"]
        return yaml.safe_load(sc_yaml)

    def test_default_is_immediate(self):
        sc = self._get_storage_class({})
        assert sc["volumeBindingMode"] == "Immediate"

    def test_label_overrides_binding_mode(self):
        sc = self._get_storage_class(
            {"cinder_csi_volume_binding_mode": "WaitForFirstConsumer"}
        )
        assert sc["volumeBindingMode"] == "WaitForFirstConsumer"

    def test_label_is_case_insensitive(self):
        sc = self._get_storage_class(
            {"cinder_csi_volume_binding_mode": "waitforfirstconsumer"}
        )
        assert sc["volumeBindingMode"] == "WaitForFirstConsumer"

    def test_unknown_label_value_falls_back_to_immediate(self):
        sc = self._get_storage_class({"cinder_csi_volume_binding_mode": "Delayed"})
        assert sc["volumeBindingMode"] == "Immediate"


class TestCloudProviderClusterResourcesSecretManila:
    @pytest.fixture(autouse=True)
    def setup(self, context, mocker):
        self.context = context

        share_types = []
        for name in ("plain", "tls_type"):
            share_type = mock.MagicMock(extra_specs={})
            share_type.name = name
            share_types.append(share_type)

        osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api")
        osc.return_value.manila.return_value.share_types.list.return_value = share_types

        mocker.patch(
            "magnum_cluster_api.integrations.cinder.is_enabled", return_value=False
        )
        mocker.patch(
            "magnum_cluster_api.integrations.manila.is_enabled", return_value=True
        )
        driver = "magnum_cluster_api.magnum_cluster_api.Driver"
        mocker.patch(
            f"{driver}.get_cloud_provider_cluster_resource_secret_data",
            return_value={},
        )
        self.addon = mocker.patch(
            f"{driver}.get_manila_csi_cluster_resource_secret_data", return_value={}
        )
        for function in (
            "generate_cloud_controller_manager_config",
            "generate_manila_csi_cloud_config",
        ):
            mocker.patch(f"magnum_cluster_api.utils.{function}", return_value="")
        mocker.patch("magnum.common.utils.get_openstack_ca", return_value="")

    def _get_storage_classes(self):
        cluster = mock.MagicMock(labels={})
        data = resources.CloudProviderClusterResourcesSecret(
            self.context, mock.MagicMock(), mock.MagicMock(), cluster
        ).get_object()["stringData"]
        classes = [
            yaml.safe_load(v) for k, v in data.items() if k.startswith("storageclass-")
        ]
        return {c["metadata"]["name"]: c for c in classes}

    def test_without_client_certificates(self):
        classes = self._get_storage_classes()

        assert sorted(classes) == ["share-plain", "share-tls-type"]
        for storage_class in classes.values():
            assert "nfs-accessType" not in storage_class["parameters"]
            assert "mountOptions" not in storage_class
        self.addon.assert_called_once_with(
            mock.ANY,
            client_certificate_image_repository=None,
            client_certificate_image_tag=None,
        )

    def test_with_client_certificates(self):
        resources.CONF.set_override(
            "client_certificate_share_types", ["tls_type"], group="manila_csi"
        )
        try:
            classes = self._get_storage_classes()
        finally:
            resources.CONF.clear_override(
                "client_certificate_share_types", group="manila_csi"
            )

        assert list(classes) == ["share-tls-type-cert"]
        storage_class = classes["share-tls-type-cert"]
        assert storage_class["parameters"]["type"] == "tls_type"
        assert storage_class["parameters"]["nfs-accessType"] == "cert"
        assert storage_class["mountOptions"] == ["nfsvers=4.2", "hard"]
        self.addon.assert_called_once_with(
            mock.ANY,
            client_certificate_image_repository="ghcr.io/fivetime",
            client_certificate_image_tag=(
                resources.CONF.manila_csi.client_certificate_image_tag
            ),
        )


class TestNodeImageRuntimeHandlers:
    """Which RuntimeClasses a cluster gets, from the image it is built on."""

    def test_plain_image_gets_what_node_bootstrap_installs(self):
        # No k8s_version: nodeBootstrap installs the runtimes at first boot.
        handlers = resources.node_image_runtime_handlers({"os_distro": "ubuntu"})
        assert handlers == resources.NODE_IMAGE_RUNTIME_HANDLERS
        assert "kata" in handlers

    def test_prebuilt_image_answers_for_itself(self):
        image = {
            "k8s_version": "1.36.5",
            "runsc_version": "release-20260928.0",
            "kata_handlers": "kata,kata-clh,kata-dragonball,kata-qemu",
        }
        assert resources.node_image_runtime_handlers(image) == (
            "gvisor",
            "kata",
            "kata-clh",
            "kata-dragonball",
            "kata-qemu",
        )

    def test_properties_dict_is_read_too(self):
        image = {"properties": {"k8s_version": "1.36.5", "kata_handlers": "kata-qemu"}}
        assert resources.node_image_runtime_handlers(image) == ("kata-qemu",)

    def test_image_built_before_kata_existed_gets_no_kata(self):
        # 1.36.4 / 1.37.0: five kata handlers and gvisor, no bare "kata".
        image = {
            "k8s_version": "1.36.4",
            "runsc_version": "release-20260817.0",
            "kata_handlers": "kata-clh,kata-clh-runtime-rs,kata-dragonball,kata-qemu,kata-qemu-runtime-rs",
        }
        assert "kata" not in resources.node_image_runtime_handlers(image)

    def test_prebuilt_image_without_the_record_falls_back_without_kata(self):
        handlers = resources.node_image_runtime_handlers({"k8s_version": "1.34.1"})
        assert "kata" not in handlers
        assert "gvisor" in handlers and "kata-qemu" in handlers


def test_cluster_autoscaler_stays_in_its_namespace(context, mocker):
    execute = mocker.patch("oslo_concurrency.processutils.execute")
    cluster = utils.get_test_cluster(context, labels={"kube_tag": "v1.37.3"})

    resources.ClusterAutoscalerHelmRelease(None, cluster).apply()
    args = list(execute.call_args.args)
    chart = next(arg for arg in args if arg.endswith("cluster-autoscaler/"))
    manifests = list(
        yaml.safe_load_all(
            subprocess.run(
                ["helm", "template", "x", chart, "-n", "magnum-system", "-f", "-"],
                input=execute.call_args.kwargs["process_input"],
                capture_output=True,
                check=True,
                text=True,
            ).stdout
        )
    )

    kinds = {m["kind"] for m in manifests if m}
    assert not any(kind.startswith("Cluster") for kind in kinds)

    role = next(m for m in manifests if m and m["kind"] == "Role")
    assert "openstackmachinetemplates" in [
        r for rule in role["rules"] for r in rule["resources"]
    ]

    deployment = next(m for m in manifests if m and m["kind"] == "Deployment")
    assert (
        "--node-group-auto-discovery=clusterapi:"
        f"clusterName={cluster.stack_id},namespace=magnum-system"
        in deployment["spec"]["template"]["spec"]["containers"][0]["command"]
    )


def test_new_machine_deployment_describes_itself_in_server_metadata(context, mocker):
    cluster = utils.get_test_cluster(context, labels={})
    node_group = utils.get_test_nodegroup(
        context, name="pool2", labels={"server_metadata": '{"tier": "gold"}'}
    )
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    variables = {v["name"]: v["value"] for v in md["variables"]["overrides"]}
    assert variables["serverMetadata"] == [
        {"key": "magnum_cluster_uuid", "value": cluster.uuid},
        {"key": "magnum_nodegroup", "value": "pool2"},
        {"key": "magnum_role", "value": node_group.role},
        {"key": "tier", "value": "gold"},
    ]


@pytest.mark.parametrize(
    "cluster_labels,node_group_labels,evacuated",
    [
        ({}, {}, False),
        ({}, {"auto_healing_enabled": "false"}, True),
        ({"auto_healing_enabled": "false"}, {}, True),
        ({"auto_healing_enabled": "false"}, {"auto_healing_enabled": "true"}, False),
        # Cluster API replaces these servers, so they cannot ask for both.
        ({}, {"server_metadata": '{"HA_Enabled": "True"}'}, False),
        (
            {},
            {
                "auto_healing_enabled": "false",
                "server_metadata": '{"HA_Enabled": "False"}',
            },
            True,
        ),
    ],
)
def test_machine_deployment_without_healing_is_evacuated(
    context, mocker, cluster_labels, node_group_labels, evacuated
):
    """Masakari and Cluster API must never both recover the same server."""
    cluster = utils.get_test_cluster(context, labels=cluster_labels)
    node_group = utils.get_test_nodegroup(context, labels=node_group_labels)
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    variables = {v["name"]: v["value"] for v in md["variables"]["overrides"]}
    metadata = {item["key"]: item["value"] for item in variables["serverMetadata"]}
    assert md["machineHealthCheck"] == {"enable": not evacuated}
    assert metadata.get("HA_Enabled") == ("True" if evacuated else None)


def test_machine_deployment_evacuation_key_is_configurable(context, mocker):
    cluster = utils.get_test_cluster(context, labels={})
    node_group = utils.get_test_nodegroup(
        context, labels={"auto_healing_enabled": "false"}
    )
    _patch_new_machine_deployment_dependencies(mocker)

    resources.CONF.set_override("evacuation_metadata_key", "", group="auto_healing")
    try:
        md = resources.mutate_machine_deployment(context, cluster, node_group)
    finally:
        resources.CONF.clear_override("evacuation_metadata_key", group="auto_healing")

    variables = {v["name"]: v["value"] for v in md["variables"]["overrides"]}
    assert "HA_Enabled" not in {i["key"] for i in variables["serverMetadata"]}


@pytest.mark.parametrize(
    "cluster_labels,node_group_labels,heals",
    [
        ({}, {}, True),
        ({}, {"auto_healing_enabled": "false"}, False),
        ({"auto_healing_enabled": "false"}, {}, False),
        ({"auto_healing_enabled": "false"}, {"auto_healing_enabled": "true"}, True),
        ({"auto_healing_enabled": "true"}, {"auto_healing_enabled": "false"}, False),
    ],
)
def test_machine_deployment_heals_per_node_group(
    context, mocker, cluster_labels, node_group_labels, heals
):
    cluster = utils.get_test_cluster(context, labels=cluster_labels)
    node_group = utils.get_test_nodegroup(context, labels=node_group_labels)
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    assert md["machineHealthCheck"] == {"enable": heals}


def test_machine_deployment_keeps_health_check_on_update(context, mocker):
    """The label of a cluster that changed must not reach an existing node group."""
    cluster = utils.get_test_cluster(context, labels={})
    node_group = utils.get_test_nodegroup(
        context, labels={"auto_healing_enabled": "false"}
    )
    _patch_new_machine_deployment_dependencies(mocker)
    md = resources.mutate_machine_deployment(context, cluster, node_group)

    node_group.labels = {}
    md = resources.mutate_machine_deployment(context, cluster, node_group, md)

    assert md["machineHealthCheck"] == {"enable": False}


@pytest.mark.parametrize(
    "cluster_labels,node_group_labels,scales",
    [
        ({}, {}, False),
        ({}, {"auto_scaling_enabled": "true"}, True),
        ({"auto_scaling_enabled": "true"}, {}, True),
        ({"auto_scaling_enabled": "true"}, {"auto_scaling_enabled": "false"}, False),
    ],
)
def test_machine_deployment_scales_per_node_group(
    context, mocker, cluster_labels, node_group_labels, scales
):
    cluster = utils.get_test_cluster(context, labels=cluster_labels)
    node_group = utils.get_test_nodegroup(context, labels=node_group_labels)
    node_group.node_count = 2
    node_group.min_node_count = 1
    node_group.max_node_count = 3
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    if scales:
        assert "replicas" not in md
        assert md["metadata"]["annotations"][resources.AUTOSCALE_ANNOTATION_MIN] == "1"
        assert md["metadata"]["annotations"][resources.AUTOSCALE_ANNOTATION_MAX] == "3"
    else:
        assert md["replicas"] == 2
        assert md["metadata"]["annotations"] == {}
