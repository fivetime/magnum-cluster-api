# Copyright (c) 2024 VEXXHOST, Inc.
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

import re
from unittest import mock

import openstack
import pykube
import pytest
import responses
from magnum import objects as magnum_objects  # type: ignore
from magnum.objects import fields  # type: ignore
from magnum.tests.unit.objects import utils  # type: ignore
from openstack.compute.v2 import flavor as sdk_flavor  # type: ignore
from oslo_serialization import base64, jsonutils  # type: ignore
from oslo_utils import uuidutils  # type: ignore
from responses import matchers

from magnum_cluster_api import (
    driver,
    exceptions,
    monitor,
    objects,
    resources,
    sync,
)
from magnum_cluster_api import utils as mcapi_utils


def test_base_driver_does_not_need_trust():
    assert driver.BaseDriver.needs_trust is False


def test_debian_driver_provides():
    debian_driver = driver.DebianDriver.__new__(driver.DebianDriver)

    assert debian_driver.provides == [
        {"server_type": "vm", "os": "debian", "coe": "kubernetes"},
    ]


@pytest.mark.parametrize(
    "cluster_status",
    [
        fields.ClusterStatus.CREATE_IN_PROGRESS,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
    ],
)
@pytest.mark.parametrize(
    "capi_cluster_obj",
    [{}, {"status": {}}],
    ids=["without-status", "with-empty-status"],
)
def test_update_cluster_status_without_capi_conditions(
    mocker,
    context,
    requests_mock,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    cluster_status,
    capi_cluster_obj,
):
    cluster_obj.status = cluster_status
    cluster_obj.refresh = mocker.MagicMock()
    ubuntu_driver._kube_client = mocker.MagicMock()

    mocker.patch.object(
        ubuntu_driver,
        "update_cluster_control_plane_status",
        return_value=cluster_obj.default_ng_master,
    )
    mocker.patch.object(ubuntu_driver, "update_nodegroups_status", return_value=[])
    mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    capi_cluster = mocker.Mock(obj=capi_cluster_obj)
    mocker.patch(
        "magnum_cluster_api.resources.Cluster"
    ).return_value.get_or_none.return_value = capi_cluster
    mocker.patch.object(
        ubuntu_driver, "_get_cluster_status_reason", return_value="CAPI pending"
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    capi_cluster.reload.assert_called_once_with()
    assert cluster_obj.status == cluster_status
    assert cluster_obj.status_reason == "CAPI pending"
    cluster_obj.save.assert_called_once_with()


@pytest.mark.parametrize(
    "auto_scaling_enabled", [True, False], ids=lambda x: f"auto_scaling_enabled={x}"
)
@pytest.mark.parametrize(
    "auto_healing_enabled", [True, False], ids=lambda x: f"auto_healing_enabled={x}"
)
class TestDriver:
    @pytest.fixture(autouse=True)
    def setup(
        self,
        context,
        mocker,
        auto_scaling_enabled,
        auto_healing_enabled,
        cluster_obj,
    ):
        self.cluster = cluster_obj

        if auto_scaling_enabled is not None:
            self.cluster.labels["auto_scaling_enabled"] = str(auto_scaling_enabled)

        if auto_healing_enabled is not None:
            self.cluster.labels["auto_healing_enabled"] = str(auto_healing_enabled)

        self.node_group = utils.get_test_nodegroup(
            context, labels={}, name="default-worker"
        )
        if auto_scaling_enabled is not None:
            self.node_group.min_node_count = 1
            self.node_group.max_node_count = 3
        self.node_group.save = mocker.MagicMock()

        self.server_side_apply_matcher = matchers.query_param_matcher(
            {
                "fieldManager": "atmosphere-operator",
                "force": "True",
            }
        )

        mocker.patch(
            "magnum_cluster_api.utils.lookup_flavor",
            return_value=sdk_flavor.Flavor(
                name="fake-flavor", disk=10, ram=1024, vcpus=1
            ),
        )

        mocker.patch(
            "magnum_cluster_api.integrations.cinder.get_default_boot_volume_type",
            return_value="nvme",
        )

        mocker.patch(
            "magnum_cluster_api.utils.lookup_image",
            return_value={"id": uuidutils.generate_uuid()},
        )

        mocker.patch("magnum_cluster_api.resources.ClusterAutoscalerHelmRelease")

    def _assert_node_group_status(self, expected_status):
        assert self.node_group.status == expected_status
        self.node_group.save.assert_called_once()

        assert self.cluster.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.cluster.save.assert_called_once()

    def _response_for_cluster_with_machine_deployments(
        self, *machine_deployments, method: str = responses.GET
    ):
        obj = {
            "metadata": {
                "name": self.cluster.stack_id,
                "namespace": "magnum-system",
                "managedFields": None,
            },
            "spec": {
                "topology": {
                    "workers": {
                        "machineDeployments": list(machine_deployments),
                    }
                }
            },
        }

        match = []
        if method == responses.PATCH:
            match.append(self.server_side_apply_matcher)
            match.append(matchers.json_params_matcher(obj))

        return responses.Response(
            method,
            re.compile(
                f"http://localhost/apis/{objects.Cluster.version}/namespaces/magnum-system/{objects.Cluster.endpoint}/\\w"  # noqa
            ),
            json=obj,
            match=match,
        )

    def _response_for_machine_deployment_spec(
        self, machine_deployment_spec=None, deleted=False
    ):
        json = {"items": []}

        if machine_deployment_spec and not deleted:
            json["items"].append(
                {
                    "metadata": {
                        "name": machine_deployment_spec["name"],
                        "namespace": "magnum-system",
                    },
                    "spec": {
                        "replicas": machine_deployment_spec["replicas"],
                        "template": {
                            "metadata": machine_deployment_spec["metadata"],
                        },
                    },
                }
            )

        return responses.Response(
            responses.GET,
            "http://localhost/apis/%s/namespaces/%s/%s"
            % (
                objects.MachineDeployment.version,
                "magnum-system",
                objects.MachineDeployment.endpoint,
            ),
            match=[
                matchers.query_param_matcher(
                    {
                        "labelSelector": "cluster.x-k8s.io/cluster-name=%s,topology.cluster.x-k8s.io/deployment-name=%s"
                        % (self.cluster.stack_id, machine_deployment_spec["name"])
                    }
                ),
            ],
            json=json,
        )

    def _response_for_openstack_machines(self, deployment_name, machine_specs=None):
        """Helper method to create a mock response for OpenStackMachine API calls."""
        json = {"items": []}

        if machine_specs:
            for spec in machine_specs:
                json["items"].append(
                    {
                        "metadata": {
                            "name": spec.get("name", "test-machine"),
                            "namespace": "magnum-system",
                        },
                        "spec": {
                            "image": {"id": spec.get("image_id", "test-image-id")},
                            "flavor": spec.get("flavor", "test-flavor"),
                        },
                    }
                )

        return responses.Response(
            responses.GET,
            "http://localhost/apis/%s/namespaces/%s/%s"
            % (
                objects.OpenStackMachine.version,
                "magnum-system",
                objects.OpenStackMachine.endpoint,
            ),
            match=[
                matchers.query_param_matcher(
                    {
                        "labelSelector": "cluster.x-k8s.io/cluster-name=%s,topology.cluster.x-k8s.io/deployment-name=%s"
                        % (self.cluster.stack_id, deployment_name)
                    }
                ),
            ],
            json=json,
        )

    def test_create_cluster(
        self,
        requests_mock,
        context,
        ubuntu_driver,
        mock_validate_cluster,
        mock_osc,
        mock_certificates,
        mock_get_server_group,
        mock_rust_driver,
    ):
        ubuntu_driver._kube_client = mock.MagicMock()

        with requests_mock as rsps:
            rsps.add(
                responses.GET,
                re.compile(
                    f"http://localhost/apis/{objects.Cluster.version}/namespaces/magnum-system/{objects.Cluster.endpoint}/\\w+"  # noqa
                ),
                status=404,
            )
            rsps.add(
                responses.GET,
                re.compile(
                    f"http://localhost/api/{pykube.Secret.version}/namespaces/magnum-system/\\w"
                ),
                json={
                    "data": {
                        "clouds.yaml": base64.encode_as_text(
                            jsonutils.dumps(
                                {
                                    "clouds": {
                                        "default": {
                                            "region_name": "RegionOne",
                                            "verify": True,
                                            "auth": {
                                                "application_credential_id": "fake_application_credential_id",
                                                "application_credential_secret": "fake_application_credential_secret",
                                            },
                                        }
                                    }
                                }
                            )
                        ),
                    }
                },
            )

            ubuntu_driver.create_cluster(context, self.cluster, 60)

            assert ubuntu_driver._kube_client.create_or_update.call_args_list == [
                mock.call(
                    resources.CloudConfigSecret(
                        context,
                        ubuntu_driver._kube_client,
                        self.cluster,
                        "RegionOne",
                        openstack.identity.v3.application_credential.ApplicationCredential(
                            id="fake_id", secret="fake_secret"
                        ),
                    ).get_resource()
                ),
                mock.call(
                    resources.ApiCertificateAuthoritySecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.EtcdCertificateAuthoritySecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.FrontProxyCertificateAuthoritySecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.ServiceAccountCertificateAuthoritySecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.LegacyClusterResourcesSecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.CloudProviderClusterResourcesSecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.Cluster(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                        rust_driver=ubuntu_driver.rust_driver,
                    ).get_resource()
                ),
            ]

        assert self.cluster.status == fields.ClusterStatus.CREATE_IN_PROGRESS
        self.cluster.save.assert_called_once()

        assert self.cluster.status == fields.ClusterStatus.CREATE_IN_PROGRESS
        self.cluster.save.assert_called_once()

    def setup_node_group_tests(self, rsps, before, after=None):
        rsps.add(
            self._response_for_cluster_with_machine_deployments(*before),
        )
        if after:
            rsps.add(
                self._response_for_cluster_with_machine_deployments(
                    *after,
                    method=responses.PATCH,
                )
            )

    @pytest.fixture
    def clear_empty_failure_domains(self, mock_rust_driver):
        clear_empty_failure_domains = (
            mock_rust_driver.return_value.clear_empty_failure_domains
        )
        clear_empty_failure_domains.reset_mock()
        return clear_empty_failure_domains

    def test_create_nodegroup(
        self, context, clear_empty_failure_domains, ubuntu_driver, requests_mock
    ):
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.node_group.status = fields.ClusterStatus.CREATE_IN_PROGRESS

        # The ClusterClass of this cluster has no such variable.
        machine_deployment = resources.mutate_machine_deployment(
            context, self.cluster, self.node_group
        )
        machine_deployment["variables"]["overrides"] = [
            override
            for override in machine_deployment["variables"]["overrides"]
            if override["name"] != "serverMetadata"
        ]

        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[],
                after=[machine_deployment],
            )

            ubuntu_driver.create_nodegroup(context, self.cluster, self.node_group)

        clear_empty_failure_domains.assert_called_once_with(self.cluster.stack_id)

    def test_update_nodegroup(
        self, context, clear_empty_failure_domains, ubuntu_driver, requests_mock
    ):
        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[
                    {
                        "name": self.node_group.name,
                    }
                ],
                after=[
                    resources.mutate_machine_deployment(
                        context,
                        self.cluster,
                        self.node_group,
                        {
                            "name": self.node_group.name,
                        },
                    ),
                ],
            )

            ubuntu_driver.update_nodegroup(context, self.cluster, self.node_group)

        clear_empty_failure_domains.assert_called_once_with(self.cluster.stack_id)
        self._assert_node_group_status(fields.ClusterStatus.UPDATE_IN_PROGRESS)

    def test_update_nodegroup_with_multiple_node_groups(
        self, context, ubuntu_driver, requests_mock
    ):
        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                    {
                        "name": self.node_group.name,
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                ],
                after=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                    resources.mutate_machine_deployment(
                        context,
                        self.cluster,
                        self.node_group,
                        {
                            "name": self.node_group.name,
                        },
                    ),
                ],
            )

            ubuntu_driver.update_nodegroup(context, self.cluster, self.node_group)

        self._assert_node_group_status(fields.ClusterStatus.UPDATE_IN_PROGRESS)

    def test_delete_nodegroup_with_multiple_node_groups(
        self, context, clear_empty_failure_domains, ubuntu_driver, requests_mock
    ):
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.node_group.status = fields.ClusterStatus.DELETE_IN_PROGRESS

        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                    {
                        "name": self.node_group.name,
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                ],
                after=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                ],
            )

            ubuntu_driver.delete_nodegroup(context, self.cluster, self.node_group)

        clear_empty_failure_domains.assert_called_once_with(self.cluster.stack_id)
        assert self.node_group.status == fields.ClusterStatus.DELETE_IN_PROGRESS
        self.node_group.save.assert_called_once()

    def test_delete_missing_nodegroup(self, context, ubuntu_driver, requests_mock):
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS

        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    }
                ],
            )

            ubuntu_driver.delete_nodegroup(context, self.cluster, self.node_group)

        # Nothing to remove, and an error would leave it in DELETE_FAILED for good.
        assert self.node_group.status == fields.ClusterStatus.DELETE_COMPLETE

    def test_update_nodegroups_status_delete_complete(
        self, context, ubuntu_driver, requests_mock
    ):
        """Test that nodegroups in DELETE_COMPLETE status are properly destroyed."""
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.node_group.status = fields.ClusterStatus.DELETE_COMPLETE
        self.node_group.is_default = False
        self.node_group.destroy = mock.MagicMock()

        with mock.patch(
            "magnum.objects.NodeGroup.list", return_value=[self.node_group]
        ):
            with requests_mock as rsps:
                rsps.add(
                    self._response_for_cluster_with_machine_deployments(
                        {
                            "name": self.node_group.name,
                            "replicas": 1,
                            "metadata": {"labels": {}},
                            "variables": {
                                "overrides": [
                                    {"name": "flavor", "value": "test-flavor"},
                                    {"name": "imageUUID", "value": "test-image-id"},
                                ]
                            },
                        }
                    )
                )

                ubuntu_driver.update_nodegroups_status(context, self.cluster)

                # Verify the nodegroup was destroyed
                self.node_group.destroy.assert_called_once()

    @pytest.mark.parametrize(
        "cluster_status,should_destroy",
        [
            (fields.ClusterStatus.UPDATE_IN_PROGRESS, False),
            (fields.ClusterStatus.DELETE_IN_PROGRESS, True),
        ],
    )
    def test_update_nodegroups_status_delete_complete_default_nodegroup(
        self, context, ubuntu_driver, requests_mock, cluster_status, should_destroy
    ):

        self.cluster.status = cluster_status
        self.node_group.status = fields.ClusterStatus.DELETE_COMPLETE
        self.node_group.is_default = True
        self.node_group.destroy = mock.MagicMock()

        with mock.patch(
            "magnum.objects.NodeGroup.list", return_value=[self.node_group]
        ):
            with requests_mock as rsps:
                rsps.add(
                    self._response_for_cluster_with_machine_deployments(
                        {
                            "name": "default-worker",
                            "replicas": 1,
                            "metadata": {"labels": {}},
                            "variables": {
                                "overrides": [
                                    {"name": "flavor", "value": "test-flavor"},
                                    {"name": "imageUUID", "value": "test-image-id"},
                                ]
                            },
                        }
                    )
                )

                ubuntu_driver.update_nodegroups_status(context, self.cluster)

                if should_destroy:
                    self.node_group.destroy.assert_called_once()
                else:
                    self.node_group.destroy.assert_not_called()


