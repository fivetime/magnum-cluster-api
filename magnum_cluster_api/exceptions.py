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


from magnum.common import exception
from magnum.i18n import _


class HelmException(Exception):
    pass


class HelmReleaseNotFound(HelmException):
    pass


class OpenStackClusterException(Exception):
    pass


class OpenStackClusterNotCreated(OpenStackClusterException):
    pass


class OpenStackClusterNotReady(OpenStackClusterException):
    pass


class OpenStackClusterExternalNetworkNotReady(OpenStackClusterNotReady):
    pass


class OpenStackClusterNetworkNotReady(OpenStackClusterNotReady):
    pass


class OpenStackClusterSubnetNotReady(OpenStackClusterNotReady):
    pass


class ClusterAPIReconcileTimeout(Exception):
    pass


class ClusterMasterCountEven(exception.Invalid):
    message = _("Cluster master count must be a positive odd number.")


class UnsupportedCNI(exception.InvalidParameterValue):
    message = _(
        "Unsupported network driver; expected 'calico' or 'cilium' "
        "(got '%(network_driver)s')."
    )


class KubeTagRequired(exception.InvalidParameterValue):
    message = _(
        "Cluster label 'kube_tag' is required. "
        "Set it to match the Kubernetes version of the cluster image, "
        "such as --labels kube_tag=v1.35.5."
    )


class InvalidServerMetadata(exception.InvalidParameterValue):
    message = _("Invalid 'server_metadata' label: %(reason)s.")


class InvalidKubeTag(exception.InvalidParameterValue):
    message = _(
        "Invalid 'kube_tag' label. "
        "Got '%(kube_tag)s'; expected a semantic version prefixed with 'v', "
        "such as v1.35.5."
    )


class UnsupportedUpgradePath(exception.InvalidParameterValue):
    message = _(
        "Cannot change Kubernetes from %(current)s to %(target)s. A cluster can be "
        "upgraded by one minor version at a time and can't be downgraded."
    )


class InvalidControlPlaneProvider(exception.InvalidParameterValue):
    message = _(
        "Invalid 'control_plane_provider' label. "
        "Got '%(provider)s'; expected 'kubeadm' or 'kamaji'."
    )


class HostedControlPlaneDisabled(exception.InvalidParameterValue):
    message = _("Hosted control planes are not enabled in this cloud.")


class UnsupportedHostedControlPlaneLabel(exception.InvalidParameterValue):
    message = _("Label '%(label)s' is not supported with a hosted control plane.")


class UnsupportedHostedControlPlaneVersion(exception.InvalidParameterValue):
    message = _(
        "Hosted control planes support Kubernetes up to %(maximum)s, got %(kube_tag)s."
    )


class UnsupportedFlavorChange(exception.InvalidParameterValue):
    message = _("Cannot change the flavor of the node group: %(reason)s.")


class MachineInvalidName(exception.InvalidName):
    message = _("Expected a lowercase RFC 1123 subdomain name, got %(name)s.")


class MachineDeploymentNotFound(exception.ObjectNotFound):
    message = _("MachineDeployment %(name)s not found.")


class InvalidOctaviaLoadBalancerAlgorithm(exception.Invalid):
    message = _("Invalid value for octavia_lb_algorithm: %(octavia_lb_algorithm)s.")
