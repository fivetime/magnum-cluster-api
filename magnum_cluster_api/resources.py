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

import abc
import glob
import math
import os
import types
import typing
from importlib import resources as importlib_resources

import certifi
import pykube  # type: ignore
import yaml
from magnum import objects as magnum_objects  # type: ignore
from magnum.common import context, neutron  # type: ignore
from magnum.common import utils as magnum_utils  # type: ignore
from magnum.common.cert_manager import cert_manager  # type: ignore
from magnum.common.x509 import operations as x509  # type: ignore
from magnum.conductor.handlers.common import (
    cert_manager as cert_manager_handlers,  # type: ignore
)
from oslo_config import cfg  # type: ignore
from oslo_serialization import base64  # type: ignore
from oslo_utils import encodeutils  # type: ignore

from magnum_cluster_api import (
    clients,
    helm,
    image_utils,
    images,
    magnum_cluster_api,
    objects,
    utils,
)
from magnum_cluster_api.integrations import cinder, manila

CONF = cfg.CONF
CALICO_TAG = "v3.33.1"

CLUSTER_CLASS_NODE_VOLUME_DETACH_TIMEOUT = "300s"  # seconds

AUTOSCALE_ANNOTATION_MIN = "cluster.x-k8s.io/cluster-api-autoscaler-node-group-min-size"
AUTOSCALE_ANNOTATION_MAX = "cluster.x-k8s.io/cluster-api-autoscaler-node-group-max-size"

DEFAULT_POD_CIDR = "10.100.0.0/16"

# Container runtime handlers that openstack-magnum-images bakes into the node
# image, as a containerd handler name in /etc/containerd/conf.d.
#
# The image can only ship the node-side half. A RuntimeClass is a cluster-scoped
# object, and the RuntimeClass admission controller resolves it before the pod is
# ever persisted, so without an object naming the handler a tenant writing
# `runtimeClassName: gvisor` gets a Forbidden, not a scheduling failure. Nothing
# else creates one, so the driver does.
#
# Created unconditionally, for every cluster. This is usability, not a boundary:
# the worker nodes belong to the tenant, who can add handlers and RuntimeClasses
# with a privileged DaemonSet whatever we do here. Gating it behind a label would
# only make the supported path harder to find.
#
# Every handler the node image registers. All six were measured on a cluster
# built from that image with nothing changed by hand, one pod per handler
# reading /proc/version, twice: gvisor reports 4.19.0-gvisor, the five kata
# handlers each boot a real 6.18.35 guest, and a pod with no runtimeClassName
# stays on the node's own 6.8.0 kernel under crun.
#
# This list was twice a subset, and both times the runtime was blamed for a node
# fault. Every kata-qemu sandbox failed with "kvm run failed Bad address" because
# a container's own 64 MiB /dev/shm propagates into the host mount namespace and
# is mounted over the host's, so the file kata backs 2048 MB of guest memory with
# could not be backed. Sizing /dev/shm did not help - it sizes the mount
# underneath. The node image now keeps /dev/shm private, and nothing is left out.
#
# The rule this list follows has not changed: it names what was measured, not
# what the image registers, because a RuntimeClass whose handler cannot start
# admits the pod and then fails it at container creation - a far worse error than
# the Forbidden that omitting it produces. Today those two sets are the same.
#
# "kata" is the handler to ask for when a pod wants a VM and does not mind which
# VMM: the node image and nodeBootstrap both point it at Dragonball.
NODE_IMAGE_RUNTIME_HANDLERS = (
    "gvisor",
    "kata",
    "kata-qemu",
    "kata-clh",
    "kata-qemu-runtime-rs",
    "kata-clh-runtime-rs",
    "kata-dragonball",
)


def node_image_runtime_handlers(image) -> tuple:
    """The RuntimeClasses a cluster built from ``image`` can actually serve.

    The list above is what nodeBootstrap installs, so it is the answer for a
    plain distribution image. A prebuilt node image answers for itself: the
    pipeline that builds it starts a pod under every handler it registered
    before it makes the image public, and records the set in Glance as
    ``kata_handlers`` (plus ``runsc_version`` when gvisor is there). Reading it
    means a RuntimeClass is never created for a handler the image lacks - the
    images built before "kata" existed would otherwise get a "kata"
    RuntimeClass that admits a pod and then fails it.

    A prebuilt image from before ``kata_handlers`` was recorded carries the
    original five plus gvisor, which is what this falls back to.
    """
    if image is None or not utils.image_has_kubernetes(image):
        return NODE_IMAGE_RUNTIME_HANDLERS

    def prop(key):
        value = image.get(key)
        if not value:
            value = (image.get("properties") or {}).get(key)
        return value

    recorded = prop("kata_handlers")
    if recorded is None:
        return tuple(h for h in NODE_IMAGE_RUNTIME_HANDLERS if h != "kata")

    handlers = ["gvisor"] if prop("runsc_version") else []
    handlers += [h.strip() for h in str(recorded).split(",") if h.strip()]
    return tuple(handlers)


class ClusterAutoscalerHelmRelease:
    def __init__(self, api, cluster) -> None:
        self.cluster = cluster

    @property
    def apply(self):
        image = images.get_cluster_autoscaler_image(
            utils.get_kube_tag(self.cluster),
        )
        image_repo, image_tag = image.split(":", 1)

        return helm.UpgradeReleaseCommand(
            namespace="magnum-system",
            release_name=self.cluster.stack_id,
            chart_ref=os.path.join(
                str(importlib_resources.files("magnum_cluster_api") / "charts"),
                "cluster-autoscaler/",
            ),
            values={
                "fullnameOverride": f"{self.cluster.stack_id}-autoscaler",
                "cloudProvider": "clusterapi",
                "clusterAPIMode": "kubeconfig-incluster",
                "clusterAPIKubeconfigSecret": f"{self.cluster.stack_id}-kubeconfig",
                "autoDiscovery": {
                    "clusterName": self.cluster.stack_id,
                    "namespace": "magnum-system",
                },
                # Everything the autoscaler touches on the management cluster
                # is in one namespace. A ClusterRole would let the autoscaler
                # of a tenant's cluster read and evict pods everywhere, and
                # would need Magnum itself to hold those permissions.
                "rbac": {
                    "clusterScoped": False,
                },
                "image": {
                    "repository": image_repo,
                    "tag": image_tag,
                },
                "nodeSelector": {
                    "openstack-control-plane": "enabled",
                },
                "extraArgs": {
                    "logtostderr": True,
                    "stderrthreshold": "info",
                    "v": 4,
                    "enforce-node-group-min-size": True,
                },
            },
        )

    @property
    def delete(self):
        return helm.DeleteReleaseCommand(
            namespace="magnum-system",
            release_name=self.cluster.stack_id,
            skip_missing=True,
        )