def test_driver_api_validation_hooks(mocker):
    # Instantiating the driver directly in magnum-api must not touch Kubernetes
    mock_pykube = mocker.patch("magnum_cluster_api.clients.get_pykube_api")
    mock_rust_cls = mocker.patch("magnum_cluster_api.magnum_cluster_api.Driver")

    drv = driver.UbuntuDriver()
    ctx = mocker.Mock()

    ct = mocker.Mock(network_driver="calico", labels={"kube_tag": "v1.31.0"})
    drv.validate_cluster_template_create(ctx, ct)
    drv.validate_cluster_template_update(ctx, ct, {"name"})
    drv.validate_cluster_template_update(ctx, ct, {"network_driver"})
    drv.validate_cluster_template_update(ctx, ct, {"labels"})
    drv.validate_cluster_template_update(ctx, ct, {"driver"})

    # Omitting kube_tag on a template is allowed (may be supplied at cluster create)
    ct_no_tag = mocker.Mock(network_driver="calico", labels={})
    drv.validate_cluster_template_create(ctx, ct_no_tag)

    # Malformed kube_tag on a template is rejected immediately
    ct_bad_tag = mocker.Mock(network_driver="calico", labels={"kube_tag": "1.31.0"})
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_template_create(ctx, ct_bad_tag)
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_template_update(ctx, ct_bad_tag, {"labels"})
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_template_update(ctx, ct_bad_tag, {"driver"})

    bad_ct = mocker.Mock(network_driver="flannel", labels={})
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.validate_cluster_template_create(ctx, bad_ct)
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.validate_cluster_template_update(ctx, bad_ct, {"network_driver"})
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.validate_cluster_template_update(ctx, bad_ct, {"driver"})
    # Unchanged network_driver/driver is not re-validated on update
    drv.validate_cluster_template_update(ctx, bad_ct, {"name"})

    cluster = mocker.Mock()
    cluster.cluster_template.network_driver = "cilium"
    cluster.labels = {"kube_tag": "v1.31.0"}
    cluster.master_count = 0
    cluster.fixed_network = None
    cluster.fixed_subnet = None
    drv.validate_cluster_create(ctx, cluster, master_count=3, node_count=2)

    cluster.labels = {}
    with pytest.raises(exceptions.KubeTagRequired):
        drv.validate_cluster_create(ctx, cluster, master_count=1, node_count=1)

    cluster.labels = {"kube_tag": "not-a-semver"}
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_create(ctx, cluster, master_count=1, node_count=1)

    ng = mocker.Mock(labels={})
    ng.name = "valid-pool"
    drv.validate_nodegroup_create(ctx, cluster, ng)
    drv.validate_cluster_upgrade(ctx, cluster, ct, 1, ng)

    with pytest.raises(exceptions.KubeTagRequired):
        drv.validate_cluster_upgrade(ctx, cluster, bad_ct, 1, ng)

    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_upgrade(ctx, cluster, ct_bad_tag, 1, ng)

    bad_cni_ct = mocker.Mock(network_driver="flannel", labels={"kube_tag": "v1.31.0"})
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.validate_cluster_upgrade(ctx, cluster, bad_cni_ct, 1, ng)

    for bad_name in ("Invalid_Name", "invalid_name"):
        bad_ng = mocker.Mock(labels={})
        bad_ng.name = bad_name
        with pytest.raises(exceptions.MachineInvalidName):
            drv.validate_nodegroup_create(ctx, cluster, bad_ng)

    mock_pykube.assert_not_called()
    mock_rust_cls.assert_not_called()


