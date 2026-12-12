//! The resources of the Kamaji control plane provider.
//!
//! Only what the driver reads or writes is typed. The specification of the
//! control plane itself stays a JSON value: the provider embeds whole
//! Kubernetes types in it and the driver fills in a handful of fields.

use kube::CustomResource;
use serde::{Deserialize, Serialize};

#[derive(CustomResource, Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[kube(
    group = "controlplane.cluster.x-k8s.io",
    version = "v1alpha2",
    kind = "KamajiControlPlaneTemplate",
    plural = "kamajicontrolplanetemplates",
    schema = "disabled"
)]
#[kube(namespaced)]
#[kube(derive = "Default")]
#[kube(derive = "PartialEq")]
pub struct KamajiControlPlaneTemplateSpec {
    pub template: KamajiControlPlaneTemplateTemplate,
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
pub struct KamajiControlPlaneTemplateTemplate {
    pub spec: serde_json::Value,
}

#[derive(CustomResource, Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[kube(
    group = "controlplane.cluster.x-k8s.io",
    version = "v1alpha2",
    kind = "KamajiControlPlane",
    plural = "kamajicontrolplanes",
    status = "KamajiControlPlaneStatus",
    schema = "disabled"
)]
#[kube(namespaced)]
#[kube(derive = "Default")]
#[kube(derive = "PartialEq")]
pub struct KamajiControlPlaneSpec {
    #[serde(default)]
    pub version: String,
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
pub struct KamajiControlPlaneStatus {
    #[serde(default)]
    pub ready: bool,
}
