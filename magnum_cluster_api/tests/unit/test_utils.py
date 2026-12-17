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

import sys
import textwrap
import types
from unittest import mock

import keystoneauth1.noauth
import keystoneauth1.session
import pykube
import pytest
import responses
from eventlet import tpool  # type: ignore
from magnum.common import exception
from magnum.tests.unit.objects import utils as magnum_test_utils  # type: ignore
from openstack import connection as sdk_connection
from openstack.compute.v2 import flavor as sdk_flavor
from openstack.load_balancer.v2 import load_balancer as sdk_load_balancer
from oslo_serialization import base64, jsonutils
from oslo_utils import uuidutils
from oslotest import base

from magnum_cluster_api import exceptions, utils


def test_generate_cluster_api_name(mocker):
    mock_cluster_exists = mocker.patch("magnum_cluster_api.utils.cluster_exists")
    mock_cluster_exists.return_value = False

    api = mocker.Mock()

    cluster_api_name = utils.generate_cluster_api_name(api)

    # NOTE(mnaser): We need to make sure that the cluster_api_name is shorter
    #               than X characters so the node names are under 63 characters
    potential_node_name = "-".join(
        [cluster_api_name, "default-worker", "abcde", "abcdefghij"]
    )

    assert len(potential_node_name) <= 63