def test_create_cluster_validates_before_saving_stack_id(mocker):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()

    mock_gen_name = mocker.patch("magnum_cluster_api.utils.generate_cluster_api_name")
    cluster = mocker.Mock()
    cluster.cluster_template.network_driver = "calico"
    cluster.labels = {}
    cluster.master_count = 1
    cluster.fixed_network = None
    cluster.fixed_subnet = None

    with pytest.raises(exceptions.KubeTagRequired):
        drv.create_cluster(mocker.Mock(), cluster, 60)

    mock_gen_name.assert_not_called()
    cluster.save.assert_not_called()
    drv.rust_driver.create_cluster.assert_not_called()


@pytest.mark.parametrize("labels", [None, {}])
def test_delete_cluster_without_kube_tag_skips_rust_driver(mocker, labels):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()
    drv._kube_client = mocker.Mock()

    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mocker.patch("magnum_cluster_api.utils.delete_loadbalancers")
    mocker.patch("magnum_cluster_api.utils.delete_ingress_secrets")
    mock_cluster_res = mocker.patch("magnum_cluster_api.resources.Cluster")
    mock_autoscaler = mocker.patch(
        "magnum_cluster_api.resources.ClusterAutoscalerHelmRelease"
    )

    cluster = mocker.Mock(uuid="cluster-uuid", stack_id="kube-abcde", labels=labels)
    cluster.freeze = None
    drv.delete_cluster(mocker.Mock(), cluster)

    drv.rust_driver.delete_cluster.assert_not_called()
    mock_cluster_res.return_value.delete.assert_called_once_with()
    mock_autoscaler.return_value.delete.assert_called_once_with()