class ClusterServerGroups:
    def __init__(
        self, context: context.RequestContext, cluster: magnum_objects.Cluster
    ) -> None:
        self.cluster = cluster
        self.context = context
        self.osc = clients.get_openstack_api(self.context)

    def apply(self):
        # Create a server group for controlplane
        if not utils.is_control_plane_hosted(self.cluster):
            utils.ensure_controlplane_server_group(
                ctx=self.context, cluster=self.cluster
            )

        # Create a server group per a nodegroup
        for ng in self.cluster.nodegroups:
            if ng.role == "master":
                continue
            utils.ensure_worker_server_group(
                ctx=self.context, cluster=self.cluster, node_group=ng
            )

    def delete(self):
        # delete controlplane server group
        utils.delete_controlplane_server_group(ctx=self.context, cluster=self.cluster)

        # Create worker server groups
        for ng in self.cluster.nodegroups:
            if ng.role == "master":
                continue

            utils.delete_worker_server_group(
                ctx=self.context, cluster=self.cluster, node_group=ng
            )


class Base(abc.ABC):
    def __init__(self, api: magnum_cluster_api.KubeClient, namespace="magnum-system"):
        self.api = api
        self.namespace = namespace

    @property
    @abc.abstractmethod
    def api_version(self) -> str:
        pass

    @property
    @abc.abstractmethod
    def kind(self) -> str:
        pass

    @property
    @abc.abstractmethod
    def name(self) -> str:
        pass

    @abc.abstractmethod
    def get_object(self) -> dict:
        pass

    def get_resource(self) -> dict:
        resource = self.get_object()

        resource["apiVersion"] = self.api_version
        resource["kind"] = self.kind

        resource.setdefault("metadata", {})
        resource["metadata"].setdefault("name", self.name)
        if self.kind != "Namespace":
            resource["metadata"].setdefault("namespace", self.namespace)

        return resource

    def apply(self):
        resource = self.get_resource()
        self.api.create_or_update(resource)

    def delete(self) -> None:
        self.api.delete(
            self.api_version, self.kind, self.name, namespace=self.namespace
        )


class ClusterBase(Base):
    def __init__(
        self, api: magnum_cluster_api.KubeClient, cluster: magnum_objects.Cluster
    ):
        super().__init__(api)
        self.cluster = cluster

    @property
    def name(self) -> str:
        return self.cluster.uuid

    @property
    def labels(self) -> dict:
        return {
            "cluster-uuid": self.cluster.uuid,
        }