class TestGenerateCloudControllerManagerConfig:
    @pytest.fixture(autouse=True)
    def setup(self, context, pykube_api, mocker):
        self.context = context
        self.pykube_api = pykube_api

        self.cluster = magnum_test_utils.get_test_cluster(context, labels={})
        self.cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            self.context
        )

        mock_get_openstack_api = mocker.patch(
            "magnum_cluster_api.clients.get_openstack_api"
        ).return_value
        mock_get_openstack_api.url_for.return_value = "http://localhost/v3"

    def _response_for_cloud_config_secret(self):
        return responses.Response(
            responses.GET,
            "http://localhost/api/%s/namespaces/%s/%s/%s"
            % (
                pykube.Secret.version,
                "magnum-system",
                pykube.Secret.endpoint,
                utils.get_cluster_api_cloud_config_secret_name(self.cluster),
            ),
            json={
                "data": {
                    "clouds.yaml": base64.encode_as_text(
                        jsonutils.dumps(
                            {
                                "clouds": {
                                    "default": {
                                        "region_name": "RegionOne",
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

    def test_generate_cloud_controller_manager_config(self, mocker, requests_mock):
        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=amphorav2
            lb-method=ROUND_ROBIN
            create-monitor=True
            """
        )

    def test_generate_cloud_controller_manager_config_for_amphora(self, requests_mock):
        self.cluster.labels = {"octavia_provider": "amphora"}

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=amphora
            lb-method=ROUND_ROBIN
            create-monitor=True
            """
        )

    def test_generate_cloud_controller_manager_config_for_amphora_without_monitor(
        self, requests_mock
    ):
        self.cluster.labels = {
            "octavia_provider": "ovn",
            "octavia_lb_healthcheck": "False",
        }

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=ovn
            lb-method=SOURCE_IP_PORT
            create-monitor=False
            """
        )

    def test_generate_cloud_controller_manager_config_for_ovn(self, requests_mock):
        self.cluster.labels = {"octavia_provider": "ovn"}

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=ovn
            lb-method=SOURCE_IP_PORT
            create-monitor=True
            """
        )

    def test_generate_cloud_controller_manager_config_for_ovn_with_correct_algorithm(
        self, requests_mock
    ):
        self.cluster.labels = {
            "octavia_provider": "ovn",
            "octavia_lb_algorithm": "SOURCE_IP_PORT",
        }

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=ovn
            lb-method=SOURCE_IP_PORT
            create-monitor=True
            """
        )

    def test_generate_cloud_controller_manager_config_for_ovn_with_invalid_algorithm(
        self, requests_mock
    ):
        self.cluster.labels = {
            "octavia_provider": "ovn",
            "octavia_lb_algorithm": "ROUND_ROBIN",
        }

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            with pytest.raises(exceptions.InvalidOctaviaLoadBalancerAlgorithm):
                utils.generate_cloud_controller_manager_config(
                    self.context, self.pykube_api, self.cluster
                )


class TestGenerateSystemdProxyConfig:
    def test_with_proxy(self, context):
        cluster = magnum_test_utils.get_test_cluster(context, labels={})
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context,
            http_proxy="http://proxy.example.com:3128",
            https_proxy="https://proxy.example.com:3128",
            no_proxy="localhost,127.0.0.1",
        )

        config = utils.generate_systemd_proxy_config(cluster)

        assert "[Service]" in config
        assert 'Environment="http_proxy=http://proxy.example.com:3128"' in config
        assert 'Environment="https_proxy=https://proxy.example.com:3128"' in config
        assert 'Environment="no_proxy=localhost,127.0.0.1"' in config

    def test_without_proxy(self, context):
        cluster = magnum_test_utils.get_test_cluster(context, labels={})
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context, http_proxy=None, https_proxy=None, no_proxy=None
        )

        config = utils.generate_systemd_proxy_config(cluster)

        assert config == ""


class TestGenerateAptProxyConfig:
    def test_with_proxy(self, context):
        cluster = magnum_test_utils.get_test_cluster(context, labels={})
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context,
            http_proxy="http://proxy.example.com:3128",
            https_proxy="https://proxy.example.com:3128",
        )

        config = utils.generate_apt_proxy_config(cluster)

        assert 'Acquire::http::Proxy "http://proxy.example.com:3128"' in config
        assert 'Acquire::https::Proxy "https://proxy.example.com:3128"' in config

    def test_without_proxy(self, context):
        cluster = magnum_test_utils.get_test_cluster(context, labels={})
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context, http_proxy=None, https_proxy=None
        )

        config = utils.generate_apt_proxy_config(cluster)

        assert config == ""


@pytest.mark.parametrize("cluster_distro", ["debian", "debian-13"])
def test_get_operating_system_for_debian(context, cluster_distro):
    cluster = magnum_test_utils.get_test_cluster(context, labels={})
    cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
        context,
        cluster_distro=cluster_distro,
    )

    assert utils.get_operating_system(cluster) == "debian"


class TestUtils(base.BaseTestCase):
    """Test case for utils."""

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_uuid(self, mock_get_network):
        context = mock.Mock()
        fixed_network = uuidutils.generate_uuid()

        network = utils.get_fixed_network_id(context, fixed_network)

        mock_get_network.assert_not_called()
        self.assertEqual(fixed_network, network)

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_name(self, mock_get_network):
        context = mock.Mock()
        fixed_network = "fake-network"

        network_id = uuidutils.generate_uuid()
        mock_get_network.return_value = network_id

        network = utils.get_fixed_network_id(context, fixed_network)

        mock_get_network.assert_called_once_with(
            context, fixed_network, source="name", target="id", external=False
        )
        self.assertEqual(network_id, network)

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_no_fixed_network(self, mock_get_network):
        context = mock.Mock()

        network = utils.get_fixed_network_id(context, None)

        mock_get_network.assert_not_called()
        self.assertEqual(None, network)

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_missing_network(self, mock_get_network):
        context = mock.Mock()
        fixed_network = "fake-network"

        mock_get_network.side_effect = exception.FixedNetworkNotFound(
            network=fixed_network
        )

        self.assertRaises(
            exception.FixedNetworkNotFound,
            utils.get_fixed_network_id,
            context,
            fixed_network,
        )

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_multiple_networks(self, mock_get_network):
        context = mock.Mock()
        fixed_network = "fake-network"

        mock_get_network.side_effect = exception.Conflict(
            "Multiple networks exist with same name '%s'. Please use the "
            "network ID instead." % fixed_network
        )

        self.assertRaises(
            exception.Conflict,
            utils.get_fixed_network_id,
            context,
            fixed_network,
        )


@responses.activate
def test_delete_ingress_secrets(mocker):
    url = "http://barbican.example.com/v1/secrets"
    names = {
        "a": "kube_ingress_cluster-id_default_web_tls_0123456789abcdef",
        "b": "kube_ingress_other-cluster_default_web_tls_0123456789abcdef",
        "c": "kube_ingress_cluster-id2_default_web_tls",
        "d": "my-secret",
        "e": None,
    }
    secrets = [
        {"name": name, "secret_ref": f"{url}/{secret_id}"}
        for secret_id, name in names.items()
    ]
    version = {
        "id": "v1",
        "status": "CURRENT",
        "links": [{"rel": "self", "href": "http://barbican.example.com/v1/"}],
    }
    responses.get("http://barbican.example.com/v1", json={"version": version})
    responses.get(url, json={"secrets": secrets, "total": len(secrets)})
    deletion = responses.delete(f"{url}/a", status=204)
    key_manager = sdk_connection.Connection(
        session=keystoneauth1.session.Session(auth=keystoneauth1.noauth.NoAuth()),
        key_manager_endpoint_override="http://barbican.example.com/v1",
    ).key_manager
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api"
    ).return_value.key_manager.return_value = key_manager
    warning = mocker.patch("magnum_cluster_api.utils.LOG.warning")

    utils.delete_ingress_secrets(mocker.Mock(), mocker.Mock(uuid="cluster-id"))

    warning.assert_not_called()
    assert deletion.call_count == 1
    assert [c.request.url for c in responses.calls if c.request.method == "DELETE"] == [
        f"{url}/a"
    ]


@pytest.mark.parametrize("error", [None, Exception("no")])
def test_delete_ingress_secrets_does_not_block_deletion(mocker, error):
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api"
    ).return_value.key_manager = mocker.Mock(return_value=None, side_effect=error)

    utils.delete_ingress_secrets(mocker.Mock(), mocker.Mock(uuid="cluster-id"))


def test_delete_loadbalancers(mocker):
    ctx = mocker.Mock()
    cluster = mocker.Mock()
    cluster.uuid = "cluster-id"

    load_balancer = {
        "id": "lb-id",
        "description": "Kubernetes service from cluster cluster-id",
        "provisioning_status": "ACTIVE",
        "vip_port_id": "port-id",
    }
    unrelated_load_balancer = {
        "id": "other-lb-id",
        "description": "unrelated",
        "provisioning_status": "ACTIVE",
        "vip_port_id": "other-port-id",
    }
    octavia_admin_client = mocker.Mock()
    octavia_client = mocker.Mock()
    admin_clients = mocker.Mock()
    admin_clients.octavia.return_value = octavia_admin_client
    user_clients = mocker.Mock()
    user_clients.octavia.return_value = octavia_client
    user_clients.list_load_balancers.return_value = [
        load_balancer,
        unrelated_load_balancer,
    ]
    mocker.patch("magnum_cluster_api.utils.context.get_admin_context")
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api",
        side_effect=[admin_clients, user_clients],
    )
    delete_loadbalancers = mocker.patch(
        "magnum_cluster_api.utils.octavia._delete_loadbalancers",
        return_value={"lb-id"},
    )
    wait_for_lb_deleted = mocker.patch(
        "magnum_cluster_api.utils.octavia.wait_for_lb_deleted"
    )

    utils.delete_loadbalancers(ctx, cluster)

    delete_loadbalancers.assert_called_once_with(
        ctx,
        [load_balancer],
        cluster,
        octavia_admin_client,
        remove_fip=True,
    )
    wait_for_lb_deleted.assert_called_once_with(octavia_client, {"lb-id"})


def test_delete_loadbalancers_supports_sdk_load_balancer_proxy(mocker):
    ctx = mocker.Mock()
    cluster = mocker.Mock()
    cluster.uuid = "cluster-id"
    load_balancer = types.SimpleNamespace(
        id="lb-id",
        description="Kubernetes service from cluster cluster-id",
        provisioning_status="ACTIVE",
        vip_port_id="port-id",
    )
    unrelated_load_balancer = types.SimpleNamespace(
        id="other-lb-id",
        description="unrelated",
        provisioning_status="ACTIVE",
        vip_port_id="other-port-id",
    )
    octavia_client = types.SimpleNamespace(
        load_balancers=mocker.Mock(
            side_effect=[[load_balancer, unrelated_load_balancer], []]
        ),
        delete_load_balancer=mocker.Mock(),
    )
    admin_clients = mocker.Mock()
    user_clients = mocker.Mock()
    user_clients.octavia.return_value = octavia_client
    user_clients.list_load_balancers.side_effect = [
        [load_balancer, unrelated_load_balancer]
    ]
    mocker.patch("magnum_cluster_api.utils.context.get_admin_context")
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api",
        side_effect=[admin_clients, user_clients],
    )
    delete_floatingip = mocker.patch(
        "magnum_cluster_api.utils.neutron.delete_floatingip"
    )

    utils.delete_loadbalancers(ctx, cluster)

    octavia_client.delete_load_balancer.assert_called_once_with(
        load_balancer,
        ignore_missing=True,
        cascade=True,
    )
    delete_floatingip.assert_called_once_with(ctx, "port-id", cluster)


def test_delete_loadbalancers_skips_pending_sdk_load_balancers(mocker):
    ctx = mocker.Mock()
    cluster = mocker.Mock()
    cluster.uuid = "cluster-id"
    load_balancer = types.SimpleNamespace(
        id="lb-id",
        description="Kubernetes service from cluster cluster-id",
        provisioning_status="PENDING_DELETE",
        vip_port_id="port-id",
    )
    octavia_client = types.SimpleNamespace(
        load_balancers=mocker.Mock(return_value=[load_balancer]),
        delete_load_balancer=mocker.Mock(),
    )
    admin_clients = mocker.Mock()
    user_clients = mocker.Mock()
    user_clients.octavia.return_value = octavia_client
    user_clients.list_load_balancers.return_value = [load_balancer]
    mocker.patch("magnum_cluster_api.utils.context.get_admin_context")
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api",
        side_effect=[admin_clients, user_clients],
    )
    delete_floatingip = mocker.patch(
        "magnum_cluster_api.utils.neutron.delete_floatingip"
    )

    utils.delete_loadbalancers(ctx, cluster)

    octavia_client.delete_load_balancer.assert_not_called()
    delete_floatingip.assert_not_called()


def test_delete_loadbalancers_supports_generic_sdk_proxy(mocker):
    ctx = mocker.Mock()
    cluster = mocker.Mock()
    cluster.uuid = "cluster-id"
    load_balancer = types.SimpleNamespace(
        id="lb-id",
        description="Kubernetes service from cluster cluster-id",
        provisioning_status="ACTIVE",
        vip_port_id="port-id",
    )
    octavia_client = types.SimpleNamespace(
        _list=mocker.Mock(side_effect=[[load_balancer], []]),
        _delete=mocker.Mock(),
    )
    admin_clients = mocker.Mock()
    user_clients = mocker.Mock()
    user_clients.octavia.return_value = octavia_client
    user_clients.list_load_balancers.return_value = [load_balancer]
    mocker.patch("magnum_cluster_api.utils.context.get_admin_context")
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api",
        side_effect=[admin_clients, user_clients],
    )
    delete_floatingip = mocker.patch(
        "magnum_cluster_api.utils.neutron.delete_floatingip"
    )

    utils.delete_loadbalancers(ctx, cluster)

    octavia_client._delete.assert_called_once_with(
        sdk_load_balancer.LoadBalancer,
        load_balancer,
        ignore_missing=True,
    )
    assert load_balancer.cascade is True
    delete_floatingip.assert_called_once_with(ctx, "port-id", cluster)


def test_wait_for_sdk_loadbalancers_deleted_times_out(mocker):
    lb = types.SimpleNamespace(id="lb-id", provisioning_status="ACTIVE")
    octavia_client = types.SimpleNamespace(
        load_balancers=mocker.Mock(return_value=[lb])
    )
    mocker.patch("magnum_cluster_api.utils.CONF.cluster.pre_delete_lb_timeout", 1)
    mocker.patch("magnum_cluster_api.utils.time.time", side_effect=[0, 0, 2])
    sleep = mocker.patch("magnum_cluster_api.utils.time.sleep")

    with pytest.raises(Exception, match="Timeout waiting for the load balancers"):
        utils._wait_for_sdk_loadbalancers_deleted(octavia_client, {"lb-id"})

    sleep.assert_called_once_with(1)


class _FakeImage(dict):
    """Enough of an SDK Image for these tests: dict-like `get`, nothing else."""


@pytest.mark.parametrize(
    "image,expected",
    [
        # A node image from openstack-magnum-images: the property is set at
        # upload time (hack/glance/push.sh), so it needs nothing installed.
        (_FakeImage({"k8s_version": "1.37.0"}), True),
        # Some SDK versions hand unknown Glance properties back nested.
        (_FakeImage({"properties": {"k8s_version": "1.37.0"}}), True),
        # A plain distribution image - the only kind that exists for bare
        # metal, since a cloud image has no firmware and no console.
        (_FakeImage({"os_distro": "ubuntu"}), False),
        (_FakeImage({"properties": {"os_distro": "ubuntu"}}), False),
        # An empty property must not read as "present".
        (_FakeImage({"k8s_version": ""}), False),
        # Not knowing is not a reason to reinstall Kubernetes on a node.
        (None, True),
    ],
)
def test_image_has_kubernetes(image, expected):
    assert utils.image_has_kubernetes(image) is expected


def test_get_node_bootstrap_defaults_off_for_a_node_image():
    cluster = mock.Mock()
    cluster.labels = {"kube_tag": "v1.37.0"}

    values = utils.get_node_bootstrap(
        cluster, _FakeImage({"k8s_version": "1.37.0"}), {}
    )

    assert values["enabled"] is False
    # No leading "v": it is not part of the dl.k8s.io path the script builds.
    assert values["kubernetesVersion"] == "1.37.0"
    assert values["mirror"] == ""


def test_get_node_bootstrap_on_for_a_plain_image():
    cluster = mock.Mock()
    cluster.labels = {"kube_tag": "v1.37.0"}

    values = utils.get_node_bootstrap(cluster, _FakeImage({"os_distro": "ubuntu"}), {})

    assert values["enabled"] is True


@pytest.mark.parametrize(
    "override,image,expected",
    [
        # The label wins over the image in both directions: an image whose
        # Kubernetes is the wrong version can be forced to reinstall, and a
        # plain image can be told not to bother.
        ("true", _FakeImage({"k8s_version": "1.37.0"}), True),
        ("false", _FakeImage({"os_distro": "ubuntu"}), False),
    ],
)
def test_get_node_bootstrap_label_overrides_the_image(override, image, expected):
    cluster = mock.Mock()
    cluster.labels = {"kube_tag": "v1.37.0"}

    values = utils.get_node_bootstrap(cluster, image, {"node_bootstrap": override})

    assert values["enabled"] is expected


def test_get_node_bootstrap_node_group_label_beats_cluster_label():
    cluster = mock.Mock()
    cluster.labels = {"kube_tag": "v1.37.0", "node_bootstrap_mirror": "https://cluster"}

    values = utils.get_node_bootstrap(
        cluster,
        _FakeImage({"os_distro": "ubuntu"}),
        {"node_bootstrap_mirror": "https://nodegroup"},
    )

    assert values["mirror"] == "https://nodegroup"


def test_get_node_bootstrap_falls_back_to_cluster_labels():
    cluster = mock.Mock()
    cluster.labels = {"kube_tag": "v1.37.0", "node_bootstrap": "true"}

    # labels=None is the control-plane call site, which has no node group.
    values = utils.get_node_bootstrap(cluster, _FakeImage({"k8s_version": "1.37.0"}))

    assert values["enabled"] is True


def test_tpool_wrap_under_eventlet(mocker):
    mocker.patch("eventlet.patcher.is_monkey_patched", return_value=True)

    wrapped = utils.tpool_wrap(mock.sentinel.obj)

    assert isinstance(wrapped, tpool.Proxy)
    assert wrapped._obj is mock.sentinel.obj


def test_tpool_wrap_eventlet_not_patched(mocker):
    # A tpool.Proxy without monkey-patching hangs on calls from every native
    # thread but the first caller, which is how the conductor serves RPC.
    mocker.patch("eventlet.patcher.is_monkey_patched", return_value=False)

    assert utils.tpool_wrap(mock.sentinel.obj) is mock.sentinel.obj


def test_tpool_wrap_eventlet_not_imported(mocker):
    mocker.patch.dict(sys.modules)
    sys.modules.pop("eventlet.patcher", None)

    assert utils.tpool_wrap(mock.sentinel.obj) is mock.sentinel.obj


@pytest.mark.parametrize("network_driver", ["calico", "cilium"])
def test_validate_network_driver_supported(network_driver):
    utils.validate_network_driver(network_driver)


@pytest.mark.parametrize("network_driver", ["flannel", None, ""])
def test_validate_network_driver_unsupported(network_driver):
    with pytest.raises(exceptions.UnsupportedCNI) as exc_info:
        utils.validate_network_driver(network_driver)
    assert exc_info.value.code == 400


@pytest.mark.parametrize(
    "kube_tag", ["v1.31.0", "v1.35.5", "v1.36.0-rc.1", "v1.31.0+k3s1"]
)
def test_validate_kube_tag_present(kube_tag):
    assert utils.validate_kube_tag({"kube_tag": kube_tag}) == kube_tag


@pytest.mark.parametrize("labels", [None, {}, {"kube_tag": ""}, {"kube_tag": None}])
def test_validate_kube_tag_missing(labels):
    with pytest.raises(exceptions.KubeTagRequired) as exc_info:
        utils.validate_kube_tag(labels)
    assert exc_info.value.code == 400
    assert (
        str(exc_info.value).split(".", 1)[0] == "Cluster label 'kube_tag' is required"
    )
    assert utils.validate_kube_tag(labels, required=False) is None


@pytest.mark.parametrize(
    "kube_tag",
    [
        "1.31.0",
        "v1.31",
        "not-a-semver",
        "vfoo",
        " ",
        " v1.31.0",
        "v1.31.0\n",
        0,
        False,
        123,
    ],
)
def test_validate_kube_tag_invalid(kube_tag):
    with pytest.raises(exceptions.InvalidKubeTag) as exc_info:
        utils.validate_kube_tag({"kube_tag": kube_tag})
    assert exc_info.value.code == 400
    assert str(exc_info.value).split(".", 1)[0] == "Invalid 'kube_tag' label"
    with pytest.raises(exceptions.InvalidKubeTag):
        utils.validate_kube_tag({"kube_tag": kube_tag}, required=False)


def test_validate_cluster_uses_explicit_master_count(mocker):
    ctx = mocker.Mock()
    cluster = mock.Mock()
    cluster.cluster_template.network_driver = "calico"
    cluster.labels = {"kube_tag": "v1.31.0"}
    cluster.master_count = 0
    cluster.fixed_network = None
    cluster.fixed_subnet = None

    utils.validate_cluster(ctx, cluster, master_count=3)

    for bad_count in (0, -1, 2):
        with pytest.raises(exceptions.ClusterMasterCountEven) as exc_info:
            utils.validate_cluster(ctx, cluster, master_count=bad_count)
        assert exc_info.value.code == 400

    cluster.master_count = 1
    utils.validate_cluster(ctx, cluster)


def test_validate_cluster_missing_kube_tag(mocker):
    ctx = mocker.Mock()
    cluster = mock.Mock()
    cluster.cluster_template.network_driver = "cilium"
    cluster.labels = {}
    cluster.master_count = 1
    cluster.fixed_network = None
    cluster.fixed_subnet = None

    with pytest.raises(exceptions.KubeTagRequired):
        utils.validate_cluster(ctx, cluster, master_count=1)


@pytest.mark.parametrize("name", ["default-worker", "pool.1", "a"])
def test_validate_nodegroup_name_valid(name):
    ng = mock.Mock()
    ng.name = name
    utils.validate_nodegroup_name(ng)


@pytest.mark.parametrize(
    "name", ["Invalid_Name", "invalid_name", "a@b", "-bad", "bad-"]
)
def test_validate_nodegroup_name_invalid(name):
    ng = mock.Mock()
    ng.name = name
    with pytest.raises(exceptions.MachineInvalidName) as exc_info:
        utils.validate_nodegroup_name(ng)
    assert exc_info.value.code == 400


@pytest.mark.parametrize(
    "value",
    [
        "a=b",
        '["a"]',
        '{"a": 1}',
        '{"a": "%s"}' % ("x" * 256),
        '{"": "b"}',
        '{"a/b": "c"}',
        '{"magnum_cluster_uuid": "someone-else"}',
    ],
)
def test_validate_server_metadata_rejects(value):
    with pytest.raises(exceptions.InvalidServerMetadata):
        utils.validate_server_metadata({"server_metadata": value})


@pytest.mark.parametrize("labels", [None, {}, {"server_metadata": ""}])
def test_validate_server_metadata_is_optional(labels):
    assert utils.validate_server_metadata(labels) == {}


def _flavor(name, vcpus=4, ram=8192, architecture=None):
    return sdk_flavor.Flavor(
        id=f"{name}-id",
        name=name,
        vcpus=vcpus,
        ram=ram,
        extra_specs={"hw:architecture": architecture} if architecture else {},
    )


@pytest.mark.parametrize(
    "changes,flavor,error",
    [
        ({}, "large", None),
        # Smaller is fine too, as long as kubeadm accepts it
        ({}, "smaller", None),
        ({}, "tiny", "needs 2 VCPUs"),
        ({}, "arm", "aarch64"),
        ({}, "huge", "64 VCPUs at first, the quota has 12 left"),
        # One for each new node and one to replace the others
        ({"node_count": 5}, "large", "24 VCPUs at first"),
        # Nothing changes
        ({"flavor_id": "huge"}, "huge", None),
        # Such as to go back to the old flavor when the update is stuck
        ({"status": "UPDATE_FAILED"}, "huge", None),
        # The quota would be the one of the administrator
        ({"project_id": "other"}, "huge", None),
        ({"role": "worker"}, "large", "only the control plane"),
        ({"master_lb_enabled": False}, "large", "load balancer"),
        ({"labels": {"control_plane_provider": "kamaji"}}, "large", "hosted"),
        ({"flavor_id": "retired"}, "large", None),
        # The image decides when the flavors don't say it
        ({"flavor_id": "smaller-id"}, "arm", "x86_64, the flavor is for aarch64"),
        ({"image_architecture": None}, "arm", "x86_64, the flavor is for aarch64"),
        ({"image_architecture": None, "flavor_id": "smaller-id"}, "arm", None),
    ],
)
def test_validate_control_plane_flavor(mocker, changes, flavor, error):
    osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api").return_value
    osc.list_flavors.return_value = [
        _flavor("small", architecture="x86_64"),
        _flavor("large", vcpus=8, ram=16384, architecture="x86_64"),
        _flavor("smaller", vcpus=2, ram=2048),
        _flavor("tiny", vcpus=1),
        _flavor("arm", architecture="aarch64"),
        _flavor("huge", vcpus=64),
    ]
    osc.get_compute_limits.return_value = mocker.Mock(
        instances=10,
        instances_used=5,
        total_cores=20,
        total_cores_used=8,
        total_ram=-1,
        total_ram_used=40960,
    )
    mocker.patch(
        "magnum_cluster_api.utils.lookup_image",
        return_value=mocker.Mock(
            architecture=changes.get("image_architecture", "x86_64")
        ),
    )
    cluster = mocker.Mock(
        project_id=changes.get("project_id", "project"),
        master_lb_enabled=changes.get("master_lb_enabled", True),
        labels=changes.get("labels", {}),
        status=changes.get("status", "UPDATE_COMPLETE"),
    )
    node_group = mocker.Mock(
        role=changes.get("role", "master"),
        flavor_id=changes.get("flavor_id", "small-id"),
        node_count=3,
    )
    args = (
        mocker.Mock(project_id="project"),
        cluster,
        node_group,
        flavor,
        changes.get("node_count", 3),
    )

    if error is None:
        utils.validate_control_plane_flavor(*args)
    else:
        with pytest.raises(exceptions.UnsupportedFlavorChange, match=error):
            utils.validate_control_plane_flavor(*args)