def test_delete_cluster_with_kube_tag_calls_rust_driver(mocker):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()
    drv._kube_client = mocker.Mock()

    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mocker.patch("magnum_cluster_api.utils.delete_loadbalancers")
    mocker.patch("magnum_cluster_api.utils.delete_ingress_secrets")
    mocker.patch("magnum_cluster_api.resources.Cluster")
    mocker.patch("magnum_cluster_api.resources.ClusterAutoscalerHelmRelease")

    cluster = mocker.Mock(
        uuid="cluster-uuid", stack_id="kube-abcde", labels={"kube_tag": "v1.31.0"}
    )
    cluster.freeze = None
    drv.delete_cluster(mocker.Mock(), cluster)

    drv.rust_driver.delete_cluster.assert_called_once_with(cluster)


def test_upgrade_cluster_validates_before_mutating_nodegroups(mocker):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()

    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    ng = mocker.Mock()
    cluster = mocker.Mock(uuid="cluster-uuid", labels={"kube_tag": "v1.31.0"})
    cluster.nodegroups = [ng]
    bad_ct = mocker.Mock(network_driver="calico", labels={})

    with pytest.raises(exceptions.KubeTagRequired):
        drv.upgrade_cluster(mocker.Mock(), cluster, bad_ct, 1, ng)

    bad_tag_ct = mocker.Mock(network_driver="calico", labels={"kube_tag": "1.31.0"})
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.upgrade_cluster(mocker.Mock(), cluster, bad_tag_ct, 1, ng)

    bad_cni_ct = mocker.Mock(network_driver="flannel", labels={"kube_tag": "v1.31.0"})
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.upgrade_cluster(mocker.Mock(), cluster, bad_cni_ct, 1, ng)

    ng.save.assert_not_called()
    drv.rust_driver.upgrade_cluster.assert_not_called()


@pytest.mark.parametrize(
    "current,target,allowed",
    [
        ("v1.36.7", "v1.36.8", True),
        ("v1.36.8", "v1.36.8", True),
        ("v1.36.8", "v1.37.0", True),
        ("v1.36.8", "v1.36.7", False),
        ("v1.37.0", "v1.36.8", False),
        ("v1.36.8", "v1.38.0", False),
        ("v1.36.8", "v2.0.0", False),
        ("v1.36.8+vendor.2", "v1.36.8+vendor.1", True),
        # Nothing to compare with
        (None, "v1.36.8", True),
        ("master", "v1.36.8", True),
    ],
)
def test_validate_upgrade_path(mocker, current, target, allowed):
    cluster = mocker.Mock(coe_version=current, labels={})
    if allowed:
        mcapi_utils.validate_upgrade_path(cluster, target)
        return
    with pytest.raises(exceptions.UnsupportedUpgradePath) as e:
        mcapi_utils.validate_upgrade_path(cluster, target)
    assert e.value.code == 400


def test_validate_upgrade_path_prefers_the_version_in_use(mocker):
    # Upgraded to 1.36.8 by a release that did not save the label
    cluster = mocker.Mock(coe_version="v1.36.8", labels={"kube_tag": "v1.35.1"})
    mcapi_utils.validate_upgrade_path(cluster, "v1.37.4")

    cluster.coe_version = None
    with pytest.raises(exceptions.UnsupportedUpgradePath):
        mcapi_utils.validate_upgrade_path(cluster, "v1.37.4")


@pytest.fixture
def cluster_to_upgrade(context, mocker, ubuntu_driver):
    """A cluster on v1.36.7 made of real objects, and what was saved of them."""
    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    ubuntu_driver.k8s_api = mocker.Mock()
    ubuntu_driver.rust_driver = mocker.Mock()
    ubuntu_driver._kube_client = mocker.Mock()
    mocker.patch("magnum_cluster_api.resources.apply_cluster_from_magnum_cluster")
    mocker.patch("magnum_cluster_api.resources.Cluster")

    labels = {"kube_tag": "v1.36.7", "other": "kept"}
    cluster = magnum_objects.Cluster(
        context,
        uuid=uuidutils.generate_uuid(),
        cluster_template_id="old-template",
        coe_version="v1.36.7",
        labels=dict(labels),
        stack_id="kube-abcde",
    )
    node_groups = [
        magnum_objects.NodeGroup(
            context,
            name=name,
            image_id="old-image",
            labels=dict(labels),
            status=fields.ClusterStatus.CREATE_COMPLETE,
        )
        for name in ("default-master", "default-worker", "other")
    ]
    saved = {}

    def save(self, context=None):
        saved.setdefault(self.name, {}).update(self.obj_get_changes())
        self.obj_reset_changes()

    mocker.patch.object(magnum_objects.NodeGroup, "save", autospec=True).side_effect = (
        save
    )
    mocker.patch.object(
        magnum_objects.Cluster,
        "nodegroups",
        new_callable=mock.PropertyMock,
        return_value=node_groups,
    )
    for obj in [cluster, *node_groups]:
        obj.obj_reset_changes()
    return cluster, node_groups, saved


def test_upgrade_cluster_saves_version(
    context, mocker, ubuntu_driver, cluster_to_upgrade
):
    cluster, node_groups, saved = cluster_to_upgrade
    template = mocker.Mock(
        uuid="new-template",
        image_id="new-image",
        network_driver="calico",
        labels={"kube_tag": "v1.37.4", "other": "ignored"},
    )

    ubuntu_driver.upgrade_cluster(context, cluster, template, 1, node_groups[1])

    labels = {"kube_tag": "v1.37.4", "other": "kept"}
    # Magnum saves the cluster afterwards
    assert cluster.obj_get_changes() == {
        "cluster_template_id": "new-template",
        "labels": labels,
    }
    assert len(saved) == 3
    for changes in saved.values():
        assert changes == {
            "image_id": "new-image",
            "labels": labels,
            "status": fields.ClusterStatus.UPDATE_IN_PROGRESS,
        }
    ubuntu_driver.kube_client.update_cluster.assert_called_once()