class CloudProviderClusterResourcesSecret(ClusterBase):
    def __init__(
        self,
        context: context.RequestContext,
        api: magnum_cluster_api.KubeClient,
        pykube_api: pykube.HTTPClient,
        cluster: magnum_objects.Cluster,
        namespace: str = "magnum-system",
    ):
        self.context = context
        self.api = api
        self.pykube_api = pykube_api
        self.cluster = cluster
        self.namespace = namespace

    @property
    def api_version(self) -> str:
        return "v1"

    @property
    def kind(self) -> str:
        return "Secret"

    @property
    def name(self) -> str:
        return f"{self.cluster.stack_id}-cloud-provider"

    def get_object(self) -> dict:
        data = {
            **magnum_cluster_api.Driver.get_cloud_provider_cluster_resource_secret_data(
                self.cluster
            ),
            **{
                "cloud-config-secret.yaml": yaml.dump(
                    {
                        "apiVersion": pykube.Secret.version,
                        "kind": pykube.Secret.kind,
                        "metadata": {
                            "name": "cloud-config",
                            "namespace": "kube-system",
                        },
                        "stringData": {
                            "cloud.conf": utils.generate_cloud_controller_manager_config(
                                self.context,
                                self.pykube_api,
                                self.cluster,
                            ),
                            "ca.crt": magnum_utils.get_openstack_ca(),
                        },
                    }
                ),
            },
        }

        # RuntimeClasses are cluster-wide but the pods they admit land on
        # workers, so the default worker node group's image decides the set.
        osc = clients.get_openstack_api(self.context)
        worker_ng = getattr(self.cluster, "default_ng_worker", None)
        worker_image = (
            utils.lookup_image(osc, worker_ng.image_id)
            if worker_ng is not None and worker_ng.image_id
            else None
        )

        data = {
            **data,
            **{
                f"runtimeclass-{handler}.yaml": yaml.dump(
                    {
                        "apiVersion": objects.RuntimeClass.version,
                        "kind": objects.RuntimeClass.kind,
                        "metadata": {
                            "name": handler,
                        },
                        "handler": handler,
                    }
                )
                for handler in node_image_runtime_handlers(worker_image)
            },
        }

        if cinder.is_enabled(self.cluster):
            volume_types = osc.list_volume_types()
            default_volume_type = osc.get_default_volume_type()
            # NOTE: Only an explicit "WaitForFirstConsumer" changes the binding
            #       mode, so an unexpected value keeps the default behaviour
            #       instead of producing a StorageClass that gets rejected.
            volume_binding_mode = (
                "WaitForFirstConsumer"
                if self.cluster.labels.get("cinder_csi_volume_binding_mode", "").lower()
                == "waitforfirstconsumer"
                else "Immediate"
            )
            data = {
                **data,
                **magnum_cluster_api.Driver.get_cinder_csi_cluster_resource_secret_data(
                    self.cluster
                ),
                **{
                    f"storageclass-block-{vt.name}.yaml": yaml.dump(
                        {
                            "apiVersion": objects.StorageClass.version,
                            "allowVolumeExpansion": True,
                            "kind": objects.StorageClass.kind,
                            "metadata": {
                                "annotations": (
                                    {
                                        "storageclass.kubernetes.io/is-default-class": "true"
                                    }
                                    if default_volume_type.name == vt.name
                                    else {}
                                ),
                                "name": "block-%s" % utils.convert_to_rfc1123(vt.name),
                            },
                            "provisioner": "cinder.csi.openstack.org",
                            "parameters": {
                                "type": vt.name,
                            },
                            "reclaimPolicy": "Delete",
                            "volumeBindingMode": volume_binding_mode,
                        }
                    )
                    for vt in volume_types
                    if vt.name != "__DEFAULT__"
                },
            }

        if manila.is_enabled(self.cluster):
            share_types = osc.manila().share_types.list()
            share_network_id = self.cluster.labels.get("manila_csi_share_network_id")
            cert_share_types = CONF.manila_csi.client_certificate_share_types
            data = {
                **data,
                **magnum_cluster_api.Driver.get_manila_csi_cluster_resource_secret_data(
                    self.cluster,
                    client_certificate_image_repository=(
                        CONF.manila_csi.client_certificate_image_repository
                        if cert_share_types
                        else None
                    ),
                    client_certificate_image_tag=(
                        CONF.manila_csi.client_certificate_image_tag
                        if cert_share_types
                        else None
                    ),
                ),
                **{
                    "manila-csi-secret.yaml": yaml.dump(
                        {
                            "apiVersion": pykube.Secret.version,
                            "kind": pykube.Secret.kind,
                            "metadata": {
                                "name": "csi-manila-secrets",
                                "namespace": "kube-system",
                            },
                            "stringData": utils.generate_manila_csi_cloud_config(
                                self.context,
                                self.pykube_api,
                                self.cluster,
                            ),
                        },
                    )
                },
            }

            # A share type needs a share network only when the driver handles
            # share servers. With DHSS=False - CephFS and the NFS backends
            # generally - Manila puts the share on a network it already owns and
            # shareNetworkID is neither required nor meaningful.
            #
            # This used to create no StorageClass at all unless the cluster
            # carried a manila_csi_share_network_id label, which meant that on a
            # DHSS=False cloud the Manila CSI plugin was installed, running, and
            # unusable: no StorageClass, so no RWX, while every component
            # reported healthy. That is the same shape as a RuntimeClass whose
            # handler is missing - a capability that looks delivered and is not.
            #
            # A DHSS=True type genuinely cannot be provisioned without a share
            # network, so those are still left out when the label is absent.
            # Publishing them anyway would only move the failure from "no
            # StorageClass" to "a StorageClass whose PVCs never bind".
            def _needs_share_network(share_type):
                specs = getattr(share_type, "extra_specs", None) or {}
                return (
                    str(specs.get("driver_handles_share_servers", "")).lower() == "true"
                )

            usable_share_types = [
                st
                for st in share_types
                if (share_network_id or not _needs_share_network(st))
                and (not cert_share_types or st.name in cert_share_types)
            ]

            # The parameters of a StorageClass are immutable, so the one for
            # certificates has another name than the one that existing clusters
            # may already have for the same share type.
            storage_class_suffix = "-cert" if cert_share_types else ""

            data = {
                **data,
                **{
                    f"storageclass-share-{st.name}{storage_class_suffix}.yaml": yaml.dump(
                        {
                            "apiVersion": objects.StorageClass.version,
                            "allowVolumeExpansion": True,
                            "kind": objects.StorageClass.kind,
                            "metadata": {
                                "name": "share-%s%s"
                                % (
                                    utils.convert_to_rfc1123(st.name),
                                    storage_class_suffix,
                                ),
                            },
                            **(
                                {"mountOptions": ["nfsvers=4.2", "hard"]}
                                if cert_share_types
                                else {}
                            ),
                            "provisioner": "nfs.manila.csi.openstack.org",
                            "parameters": {
                                "type": st.name,
                                **(
                                    {"shareNetworkID": share_network_id}
                                    if share_network_id
                                    else {}
                                ),
                                **(
                                    {"nfs-accessType": "cert"}
                                    if cert_share_types
                                    else {}
                                ),
                                "csi.storage.k8s.io/provisioner-secret-name": "csi-manila-secrets",
                                "csi.storage.k8s.io/provisioner-secret-namespace": "kube-system",
                                "csi.storage.k8s.io/controller-expand-secret-name": "csi-manila-secrets",
                                "csi.storage.k8s.io/controller-expand-secret-namespace": "kube-system",
                                "csi.storage.k8s.io/node-stage-secret-name": "csi-manila-secrets",
                                "csi.storage.k8s.io/node-stage-secret-namespace": "kube-system",
                                "csi.storage.k8s.io/node-publish-secret-name": "csi-manila-secrets",
                                "csi.storage.k8s.io/node-publish-secret-namespace": "kube-system",
                            },
                            "reclaimPolicy": "Delete",
                            "volumeBindingMode": "Immediate",
                        }
                    )
                    for st in usable_share_types
                },
            }

        return {
            "type": "addons.cluster.x-k8s.io/resource-set",
            "stringData": data,
        }

    def get_or_none(self) -> objects.Cluster:
        return pykube.Secret.objects(
            self.pykube_api, namespace=self.namespace
        ).get_or_none(name=self.name)

    def delete(self):
        cr_cm = self.get_or_none()
        if cr_cm:
            cr_cm.delete()