@pytest.mark.parametrize("step", ["rust", "update"])
def test_upgrade_cluster_failure_restores_records(
    context, mocker, ubuntu_driver, cluster_to_upgrade, step
):
    cluster, node_groups, saved = cluster_to_upgrade
    template = mocker.Mock(
        uuid="new-template",
        image_id="new-image",
        network_driver="calico",
        labels={"kube_tag": "v1.37.4"},
    )
    failing = {
        "rust": ubuntu_driver.rust_driver.upgrade_cluster,
        "update": ubuntu_driver.kube_client.update_cluster,
    }[step]
    failing.side_effect = RuntimeError("the API server does not answer")

    with pytest.raises(RuntimeError, match="does not answer"):
        ubuntu_driver.upgrade_cluster(context, cluster, template, 1, node_groups[1])

    labels = {"kube_tag": "v1.36.7", "other": "kept"}
    assert cluster.cluster_template_id == "old-template"
    assert cluster.labels == labels
    assert len(saved) == 3
    for changes in saved.values():
        assert changes == {
            "image_id": "old-image",
            "labels": labels,
            "status": fields.ClusterStatus.CREATE_COMPLETE,
        }


def test_upgrade_cluster_refuses_version_before_changes(
    context, mocker, ubuntu_driver, cluster_to_upgrade
):
    cluster, node_groups, saved = cluster_to_upgrade
    template = mocker.Mock(network_driver="calico", labels={"kube_tag": "v1.38.0"})

    with pytest.raises(exceptions.UnsupportedUpgradePath):
        ubuntu_driver.upgrade_cluster(context, cluster, template, 1, node_groups[1])

    assert cluster.obj_get_changes() == {}
    assert saved == {}


def test_driver_lazy_client_initialization_and_new(mocker):
    mock_pykube = mocker.patch(
        "magnum_cluster_api.clients.get_pykube_api", return_value=mock.sentinel.k8s
    )
    mock_rust_cls = mocker.patch(
        "magnum_cluster_api.magnum_cluster_api.Driver",
        return_value=mock.sentinel.rust,
    )
    mocker.patch("magnum_cluster_api.utils.tpool_wrap", side_effect=lambda obj: obj)

    drv = driver.UbuntuDriver.__new__(driver.UbuntuDriver)
    assert drv.k8s_api is mock.sentinel.k8s
    assert drv.k8s_api is mock.sentinel.k8s
    assert drv.rust_driver is mock.sentinel.rust
    assert drv.rust_driver is mock.sentinel.rust
    mock_pykube.assert_called_once_with()
    mock_rust_cls.assert_called_once_with("magnum-system")


def _machine_deployment(
    generation=2, observed=2, replicas=3, version="v1.37.3", **status
):
    return objects.MachineDeployment(
        None,
        {
            "metadata": {"name": "md", "generation": generation},
            "spec": {
                "replicas": replicas,
                "template": {"metadata": {}, "spec": {"version": version}},
            },
            "status": {
                "phase": "Running",
                "observedGeneration": observed,
                "replicas": 3,
                "updatedReplicas": 3,
                "readyReplicas": 3,
                **status,
            },
        },
    )


@pytest.mark.parametrize(
    "machine_deployment,expected",
    [
        (_machine_deployment(), True),
        # Still the status of before the resize
        (_machine_deployment(observed=1), False),
        (_machine_deployment(observed=1, replicas=5), False),
        # Scaling up, then scaling down
        (_machine_deployment(replicas=5), False),
        (_machine_deployment(replicas=1), False),
        (_machine_deployment(replicas=3, readyReplicas=2), False),
        (_machine_deployment(replicas=3, updatedReplicas=1), False),
        (_machine_deployment(phase="ScalingUp"), False),
        # The topology controller did not hand the upgrade down yet
        (_machine_deployment(version="v1.36.7"), False),
        (_machine_deployment(replicas=None), False),
    ],
)
def test_machine_deployment_is_rolled_out(machine_deployment, expected):
    assert machine_deployment.is_rolled_out("v1.37.3") is expected


def test_machine_deployment_without_machines_is_rolled_out():
    md = _machine_deployment(replicas=0)
    # The API server leaves out zero counters.
    for field in ("replicas", "updatedReplicas", "readyReplicas"):
        del md.obj["status"][field]

    assert md.is_rolled_out("v1.37.3") is True


@pytest.mark.parametrize(
    "observed,machines,expected",
    [
        (1, 3, fields.ClusterStatus.UPDATE_IN_PROGRESS),
        # One machine too many, it is being deleted
        (2, 4, fields.ClusterStatus.UPDATE_IN_PROGRESS),
        (2, 3, fields.ClusterStatus.UPDATE_COMPLETE),
    ],
)
def test_update_nodegroups_status_resize(
    context, mocker, ubuntu_driver, observed, machines, expected
):
    ubuntu_driver.k8s_api = mocker.Mock()
    cluster = mocker.Mock(stack_id="kube-abcde")
    node_group = mocker.Mock(
        role="worker", status=fields.ClusterStatus.UPDATE_IN_PROGRESS
    )
    node_group.name = "default-worker"
    cluster.nodegroups = [node_group]

    capi_cluster = mocker.patch(
        "magnum_cluster_api.objects.Cluster.for_magnum_cluster_or_none"
    ).return_value
    capi_cluster.obj = {"spec": {"topology": {"version": "v1.37.3"}}}
    capi_cluster.get_machine_deployment_spec.return_value = {
        "metadata": {},
        "replicas": 3,
        "variables": {
            "overrides": [
                {"name": "imageUUID", "value": "image"},
                {"name": "flavor", "value": "flavor"},
            ]
        },
    }
    mocker.patch(
        "magnum_cluster_api.objects.MachineDeployment.for_node_group_or_none",
        return_value=_machine_deployment(observed=observed),
    )
    machine = mocker.Mock(obj={"spec": {"image": {"id": "image"}, "flavor": "flavor"}})
    mocker.patch(
        "magnum_cluster_api.objects.OpenStackMachine.objects"
    ).return_value.filter.return_value = [machine] * machines

    ubuntu_driver.update_nodegroups_status(context, cluster)

    assert node_group.status == expected


@pytest.mark.parametrize(
    "status,version,expected",
    [
        ({}, "v1.37.3", fields.ClusterStatus.CREATE_COMPLETE),
        ({"readyReplicas": 1}, "v1.37.3", fields.ClusterStatus.CREATE_IN_PROGRESS),
        ({"observedGeneration": 0}, "v1.37.3", fields.ClusterStatus.CREATE_IN_PROGRESS),
        ({}, "v1.36.7", fields.ClusterStatus.CREATE_IN_PROGRESS),
    ],
)
def test_update_cluster_control_plane_status_waits_for_every_node(
    context, mocker, ubuntu_driver, status, version, expected
):
    ubuntu_driver.k8s_api = mocker.Mock()
    cluster = mocker.Mock(labels={})
    cluster.default_ng_master = mocker.Mock(
        node_count=3, status=fields.ClusterStatus.CREATE_IN_PROGRESS
    )
    mocker.patch(
        "magnum_cluster_api.objects.Cluster.for_magnum_cluster_or_none",
        return_value=_capi_cluster(),
    )
    mocker.patch(
        "magnum_cluster_api.objects.OpenStackMachine.objects"
    ).return_value.filter.return_value = [
        mocker.Mock(obj={"spec": {"flavor": "small"}})
    ]
    mocker.patch(
        "magnum_cluster_api.resources.get_control_plane",
        return_value=objects.KubeadmControlPlane(
            None,
            {
                "metadata": {"generation": 1},
                "spec": {"version": version},
                "status": {
                    "observedGeneration": 1,
                    "ready": True,
                    "replicas": 3,
                    "updatedReplicas": 3,
                    "readyReplicas": 3,
                    **status,
                },
            },
        ),
    )

    ubuntu_driver.update_cluster_control_plane_status(context, cluster)

    assert cluster.default_ng_master.status == expected


def _node_group(mocker, name, labels=None, role="worker", status="CREATE_COMPLETE"):
    node_group = mocker.Mock(
        uuid=f"{name}-uuid", role=role, labels=labels or {}, status=status
    )
    node_group.name = name
    return node_group


ELASTIC = {"auto_scaling_enabled": "true"}


@pytest.mark.parametrize("status", ["CREATE_IN_PROGRESS", "UPDATE_IN_PROGRESS"])
@pytest.mark.parametrize("elastic", [True, False])
def test_update_cluster_status_installs_autoscaler_for_elastic_node_group(
    mocker, status, elastic
):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()
    drv._kube_client = mocker.Mock()
    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    autoscaler = mocker.patch(
        "magnum_cluster_api.resources.ClusterAutoscalerHelmRelease"
    )
    capi_cluster = mocker.patch(
        "magnum_cluster_api.resources.Cluster"
    ).return_value.get_or_none.return_value
    capi_cluster.obj = {
        "spec": {
            "controlPlaneEndpoint": {"host": "192.0.2.1", "port": 6443},
            "topology": {"version": "v1.37.3"},
        },
        "status": {
            "conditions": [
                {"type": t, "status": "True"}
                for t in ("ControlPlaneReady", "InfrastructureReady", "Ready")
            ]
        },
    }
    master = _node_group(mocker, "default-master", role="master")
    workers = [
        _node_group(mocker, "default-worker"),
        _node_group(mocker, "extra", labels=ELASTIC if elastic else {}),
    ]
    mocker.patch.object(drv, "update_cluster_control_plane_status", return_value=master)
    mocker.patch.object(drv, "update_nodegroups_status", return_value=workers)
    cluster = mocker.Mock(
        uuid="cluster-uuid", labels={}, status=status, nodegroups=[master, *workers]
    )
    cluster.freeze = None

    drv.update_cluster_status(mocker.Mock(), cluster)

    assert autoscaler.return_value.apply.called is elastic
    assert cluster.status == status.replace("IN_PROGRESS", "COMPLETE")


@pytest.mark.parametrize(
    "deleted,others,removed",
    [
        (ELASTIC, [({}, "CREATE_COMPLETE")], True),
        (ELASTIC, [(ELASTIC, "CREATE_COMPLETE")], False),
        (ELASTIC, [(ELASTIC, "DELETE_IN_PROGRESS")], True),
        ({}, [({}, "CREATE_COMPLETE")], False),
    ],
)
def test_delete_nodegroup_removes_autoscaler_with_last_elastic_node_group(
    mocker, deleted, others, removed
):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()
    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mocker.patch("magnum_cluster_api.utils.kube_apply_patch")
    autoscaler = mocker.patch(
        "magnum_cluster_api.resources.ClusterAutoscalerHelmRelease"
    )
    capi_cluster = mocker.patch(
        "magnum_cluster_api.objects.Cluster"
    ).for_magnum_cluster.return_value
    capi_cluster.obj = {
        "spec": {"topology": {"workers": {"machineDeployments": [{"name": "extra"}]}}}
    }
    capi_cluster.get_machine_deployment_index.return_value = 0
    node_group = _node_group(mocker, "extra", labels=deleted)
    cluster = mocker.Mock(
        uuid="cluster-uuid",
        labels={},
        nodegroups=[node_group]
        + [
            _node_group(mocker, f"other-{i}", labels=labels, status=status)
            for i, (labels, status) in enumerate(others)
        ],
    )

    drv.delete_nodegroup(mocker.Mock(), cluster, node_group)

    assert autoscaler.return_value.delete.called is removed


def _driver_for_conflicts(mocker, failures):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()
    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mocker.patch("magnum_cluster_api.driver.time.sleep")
    mocker.patch("magnum_cluster_api.utils.validate_nodegroup")
    mocker.patch("magnum_cluster_api.utils.ensure_worker_server_group")
    mocker.patch(
        "magnum_cluster_api.resources.mutate_machine_deployment",
        return_value={"name": "extra", "variables": {"overrides": []}},
    )
    apply = mocker.patch(
        "magnum_cluster_api.utils.kube_apply_patch",
        side_effect=[pykube.exceptions.HTTPError(409, "modified")] * failures + [None],
    )
    capi_cluster = mocker.patch("magnum_cluster_api.objects.Cluster")
    capi_cluster.for_magnum_cluster.side_effect = lambda *a: mocker.Mock(
        obj={
            "spec": {
                "topology": {"variables": [], "workers": {"machineDeployments": []}}
            }
        }
    )
    return drv, apply, capi_cluster


def test_create_nodegroup_reads_the_cluster_again_after_a_conflict(mocker):
    """Two node groups created together must both end up in the cluster."""
    drv, apply, capi_cluster = _driver_for_conflicts(mocker, failures=2)
    cluster = mocker.Mock(uuid="cluster-uuid", labels={})

    drv.create_nodegroup(mocker.Mock(), cluster, _node_group(mocker, "extra"))

    assert apply.call_count == 3
    assert capi_cluster.for_magnum_cluster.call_count == 3
    written = apply.call_args.args[0].obj["spec"]["topology"]["workers"]
    assert [md["name"] for md in written["machineDeployments"]] == ["extra"]


def test_create_nodegroup_gives_up_after_too_many_conflicts(mocker):
    drv, apply, _ = _driver_for_conflicts(mocker, failures=driver.CONFLICT_RETRIES)
    cluster = mocker.Mock(uuid="cluster-uuid", labels={})

    with pytest.raises(pykube.exceptions.HTTPError):
        drv.create_nodegroup(mocker.Mock(), cluster, _node_group(mocker, "extra"))

    assert apply.call_count == driver.CONFLICT_RETRIES