class LegacyClusterResourcesSecret(ClusterBase):
    def __init__(
        self,
        context: context.RequestContext,
        api: magnum_cluster_api.KubeClient,
        pykube_api: pykube.HTTPClient,
        cluster: magnum_objects.Cluster,
        namespace: str = "magnum-system",
    ):
        self.context = context
        self.api = api
        self.pykube_api = pykube_api
        self.cluster = cluster
        self.namespace = namespace

    @property
    def api_version(self) -> str:
        return "v1"

    @property
    def kind(self) -> str:
        return "Secret"

    def get_object(self) -> dict:
        repository = utils.get_cluster_container_infra_prefix(self.cluster)
        manifests_path = str(
            importlib_resources.files("magnum_cluster_api") / "manifests"
        )

        data = magnum_cluster_api.Driver.get_legacy_cluster_resource_secret_data(
            self.cluster
        )

        data = {
            **data,
            **{
                "cloud-config-secret.yaml": yaml.dump(
                    {
                        "apiVersion": pykube.Secret.version,
                        "kind": pykube.Secret.kind,
                        "metadata": {
                            "name": "cloud-config",
                            "namespace": "kube-system",
                        },
                        "stringData": {
                            "cloud.conf": utils.generate_cloud_controller_manager_config(
                                self.context,
                                self.pykube_api,
                                self.cluster,
                            ),
                            "ca.crt": magnum_utils.get_openstack_ca(),
                        },
                    }
                ),
            },
        }

        if self.cluster.cluster_template.network_driver == "calico":
            calico_version = self.cluster.labels.get("calico_tag", CALICO_TAG)
            data = {
                **data,
                **{
                    "calico.yml": image_utils.update_manifest_images(
                        self.cluster.uuid,
                        os.path.join(manifests_path, f"calico/{calico_version}.yaml"),
                        repository=repository,
                    )
                },
            }

        if manila.is_enabled(self.cluster):
            data = {
                **data,
                **{
                    os.path.basename(manifest): image_utils.update_manifest_images(
                        self.cluster.uuid,
                        manifest,
                        repository=repository,
                    )
                    for manifest in glob.glob(
                        os.path.join(manifests_path, "nfs-csi/*.yaml")
                    )
                },
            }

        osc = clients.get_openstack_api(self.context)
        if utils.get_keystone_auth_enabled(self.cluster):
            auth_url = osc.url_for(
                service_type="identity",
                interface="public",
            )
            data = {
                **data,
                **{
                    "keystone-auth.yaml": helm.TemplateReleaseCommand(
                        namespace="kube-system",
                        release_name="k8s-keystone-auth",
                        chart_ref=os.path.join(
                            str(
                                importlib_resources.files("magnum_cluster_api")
                                / "charts"
                            ),
                            "k8s-keystone-auth/",
                        ),
                        values={
                            "conf": {
                                "auth_url": auth_url
                                + ("" if auth_url.endswith("/v3") else "/v3"),
                                "ca_cert": magnum_utils.get_openstack_ca(),
                                "policy": utils.get_keystone_auth_default_policy(
                                    self.cluster
                                ),
                            },
                        },
                    )(repository=repository)
                },
            }

        return {
            "type": "addons.cluster.x-k8s.io/resource-set",
            "stringData": data,
        }

    def get_or_none(self) -> objects.Cluster:
        return pykube.Secret.objects(
            self.pykube_api, namespace="magnum-system"
        ).get_or_none(name=self.name)

    def delete(self):
        cr_cm = self.get_or_none()
        if cr_cm:
            cr_cm.delete()


class CertificateAuthoritySecret(ClusterBase):
    def __init__(
        self,
        context: context.RequestContext,
        api: magnum_cluster_api.KubeClient,
        pykube_api: pykube.HTTPClient,
        cluster: magnum_objects.Cluster,
    ):
        super().__init__(api, cluster)
        self.pykube_api = pykube_api
        self.context = context

    @abc.abstractmethod
    def certificate_name(self) -> str:
        pass

    @abc.abstractmethod
    def magnum_cert_ref_name(self) -> str:
        pass

    @property
    def api_version(self) -> str:
        return "v1"

    @property
    def kind(self) -> str:
        return "Secret"

    @property
    def name(self) -> str:
        return f"{self.cluster.stack_id}-{self.certificate_name()}"

    def delete(self) -> None:
        resource = self.get_or_none()
        if resource:
            resource.delete()

    def get_or_none(self) -> pykube.Secret:
        return pykube.Secret.objects(
            self.pykube_api, namespace="magnum-system"
        ).get_or_none(name=self.name)

    def get_certificate(self) -> cert_manager.Cert:
        raise NotImplementedError()

    def get_object(self) -> dict:
        cert_ref = getattr(self.cluster, self.magnum_cert_ref_name())
        if cert_ref is None:
            raise Exception(
                "Certificate for %s doesn't exist." % self.magnum_cert_ref_name()
            )
        ca_cert = self.get_certificate()

        return {
            "type": "cluster.x-k8s.io/secret",
            "metadata": {
                "labels": {
                    "cluster.x-k8s.io/cluster-name": f"{self.cluster.stack_id}",
                },
            },
            "stringData": {
                "tls.crt": encodeutils.safe_decode(ca_cert.get_certificate()),
                "tls.key": encodeutils.safe_decode(
                    x509.decrypt_key(
                        ca_cert.get_private_key(),
                        ca_cert.get_private_key_passphrase(),
                    )
                ),
            },
        }


class ApiCertificateAuthoritySecret(CertificateAuthoritySecret):
    def certificate_name(self):
        return "ca"

    def magnum_cert_ref_name(self):
        return "ca_cert_ref"

    def get_certificate(self) -> cert_manager.Cert:
        return cert_manager_handlers.get_cluster_ca_certificate(
            self.cluster, self.context, "kubernetes"
        )

    def get_object(self) -> dict:
        resource = super().get_object()

        # NOTE: Kamaji stores the authority of a control plane under this name as
        #       well, but with these keys. It takes over the secret that exists,
        #       so that it accepts the credentials that Magnum signs.
        if utils.is_control_plane_hosted(self.cluster):
            data = resource["stringData"]
            # It compares the certificate with the ones in its kubeconfigs, which
            # end with a newline, and signs them again when they differ.
            data["ca.crt"] = data["tls.crt"].strip() + "\n"
            data["ca.key"] = data["tls.key"]

        return resource


class EtcdCertificateAuthoritySecret(CertificateAuthoritySecret):
    def certificate_name(self):
        return "etcd"

    def magnum_cert_ref_name(self):
        return "etcd_ca_cert_ref"

    def get_certificate(self) -> cert_manager.Cert:
        return cert_manager_handlers.get_cluster_ca_certificate(
            self.cluster, self.context, "etcd"
        )


class FrontProxyCertificateAuthoritySecret(CertificateAuthoritySecret):
    def certificate_name(self):
        return "proxy"

    def magnum_cert_ref_name(self):
        return "front_proxy_ca_cert_ref"

    def get_certificate(self) -> cert_manager.Cert:
        return cert_manager_handlers.get_cluster_ca_certificate(
            self.cluster, self.context, "front-proxy"
        )


class ServiceAccountCertificateAuthoritySecret(CertificateAuthoritySecret):
    def certificate_name(self):
        return "sa"

    def magnum_cert_ref_name(self):
        return "magnum_cert_ref"

    def get_certificate(self) -> cert_manager.Cert:
        return cert_manager_handlers.get_cluster_magnum_cert(self.cluster, self.context)


class CloudConfigSecret(ClusterBase):
    def __init__(
        self,
        context: context.RequestContext,
        api: magnum_cluster_api.KubeClient,
        cluster: magnum_objects.Cluster,
        region_name: typing.Optional[str] = None,
        credential: types.SimpleNamespace = types.SimpleNamespace(id=None, secret=None),
    ):
        super().__init__(api, cluster)
        self.context = context
        osc = clients.get_openstack_api(self.context)
        self.auth_url = osc.url_for(
            service_type="identity",
            interface=CONF.capi_client.endpoint_type.replace("URL", ""),
        )
        self.region_name = region_name
        self.credential = credential

    @property
    def api_version(self) -> str:
        return "v1"

    @property
    def kind(self) -> str:
        return "Secret"

    @property
    def name(self) -> str:
        return utils.get_cluster_api_cloud_config_secret_name(self.cluster)

    def get_object(self) -> dict:
        ca_certificate = utils.get_capi_client_ca_cert()

        return {
            "metadata": {
                "labels": self.labels,
            },
            "stringData": {
                "cacert": (
                    ca_certificate
                    if ca_certificate
                    else open(certifi.where(), "r").read()
                ),
                "clouds.yaml": yaml.dump(
                    {
                        "clouds": {
                            "default": {
                                "region_name": self.region_name,
                                "endpoint_type": CONF.capi_client.endpoint_type.replace(
                                    "URL", ""
                                ),
                                "identity_api_version": 3,
                                "verify": not CONF.capi_client.insecure,
                                "auth": {
                                    "auth_url": self.auth_url,
                                    "application_credential_id": self.credential.id,
                                    "application_credential_secret": self.credential.secret,
                                },
                            }
                        }
                    }
                ),
            },
        }


def mutate_machine_deployment(
    context: context.RequestContext,
    cluster: magnum_objects.Cluster,
    node_group: magnum_objects.NodeGroup,
    machine_deployment: dict = None,
):
    """
    This function will either makes updates to machine deployment fields which
    will not cause a rolling update or will return a new machine deployment
    if none is provided.
    """

    # NOTE(okozachenko1203): Initialize as an empty dict if not provided
    #                        instead of using mutable default argument.
    if machine_deployment is None:
        machine_deployment = {}

    auto_scaling_enabled = utils.get_node_group_auto_scaling_enabled(
        cluster, node_group
    )

    machine_deployment.setdefault(
        "metadata",
        {
            "annotations": {},
            "labels": {},
        },
    )

    # Node labels
    machine_deployment["metadata"]["labels"] = {
        f"node-role.kubernetes.io/{node_group.role}": "",
        "node.cluster.x-k8s.io/nodegroup": node_group.name,
    }

    # Lookup the node group resources
    osc = clients.get_openstack_api(context)
    flavor = utils.lookup_flavor(osc, node_group.flavor_id)
    image = utils.lookup_image(osc, node_group.image_id)

    # Replicas (or min/max if auto-scaling is enabled)
    if auto_scaling_enabled:
        boot_volume_size = utils.get_node_group_label_as_int(
            node_group,
            "boot_volume_size",
            CONF.cinder.default_boot_volume_size,
        )
        if boot_volume_size == 0:
            boot_volume_size = flavor.disk

        # Leave replicas unset so Cluster API and the cluster autoscaler do not
        # fight over the desired worker count.
        machine_deployment.pop("replicas", None)
        machine_deployment["metadata"]["annotations"] = {
            AUTOSCALE_ANNOTATION_MIN: str(node_group.min_node_count),
            AUTOSCALE_ANNOTATION_MAX: str(
                utils.get_node_group_max_node_count(node_group)
            ),
            "capacity.cluster-autoscaler.kubernetes.io/memory": f"{math.ceil(flavor.ram / 1024)}G",
            "capacity.cluster-autoscaler.kubernetes.io/cpu": str(flavor.vcpus),
            "capacity.cluster-autoscaler.kubernetes.io/ephemeral-disk": (
                f"{boot_volume_size}Gi"
            ),
            "capacity.cluster-autoscaler.kubernetes.io/labels": (
                f"node-role.kubernetes.io/{node_group.role}=,"
                f"node.cluster.x-k8s.io/nodegroup={node_group.name}"
            ),
        }
    else:
        machine_deployment["replicas"] = node_group.node_count
        machine_deployment["metadata"]["annotations"] = {}

    # Fixes
    machine_deployment["nodeVolumeDetachTimeout"] = (
        CLUSTER_CLASS_NODE_VOLUME_DETACH_TIMEOUT
    )
    # Anything beyond this point will *NOT* be changed in the machine deployment
    # for update operations (i.e. if the machine deployment already exists).
    if machine_deployment.get("name") == node_group.name:
        current_failure_domain = machine_deployment.get("failureDomain")
        new_failure_domain = node_group.labels.get("availability_zone")
        if current_failure_domain == "" and (
            new_failure_domain is None or new_failure_domain == ""
        ):
            machine_deployment.pop("failureDomain", None)
        if current_failure_domain == "" and new_failure_domain:
            machine_deployment["failureDomain"] = new_failure_domain

        # For all other cases, don't modify existing machine deployments
        return machine_deployment

    # At this point, this is all code that will be added for brand-new machine
    # deployments.  We can bring any of this code into the above block if we
    # want to change it for existing machine deployments.
    machine_deployment.update(
        {
            "class": "default-worker",
            "name": node_group.name,
            "machineHealthCheck": {
                "enable": utils.get_node_group_auto_healing_enabled(cluster, node_group)
            },
            "variables": {
                "overrides": [
                    {
                        "name": "bootVolume",
                        "value": {
                            "size": utils.get_node_group_label_as_int(
                                node_group,
                                "boot_volume_size",
                                CONF.cinder.default_boot_volume_size,
                            ),
                            "type": node_group.labels.get(
                                "boot_volume_type",
                                cinder.get_default_boot_volume_type(context),
                            ),
                        },
                    },
                    {
                        "name": "flavor",
                        "value": flavor.name,
                    },
                    {
                        "name": "imageRepository",
                        "value": node_group.labels.get(
                            "container_infra_prefix",
                            "",
                        ),
                    },
                    {
                        "name": "imageUUID",
                        "value": image.get("id"),
                    },
                    # Per node group, from the image this node group boots: a
                    # cluster can mix a prebuilt node image with a plain
                    # distribution one, and only the latter installs anything.
                    {
                        "name": "nodeBootstrap",
                        "value": utils.get_node_bootstrap(
                            cluster, image, node_group.labels
                        ),
                    },
                    {
                        "name": "hardwareDiskBus",
                        "value": image.get("hw_disk_bus") or "",
                    },
                    {
                        "name": "serverMetadata",
                        "value": utils.get_server_metadata(
                            cluster,
                            node_group.role,
                            node_group.name,
                            node_group.labels,
                            evacuate=not utils.get_node_group_auto_healing_enabled(
                                cluster, node_group
                            ),
                        ),
                    },
                    # NOTE(oleks): Override using MachineDeployment-level variables for node groups
                    {
                        "name": "serverGroupId",
                        "value": utils.ensure_worker_server_group(
                            ctx=context, cluster=cluster, node_group=node_group
                        ),
                    },
                    {
                        "name": "isServerGroupDiffFailureDomain",
                        "value": utils.is_node_group_different_failure_domain(
                            node_group=node_group, cluster=cluster
                        ),
                    },
                ],
            },
        }
    )
    failure_domain = node_group.labels.get("availability_zone")
    if failure_domain:
        machine_deployment["failureDomain"] = failure_domain
    return machine_deployment