def test_operations_wait_for_the_lock_longer_than_the_status_sync(mocker):
    """Three node groups created at once queue up, and none may give up."""
    expire = sync.ClusterLock.DEFAULT_EXPIRE
    lock = mocker.patch("magnum_cluster_api.sync.ClusterLock")
    cluster = mocker.Mock(uuid="cluster-uuid")

    driver.cluster_lock_wrapper(lambda *a: None)(None, None, cluster)
    driver.cluster_status_lock_wrapper(lambda *a: None)(None, None, cluster)

    assert [call.kwargs["timeout"] for call in lock.call_args_list] == [
        driver.OPERATION_LOCK_TIMEOUT,
        None,
    ]
    assert driver.OPERATION_LOCK_TIMEOUT >= 5 * expire


@pytest.mark.parametrize(
    "operation",
    ["create_nodegroup", "update_nodegroup", "delete_nodegroup", "resize_cluster"],
)
def test_operations_on_node_groups_retry_on_conflict(operation):
    func = getattr(driver.BaseDriver, operation)

    layers = [func]
    while hasattr(layers[-1], "__wrapped__"):
        layers.append(layers[-1].__wrapped__)

    assert any(getattr(layer, "retries_on_conflict", False) for layer in layers)


def test_status_sync_skips_a_node_group_that_is_not_in_the_cluster(mocker):
    """One node group whose creation failed must not end the sync of the others."""
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    capi_cluster = mocker.patch(
        "magnum_cluster_api.objects.Cluster"
    ).for_magnum_cluster_or_none.return_value
    capi_cluster.obj = {"spec": {"topology": {"version": "v1.37.4"}}}
    capi_cluster.has_machine_deployment.return_value = False
    capi_cluster.get_machine_deployment_spec.side_effect = (
        exceptions.MachineDeploymentNotFound(name="lost")
    )
    mocker.patch(
        "magnum_cluster_api.objects.MachineDeployment.for_node_group_or_none",
        return_value=None,
    )
    lost = _node_group(mocker, "lost", status="CREATE_FAILED")
    lost.role = "worker"
    cluster = mocker.Mock(status="UPDATE_FAILED", nodegroups=[lost])

    assert drv.update_nodegroups_status(mocker.Mock(), cluster) == [lost]
    assert lost.status == "CREATE_FAILED"


@pytest.mark.parametrize(
    "status,synced",
    [("UPDATE_FAILED", True), ("UPDATE_COMPLETE", False), ("CREATE_FAILED", False)],
)
def test_monitor_syncs_node_groups_of_a_cluster_whose_update_failed(
    mocker, status, synced
):
    """Magnum itself stops syncing a cluster that is not in progress."""
    drv = mocker.Mock()
    cluster = mocker.Mock(status=status, labels={}, nodegroups=[])
    context = mocker.Mock()

    monitor.Monitor(context, cluster, driver=drv).poll_nodegroup_status()

    assert drv.update_nodegroups_status.called is synced
    if synced:
        drv.update_nodegroups_status.assert_called_once_with(context, cluster)


def test_monitor_polls_only_elastic_node_groups(mocker):
    mocker.patch("magnum_cluster_api.clients.get_pykube_api")
    md = mocker.Mock(obj={"spec": {"replicas": 5}})
    mocker.patch(
        "magnum_cluster_api.objects.MachineDeployment.for_node_group_or_none",
        return_value=md,
    )
    fixed = _node_group(mocker, "default-worker")
    fixed.node_count = 2
    extra = _node_group(mocker, "extra", labels=ELASTIC)
    extra.node_count = 1
    cluster = mocker.Mock(labels={}, nodegroups=[fixed, extra])

    monitor.Monitor(mocker.Mock(), cluster).poll_nodegroup_replicas()

    assert (fixed.node_count, extra.node_count) == (2, 5)


@pytest.mark.parametrize(
    "nodes_to_remove,expected",
    [
        ([], []),
        (["id-ready"], ["ready"]),
        (["id-failed"], ["failed"]),
        (["id-ready", "id-failed"], ["failed", "ready"]),
        (["id-unknown"], []),
    ],
)
def test_resize_cluster_with_machines_without_server(
    context, mocker, pykube_api, ubuntu_driver, nodes_to_remove, expected
):
    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mocker.patch("magnum_cluster_api.utils.validate_cluster")
    mocker.patch.object(ubuntu_driver, "_clear_empty_failure_domains")
    update = mocker.patch.object(ubuntu_driver, "_update_nodegroup")
    ubuntu_driver.k8s_api = pykube_api
    cluster = mocker.Mock(stack_id="kube-abcde")
    node_group = mocker.Mock()
    node_group.name = "default-worker"

    def machine(name, **spec):
        return {
            "metadata": {"name": name, "namespace": "magnum-system"},
            "spec": {"infrastructureRef": {"name": name}, **spec},
        }

    machines = [
        # The quota is used up, so there is no server
        machine("refused"),
        # Cluster API did not get to create it yet
        machine("new"),
        # The server exists but it never became active
        machine("failed"),
        machine("ready", providerID="openstack:///id-ready"),
    ]
    servers = {
        "refused": {"status": {"instanceState": "ERROR"}},
        "failed": {"status": {"instanceState": "ERROR", "instanceID": "id-failed"}},
    }
    marked = []

    def mark(request):
        obj = jsonutils.loads(request.body)
        assert obj["metadata"]["annotations"] == {
            "cluster.x-k8s.io/delete-machine": "yes"
        }
        marked.append(obj["metadata"]["name"])
        return 200, {}, request.body

    apis = "http://localhost/apis"
    with responses.RequestsMock(
        assert_all_requests_are_fired=False,
        target="pykube.http.KubernetesHTTPAdapter._do_send",
    ) as rsps:
        rsps.get(
            f"{apis}/{objects.Machine.version}/namespaces/magnum-system/machines",
            json={"items": machines},
        )
        rsps.add_callback(
            responses.PATCH,
            re.compile(
                f"{apis}/{objects.Machine.version}/namespaces/magnum-system/machines/"
            ),
            callback=mark,
        )
        path = "infrastructure.cluster.x-k8s.io/v1alpha1/namespaces/magnum-system"
        for obj in machines:
            name = obj["metadata"]["name"]
            rsps.get(
                f"{apis}/{path}/openstackservers/{name}",
                json=servers.get(name, {}),
                status=200 if name in servers else 404,
            )

        ubuntu_driver.resize_cluster(
            context, cluster, None, 1, nodes_to_remove, node_group
        )

    assert sorted(marked) == expected
    update.assert_called_once_with(context, cluster, node_group, flavor_id=None)