def generate_machine_deployments_for_cluster(
    context: context.RequestContext, cluster: magnum_objects.Cluster
) -> list:
    machine_deployments = []
    for ng in cluster.nodegroups:
        if ng.role == "master" or ng.status.startswith("DELETE"):
            continue

        machine_deployment = mutate_machine_deployment(context, cluster, ng)
        machine_deployments.append(machine_deployment)

    return machine_deployments


class Cluster(ClusterBase):
    def __init__(
        self,
        context: context.RequestContext,
        api: magnum_cluster_api.KubeClient,
        pykube_api: pykube.HTTPClient,
        cluster: magnum_objects.Cluster,
        rust_driver: magnum_cluster_api.Driver,
        namespace: str = "magnum-system",
    ):
        self.context = context
        self.api = api
        self.pykube_api = pykube_api
        self.cluster = cluster
        self.namespace = namespace
        self.rust_driver = rust_driver

    @property
    def api_version(self) -> str:
        return "cluster.x-k8s.io/v1beta1"

    @property
    def kind(self) -> str:
        return "Cluster"

    @property
    def name(self) -> str:
        return self.cluster.stack_id

    @property
    def labels(self) -> dict:
        labels = {}
        if self.cluster.cluster_template.network_driver == "calico":
            cni_version = self.cluster.labels.get("calico_tag", CALICO_TAG)
            labels = {
                "cni": f"calico-{cni_version}",
            }

        return {**super().labels, **labels}

    def get_or_none(self) -> objects.Cluster:
        return objects.Cluster.objects(
            self.pykube_api, namespace=self.namespace
        ).get_or_none(name=self.cluster.stack_id)

    def _get_admission_control_list(self) -> str:
        """Get admission control list with NodeRestriction as base.

        This matches the behavior of the Heat templates where NodeRestriction
        is always prepended to any user-provided admission plugins.
        """
        user_plugins = self.cluster.labels.get("admission_control_list", "")
        if user_plugins:
            return f"NodeRestriction,{user_plugins}"
        else:
            return "NodeRestriction"

    def get_object(self) -> dict:
        osc = clients.get_openstack_api(self.context)
        default_volume_type = osc.get_default_volume_type()
        pod_cidr = DEFAULT_POD_CIDR
        if self.cluster.cluster_template.network_driver == "calico":
            pod_cidr = self.cluster.labels.get(
                "calico_ipv4pool",
                DEFAULT_POD_CIDR,
            )
        if self.cluster.cluster_template.network_driver == "cilium":
            pod_cidr = self.cluster.labels.get(
                "cilium_ipv4pool",
                DEFAULT_POD_CIDR,
            )

        # Lookup the flavor from Nova
        control_plane_flavor = utils.lookup_flavor(osc, self.cluster.master_flavor_id)
        worker_flavor = utils.lookup_flavor(osc, self.cluster.flavor_id)
        image = utils.lookup_image(osc, self.cluster.default_ng_master.image_id)

        hosted = utils.is_control_plane_hosted(self.cluster)
        control_plane: dict = {
            "metadata": {
                "labels": {
                    "node-role.kubernetes.io/master": "",
                }
            },
            "replicas": self.cluster.master_count,
        }
        # NOTE: Cluster API refuses health checks for a control plane without
        #       machines.
        if not hosted:
            control_plane["machineHealthCheck"] = {
                "enable": utils.get_auto_healing_enabled(self.cluster)
            }

        variables = {
            "apiServerLoadBalancer": {
                "enabled": self.cluster.master_lb_enabled and not hosted
            },
        }
        variables = self.rust_driver.resolve_immutable_fields(
            self.cluster.stack_id, dict(self.cluster.labels), variables
        )

        return {
            "metadata": {
                "labels": self.labels,
            },
            "spec": {
                "clusterNetwork": {
                    "serviceDomain": self.cluster.labels.get(
                        "dns_cluster_domain", "cluster.local"
                    ),
                    "pods": {
                        "cidrBlocks": [pod_cidr],
                    },
                    "services": {
                        "cidrBlocks": [
                            self.cluster.labels.get(
                                "service_cluster_ip_range", "10.254.0.0/16"
                            )
                        ],
                    },
                },
                "topology": {
                    "class": (
                        magnum_cluster_api.KAMAJI_CLUSTER_CLASS_NAME
                        if hosted
                        else magnum_cluster_api.CLUSTER_CLASS_NAME
                    ),
                    "version": utils.get_kube_tag(self.cluster),
                    "controlPlane": control_plane,
                    "workers": {
                        "machineDeployments": generate_machine_deployments_for_cluster(
                            self.context, self.cluster
                        ),
                    },
                    "variables": [
                        {
                            "name": "apiServerLoadBalancer",
                            "value": variables["apiServerLoadBalancer"],
                        },
                        {
                            "name": "apiServerTLSCipherSuites",
                            "value": self.cluster.labels.get(
                                "api_server_tls_cipher_suites",
                                "TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305,TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305",  # noqa: E501
                            ),
                        },
                        {
                            "name": "apiServerFloatingIP",
                            "value": self.cluster.labels.get(
                                "api_server_floating_ip", ""
                            ),
                        },
                        {
                            "name": "openidConnect",
                            "value": {
                                "clientId": self.cluster.labels.get(
                                    "oidc_client_id", ""
                                ),
                                "groupsClaim": self.cluster.labels.get(
                                    "oidc_groups_claim", ""
                                ),
                                "groupsPrefix": self.cluster.labels.get(
                                    "oidc_groups_prefix", ""
                                ),
                                "issuerUrl": self.cluster.labels.get(
                                    "oidc_issuer_url", ""
                                ),
                                "usernameClaim": self.cluster.labels.get(
                                    "oidc_username_claim", "sub"
                                ),
                                "usernamePrefix": self.cluster.labels.get(
                                    "oidc_username_prefix", "-"
                                ),
                            },
                        },
                        {
                            "name": "auditLog",
                            "value": {
                                "enabled": utils.get_cluster_label_as_bool(
                                    self.cluster, "audit_log_enabled", False
                                ),
                                "maxAge": self.cluster.labels.get(
                                    "audit_log_max_age", "30"
                                ),
                                "maxBackup": self.cluster.labels.get(
                                    "audit_log_max_backup", "10"
                                ),
                                "maxSize": self.cluster.labels.get(
                                    "audit_log_max_size", "100"
                                ),
                            },
                        },
                        {
                            "name": "bootVolume",
                            "value": {
                                "size": utils.get_cluster_label_as_int(
                                    self.cluster,
                                    "boot_volume_size",
                                    CONF.cinder.default_boot_volume_size,
                                ),
                                "type": self.cluster.labels.get(
                                    "boot_volume_type",
                                    cinder.get_default_boot_volume_type(self.context),
                                ),
                            },
                        },
                        {
                            "name": "bootVolumeAvailabilityZone",
                            "value": self.cluster.labels.get(
                                "boot_volume_availability_zone",
                                self.cluster.labels.get("availability_zone", ""),
                            ),
                        },
                        {
                            "name": "clusterIdentityRefName",
                            "value": utils.get_cluster_api_cloud_config_secret_name(
                                self.cluster
                            ),
                        },
                        {
                            "name": "systemdProxyConfig",
                            "value": base64.encode_as_text(
                                utils.generate_systemd_proxy_config(self.cluster)
                            ),
                        },
                        {
                            "name": "aptProxyConfig",
                            "value": base64.encode_as_text(
                                utils.generate_apt_proxy_config(self.cluster)
                            ),
                        },
                        {
                            "name": "containerdConfig",
                            "value": base64.encode_as_text(
                                utils.generate_containerd_config(self.cluster)
                            ),
                        },
                        {
                            "name": "controlPlaneFlavor",
                            "value": control_plane_flavor.name,
                        },
                        {
                            "name": "disableAPIServerFloatingIP",
                            "value": variables.get(
                                "disableAPIServerFloatingIP",
                                utils.get_cluster_floating_ip_disabled(self.cluster),
                            ),
                        },
                        {
                            # Companion flag for `disableAPIServerFloatingIP`
                            # that gates whether the ClusterClass patch fires.
                            #
                            # For fresh clusters we mirror the user's intent
                            # (derived from the `master_lb_floating_ip_enabled`
                            # label) so the patch only fires when the field is
                            # actually supposed to be set.
                            #
                            # On upgrades of clusters created by pre-v0.25.x
                            # versions of magnum-cluster-api, the Rust
                            # `resolve_immutable_fields` driver flips this to
                            # True whenever the existing OpenStackCluster
                            # spec already has `disableAPIServerFloatingIP`
                            # set — so CAPI keeps emitting the field and CAPO's
                            # immutability webhook does not reject the update.
                            # We therefore always prefer the resolved value
                            # over the label-derived default.
                            "name": "disableAPIServerFloatingIPManaged",
                            "value": variables.get(
                                "disableAPIServerFloatingIPManaged",
                                utils.get_cluster_floating_ip_disabled(self.cluster),
                            ),
                        },
                        {
                            "name": "dnsNameservers",
                            "value": self.cluster.cluster_template.dns_nameserver.split(
                                ","
                            ),
                        },
                        {
                            "name": "externalNetworkId",
                            "value": neutron.get_external_network_id(
                                self.context,
                                self.cluster.cluster_template.external_network_id,
                            ),
                        },
                        {
                            "name": "fixedNetworkId",
                            "value": utils.get_fixed_network_id(
                                self.context, self.cluster.fixed_network
                            )
                            or "",
                        },
                        {
                            "name": "fixedSubnetId",
                            "value": neutron.get_fixed_subnet_id(
                                self.context, self.cluster.fixed_subnet
                            )
                            or "",
                        },
                        {
                            "name": "flavor",
                            "value": worker_flavor.name,
                        },
                        {
                            "name": "imageRepository",
                            "value": utils.get_cluster_container_infra_prefix(
                                self.cluster,
                            ),
                        },
                        {
                            "name": "imageUUID",
                            "value": image.get("id"),
                        },
                        # Cluster default. Node groups override it with their
                        # own image above; this is what the control plane and
                        # any node group without its own answer get.
                        {
                            "name": "nodeBootstrap",
                            "value": utils.get_node_bootstrap(self.cluster, image),
                        },
                        {
                            "name": "serverMetadata",
                            "value": utils.get_server_metadata(
                                self.cluster,
                                self.cluster.default_ng_master.role,
                                self.cluster.default_ng_master.name,
                                self.cluster.labels,
                            ),
                        },
                        {
                            "name": "kubeletTLSCipherSuites",
                            "value": self.cluster.labels.get(
                                "kubelet_tls_cipher_suites",
                                "TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305",  # noqa: E501
                            ),
                        },
                        {
                            "name": "apiServerSANs",
                            "value": utils.generate_api_cert_san_list(self.cluster),
                        },
                        {
                            "name": "nodeCidr",
                            "value": self.cluster.labels.get(
                                "fixed_subnet_cidr",
                                "10.0.0.0/24",
                            ),
                        },
                        {
                            "name": "sshKeyName",
                            "value": self.cluster.keypair or "",
                        },
                        {
                            "name": "operatingSystem",
                            "value": utils.get_operating_system(self.cluster),
                        },
                        {
                            "name": "hardwareDiskBus",
                            "value": image.get("hw_disk_bus") or "",
                        },
                        {
                            "name": "enableDockerVolume",
                            "value": self.cluster.docker_volume_size is not None,
                        },
                        {
                            "name": "dockerVolumeSize",
                            "value": self.cluster.docker_volume_size or 0,
                        },
                        {
                            "name": "dockerVolumeType",
                            "value": self.cluster.labels.get(
                                "docker_volume_type",
                                default_volume_type.name,
                            ),
                        },
                        {
                            "name": "enableEtcdVolume",
                            "value": utils.get_cluster_label_as_int(
                                self.cluster,
                                "etcd_volume_size",
                                0,
                            )
                            > 0,
                        },
                        {
                            "name": "etcdVolumeSize",
                            "value": utils.get_cluster_label_as_int(
                                self.cluster,
                                "etcd_volume_size",
                                0,
                            ),
                        },
                        {
                            "name": "etcdVolumeType",
                            "value": self.cluster.labels.get(
                                "etcd_volume_type",
                                default_volume_type.name,
                            ),
                        },
                        {
                            "name": "availabilityZone",
                            "value": self.cluster.labels.get("availability_zone", ""),
                        },
                        {
                            "name": "enableKeystoneAuth",
                            "value": utils.get_keystone_auth_enabled(self.cluster),
                        },
                        {
                            "name": "enableKubeletServingCertificateVerification",
                            "value": utils.get_cluster_label_as_bool(
                                self.cluster,
                                "kubelet_serving_cert_verification_enabled",
                                False,
                            ),
                        },
                        {
                            "name": "controlPlaneAvailabilityZones",
                            "value": self.cluster.labels.get(
                                "control_plane_availability_zones", ""
                            ).split(","),
                        },
                        # NOTE(oleks): Set cluster-level variable using server group id for controlplane.
                        #              Override this for node groups via  MachineDeployment-level variable.
                        {
                            "name": "serverGroupId",
                            "value": (
                                ""
                                if hosted
                                else utils.ensure_controlplane_server_group(
                                    ctx=self.context, cluster=self.cluster
                                )
                            ),
                        },
                        # NOTE(oleks): Set cluster-level variable using cluster label for controlplane.
                        #              Override this using node group label for node groups via  MachineDeployment-level variable. # noqa: E501
                        {
                            "name": "isServerGroupDiffFailureDomain",
                            "value": utils.is_controlplane_different_failure_domain(
                                cluster=self.cluster
                            ),
                        },
                        {
                            "name": "admissionControlList",
                            "value": self._get_admission_control_list(),
                        },
                        *(
                            [
                                {
                                    "name": "hostedControlPlane",
                                    "value": utils.get_hosted_control_plane_config(
                                        control_plane_flavor
                                    ),
                                }
                            ]
                            if hosted
                            else []
                        ),
                    ],
                },
            },
        }

    def delete(self):
        capi_cluster = self.get_or_none()
        if capi_cluster:
            capi_cluster.delete()