def _capi_cluster(flavor="small", replicas=3):
    return objects.Cluster(
        None,
        {
            "metadata": {"name": "kube-abcde", "namespace": "magnum-system"},
            "spec": {
                "topology": {
                    "version": "v1.37.3",
                    "controlPlane": {"replicas": replicas},
                    "variables": [
                        {"name": "flavor", "value": "worker"},
                        {"name": "controlPlaneFlavor", "value": flavor},
                    ],
                }
            },
        },
    )


@pytest.mark.parametrize(
    "replicas,flavor_id,expected",
    [
        (3, "large-id", (3, "large")),
        (3, "large", (3, "large")),
        (5, "large", (5, "large")),
        (5, None, (5, "small")),
        # Nothing changes
        (3, "small-id", None),
        (3, None, None),
    ],
)
def test_update_control_plane_node_group(
    context, mocker, ubuntu_driver, replicas, flavor_id, expected
):
    ubuntu_driver.k8s_api = mocker.Mock()
    capi_cluster = _capi_cluster()
    mocker.patch(
        "magnum_cluster_api.objects.Cluster.for_magnum_cluster",
        return_value=capi_cluster,
    )
    mocker.patch("magnum_cluster_api.utils.validate_nodegroup")
    update = mocker.patch("magnum_cluster_api.utils.kube_apply_patch")
    clean_up = mocker.patch.object(
        ubuntu_driver, "_delete_failed_control_plane_machines"
    )
    flavors = [
        sdk_flavor.Flavor(id=f"{name}-id", name=name) for name in ("small", "large")
    ]
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api"
    ).return_value.list_flavors.return_value = flavors
    node_group = mocker.Mock(role="master", node_count=replicas)

    cluster = mocker.Mock(labels={}, status="UPDATE_COMPLETE")

    ubuntu_driver._update_nodegroup(context, cluster, node_group, flavor_id=flavor_id)

    topology = capi_cluster.obj["spec"]["topology"]
    assert (
        topology["controlPlane"]["replicas"],
        capi_cluster.get_variable("controlPlaneFlavor"),
    ) == (expected or (3, "small"))
    assert topology["variables"][0] == {"name": "flavor", "value": "worker"}
    assert update.called is bool(expected)
    assert clean_up.called is bool(flavor_id)
    assert cluster.status == ("UPDATE_IN_PROGRESS" if expected else "UPDATE_COMPLETE")


@pytest.mark.parametrize("code,calls", [(409, 2), (500, 1)])
def test_update_nodegroup_retries_conflicts(
    context, mocker, ubuntu_driver, code, calls
):
    error = pykube.exceptions.HTTPError(code, "conflict")
    once = mocker.patch.object(
        ubuntu_driver, "_update_nodegroup_once", side_effect=[error, None]
    )

    if code == 409:
        ubuntu_driver._update_nodegroup(context, mocker.Mock(), mocker.Mock())
    else:
        with pytest.raises(pykube.exceptions.HTTPError):
            ubuntu_driver._update_nodegroup(context, mocker.Mock(), mocker.Mock())

    assert once.call_count == calls


def test_update_nodegroup_gives_up_after_conflicts(context, mocker, ubuntu_driver):
    mocker.patch.object(
        ubuntu_driver,
        "_update_nodegroup_once",
        side_effect=pykube.exceptions.HTTPError(409, "conflict"),
    )

    with pytest.raises(pykube.exceptions.HTTPError):
        ubuntu_driver._update_nodegroup(context, mocker.Mock(), mocker.Mock())


@pytest.mark.parametrize(
    "spec,status,server_state,deleted",
    [
        ({}, {}, "ERROR", True),
        ({}, {}, "BUILD", False),
        ({}, {}, None, False),
        # These were nodes, so they may be a member of etcd
        ({"providerID": "openstack:///id"}, {}, "ERROR", False),
        ({}, {"nodeRef": {"name": "node"}}, "ERROR", False),
    ],
)
def test_delete_failed_control_plane_machines(
    mocker, ubuntu_driver, spec, status, server_state, deleted
):
    ubuntu_driver.k8s_api = mocker.Mock()
    machine = objects.Machine(
        ubuntu_driver.k8s_api,
        {
            "metadata": {"name": "machine", "namespace": "magnum-system"},
            "spec": {"infrastructureRef": {"name": "machine"}, **spec},
            "status": status,
        },
    )
    mocker.patch(
        "magnum_cluster_api.objects.Machine.objects"
    ).return_value.filter.return_value = [machine]
    mocker.patch(
        "magnum_cluster_api.objects.OpenStackServer.objects"
    ).return_value.get_or_none.return_value = (
        mocker.Mock(obj={"status": {"instanceState": server_state}})
        if server_state
        else None
    )
    delete = mocker.patch.object(objects.Machine, "delete")

    ubuntu_driver._delete_failed_control_plane_machines(
        mocker.Mock(stack_id="kube-abcde")
    )

    assert delete.called is deleted


@pytest.mark.parametrize(
    "machines,expected",
    [
        (["large", "large", "large"], fields.ClusterStatus.UPDATE_COMPLETE),
        # The control plane still reports that the old nodes are up to date
        (["small", "small", "small"], fields.ClusterStatus.UPDATE_IN_PROGRESS),
        (["small", "large", "large"], fields.ClusterStatus.UPDATE_IN_PROGRESS),
    ],
)
def test_update_cluster_control_plane_status_waits_for_flavor(
    context, mocker, ubuntu_driver, machines, expected
):
    ubuntu_driver.k8s_api = mocker.Mock()
    cluster = mocker.Mock(stack_id="kube-abcde", labels={})
    cluster.default_ng_master = mocker.Mock(
        node_count=3, status=fields.ClusterStatus.UPDATE_IN_PROGRESS
    )
    mocker.patch(
        "magnum_cluster_api.objects.Cluster.for_magnum_cluster_or_none",
        return_value=_capi_cluster(flavor="large"),
    )
    mocker.patch(
        "magnum_cluster_api.resources.get_control_plane",
        return_value=objects.KubeadmControlPlane(
            None,
            {
                "metadata": {"generation": 1},
                "spec": {"version": "v1.37.3"},
                "status": {
                    "observedGeneration": 1,
                    "ready": True,
                    "replicas": 3,
                    "updatedReplicas": 3,
                    "readyReplicas": 3,
                },
            },
        ),
    )
    machine_filter = mocker.patch(
        "magnum_cluster_api.objects.OpenStackMachine.objects"
    ).return_value.filter
    machine_filter.return_value = [
        mocker.Mock(obj={"spec": {"flavor": flavor}}) for flavor in machines
    ]

    ubuntu_driver.update_cluster_control_plane_status(context, cluster)

    assert cluster.default_ng_master.status == expected
    assert machine_filter.call_args.kwargs["selector"] == {
        "cluster.x-k8s.io/cluster-name": "kube-abcde",
        "cluster.x-k8s.io/control-plane": "",
    }