def apply_cluster_from_magnum_cluster(
    context: context.RequestContext,
    api: magnum_cluster_api.KubeClient,
    pykube_api: pykube.HTTPClient,
    cluster: magnum_objects.Cluster,
    skip_auto_scaling_release: bool = False,
) -> None:
    """
    Create a ClusterAPI cluster given a Magnum Cluster object.
    """

    ClusterServerGroups(context, cluster).apply()
    LegacyClusterResourcesSecret(context, api, pykube_api, cluster).apply()
    CloudProviderClusterResourcesSecret(context, api, pykube_api, cluster).apply()

    if not skip_auto_scaling_release and utils.has_auto_scaling_node_group(cluster):
        ClusterAutoscalerHelmRelease(api, cluster).apply()


def get_control_plane(
    api: pykube.HTTPClient, cluster: magnum_objects.Cluster
) -> typing.Optional[objects.KubeadmControlPlane | objects.KamajiControlPlane]:
    control_plane = (
        objects.KamajiControlPlane
        if utils.is_control_plane_hosted(cluster)
        else objects.KubeadmControlPlane
    )
    kcps = control_plane.objects(api, namespace="magnum-system").filter(
        selector={
            "cluster.x-k8s.io/cluster-name": cluster.stack_id,
        },
    )
    if len(kcps) == 1:
        return list(kcps)[0]
    return None
