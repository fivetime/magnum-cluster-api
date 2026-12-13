use crate::{
    addons::{ClusterAddon, ClusterAddonValues, ClusterAddonValuesError, ImageDetails},
    magnum::{self, ClusterError},
};
use docker_image::DockerImage;
use include_dir::include_dir;
use maplit::btreemap;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Debug, Deserialize, PartialEq, Serialize)]
pub struct CiliumValues {
    image: ImageDetails,
    cni: CiliumCNIValues,
    certgen: CiliumCertGenValues,
    hubble: CiliumHubbleValues,
    ipam: CiliumIPAMValues,
    #[serde(rename = "k8s")]
    kubernetes: CiliumKubernetesValues,
    envoy: CiliumEnvoyValues,
    #[serde(rename = "sessionAffinity")]
    session_affinity: Option<bool>,
    operator: CiliumOperatorValues,
    nodeinit: CiliumNodeInitValues,
    preflight: CiliumPreflightValues,
    clustermesh: CiliumClustermeshValues,
}

impl ClusterAddonValues for CiliumValues {
    fn defaults() -> Result<Self, ClusterAddonValuesError> {
        let file = include_str!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/magnum_cluster_api/charts/cilium/values.yaml"
        ));
        let values: Self = serde_yaml::from_str(file)?;

        Ok(values)
    }

    // fn get_images() -> Result<Vec<DockerImage>, ClusterAddonValuesError> {
    //     let values = Self::defaults()?;

    //     Ok(vec![
    //         values.image.into(),
    //         values.certgen.image.into(),
    //         values.hubble.relay.image.into(),
    //         values.hubble.ui.backend.image.into(),
    //         values.hubble.ui.frontend.image.into(),
    //         values.envoy.image.into(),
    //         values.operator.image.into(),
    //         values.nodeinit.image.into(),
    //         values.preflight.image.into(),
    //         values.clustermesh.apiserver.image.into(),
    //     ])
    // }

    fn get_mirrored_image_name(image: DockerImage, registry: &Option<String>) -> String {
        match registry {
            Some(ref registry) => {
                format!(
                    "{}/{}",
                    registry.trim_end_matches('/'),
                    image.name.replace("cilium/", "cilium-")
                )
            }
            None => image.to_string(),
        }
    }
}

impl TryFrom<magnum::Cluster> for CiliumValues {
    type Error = ClusterAddonValuesError;

    fn try_from(cluster: magnum::Cluster) -> Result<Self, ClusterAddonValuesError> {
        let values = Self::defaults()?;

        // NOTE: Only the images of Cilium itself have its version, the others
        //       have the one that the chart was released with.
        Ok(Self {
            image: values
                .image
                .using_cluster_tag::<Self>(&cluster, &cluster.labels.cilium_tag)?,
            cni: CiliumCNIValues {
                chaining_mode: CiliumCNIChainingMode::PortMap,
            },
            certgen: CiliumCertGenValues {
                image: values
                    .certgen
                    .image
                    .using_cluster::<Self>(&cluster, &values.certgen.image.tag)?,
            },
            hubble: CiliumHubbleValues {
                enabled: values.hubble.enabled,
                relay: CiliumHubbleRelayValues {
                    enabled: if cluster.labels.is_cilium_hubble_ui_enabled() {
                        Some(true)
                    } else {
                        None
                    },
                    image: values
                        .hubble
                        .relay
                        .image
                        .using_cluster_tag::<Self>(&cluster, &cluster.labels.cilium_tag)?,
                },
                ui: CiliumHubbleUiValues {
                    enabled: if cluster.labels.is_cilium_hubble_ui_enabled() {
                        Some(true)
                    } else {
                        None
                    },
                    backend: CiliumHubbleUiBackendValues {
                        image: values
                            .hubble
                            .ui
                            .backend
                            .image
                            .using_cluster::<Self>(&cluster, &values.hubble.ui.backend.image.tag)?,
                    },
                    frontend: CiliumHubbleUiFrontendValues {
                        image: values.hubble.ui.frontend.image.using_cluster::<Self>(
                            &cluster,
                            &values.hubble.ui.frontend.image.tag,
                        )?,
                    },
                },
            },
            ipam: CiliumIPAMValues {
                operator: CiliumIPAMOperatorValues {
                    cluster_pool_ipv4_pod_cidr_list: vec![cluster.labels.cilium_ipv4pool.clone()],
                },
            },
            // NOTE(okozachenko): cilium has a limitation https://github.com/cilium/cilium/issues/9207
            //                    Because of that, it fails on the test
            //                    `Services should serve endpoints on same port and different protocols`.
            //                    https://github.com/kubernetes/kubernetes/pull/120069#issuecomment-2111252221
            kubernetes: CiliumKubernetesValues {
                service_proxy_name: Some("cilium".into()),
            },
            envoy: CiliumEnvoyValues {
                image: values
                    .envoy
                    .image
                    .using_cluster::<Self>(&cluster, &values.envoy.image.tag)?,
            },
            // NOTE(okozachenko): For users who run with kube-proxy (i.e. with Cilium's kube-proxy
            //                    replacement disabled), the ClusterIP service loadbalancing when a
            //                    request is sent from a pod running in a non-host network namespace
            //                    is still performed at the pod network interface (until
            //                    https://github.com/cilium/cilium/issues/16197 is fixed). For this
            //                    case the session affinity support is disabled by default.
            session_affinity: Some(true),
            operator: CiliumOperatorValues {
                image: values
                    .operator
                    .image
                    .using_cluster_tag::<Self>(&cluster, &cluster.labels.cilium_tag)?,
                // NOTE: The chart only tolerates the taints of a control plane since 1.17,
                //       but nothing else can start before the operator, and the workers of
                //       a hosted control plane have other taints when they join.
                tolerations: vec![CiliumTolerationValues {
                    key: None,
                    operator: "Exists".into(),
                }],
            },
            nodeinit: CiliumNodeInitValues {
                image: values
                    .nodeinit
                    .image
                    .using_cluster::<Self>(&cluster, &values.nodeinit.image.tag)?,
            },
            preflight: CiliumPreflightValues {
                image: values
                    .preflight
                    .image
                    .using_cluster_tag::<Self>(&cluster, &cluster.labels.cilium_tag)?,
            },
            clustermesh: CiliumClustermeshValues {
                apiserver: CiliumClustermeshApiserverValues {
                    image: values
                        .clustermesh
                        .apiserver
                        .image
                        .using_cluster_tag::<Self>(&cluster, &cluster.labels.cilium_tag)?,
                },
            },
        })
    }
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumCNIValues {
    #[serde(rename = "chainingMode")]
    chaining_mode: CiliumCNIChainingMode,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
enum CiliumCNIChainingMode {
    #[serde(rename = "~")]
    Default,

    #[serde(rename = "none")]
    None,

    #[serde(rename = "aws-cni")]
    AwsCni,

    #[serde(rename = "flannel")]
    Flannel,

    #[serde(rename = "generic-veth")]
    GenericVeth,

    #[serde(rename = "portmap")]
    PortMap,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumCertGenValues {
    image: ImageDetails,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumHubbleValues {
    enabled: bool,
    relay: CiliumHubbleRelayValues,
    ui: CiliumHubbleUiValues,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumIPAMValues {
    operator: CiliumIPAMOperatorValues,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumIPAMOperatorValues {
    #[serde(rename = "clusterPoolIPv4PodCIDRList")]
    cluster_pool_ipv4_pod_cidr_list: Vec<String>,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumKubernetesValues {
    #[serde(rename = "serviceProxyName")]
    service_proxy_name: Option<String>,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumHubbleRelayValues {
    #[serde(skip_serializing_if = "Option::is_none")]
    enabled: Option<bool>,
    image: ImageDetails,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumHubbleUiValues {
    #[serde(skip_serializing_if = "Option::is_none")]
    enabled: Option<bool>,
    backend: CiliumHubbleUiBackendValues,
    frontend: CiliumHubbleUiFrontendValues,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumHubbleUiBackendValues {
    image: ImageDetails,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumHubbleUiFrontendValues {
    image: ImageDetails,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumEnvoyValues {
    image: ImageDetails,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumOperatorValues {
    image: ImageDetails,
    tolerations: Vec<CiliumTolerationValues>,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumTolerationValues {
    #[serde(skip_serializing_if = "Option::is_none")]
    key: Option<String>,
    operator: String,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumNodeInitValues {
    image: ImageDetails,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumPreflightValues {
    image: ImageDetails,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumClustermeshValues {
    apiserver: CiliumClustermeshApiserverValues,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
struct CiliumClustermeshApiserverValues {
    image: ImageDetails,
}

pub struct Addon {
    cluster: magnum::Cluster,
}

impl Addon {}

impl ClusterAddon for Addon {
    fn new(cluster: magnum::Cluster) -> Self {
        Self { cluster }
    }

    fn enabled(&self) -> bool {
        self.cluster.cluster_template.network_driver == "cilium"
    }

    fn secret_name(&self) -> Result<String, ClusterError> {
        Ok(format!("{}-cilium", self.cluster.stack_id()?))
    }

    fn manifests(&self) -> Result<BTreeMap<String, String>, helm::HelmTemplateError> {
        let values =
            &CiliumValues::try_from(self.cluster.clone()).expect("failed to create values");

        Ok(btreemap! {
            "cilium.yaml".to_owned() => helm::template_using_include_dir(
                include_dir!("magnum_cluster_api/charts/cilium"),
                "cilium",
                "kube-system",
                values,
            )?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pretty_assertions::assert_eq;

    // #[test]
    // fn test_cilium_values_get_images() {
    //     let images = CiliumValues::get_images().expect("failed to get images");

    //     assert_eq!(
    //         images,
    //         vec![
    //             DockerImage::parse("quay.io/cilium/cilium").expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/certgen").expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/hubble-relay").expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/hubble-ui-backend")
    //                 .expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/hubble-ui").expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/cilium-envoy").expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/operator").expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/startup-script").expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/cilium").expect("failed to parse image"),
    //             DockerImage::parse("quay.io/cilium/clustermesh-apiserver")
    //                 .expect("failed to parse image"),
    //         ]
    //     );
    // }

    #[test]
    fn test_cilium_values_for_cluster_without_custom_registry() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder().build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CiliumValues = cluster.clone().try_into().expect("failed to create values");

        assert_eq!(
            values.image,
            ImageDetails {
                repository: "quay.io/cilium/cilium".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.certgen.image,
            ImageDetails {
                repository: "quay.io/cilium/certgen".to_string(),
                tag: "v0.4.14".to_string(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.hubble.relay.image,
            ImageDetails {
                repository: "quay.io/cilium/hubble-relay".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.hubble.ui.backend.image,
            ImageDetails {
                repository: "quay.io/cilium/hubble-ui-backend".to_string(),
                tag: "v0.13.6".to_string(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.hubble.ui.frontend.image,
            ImageDetails {
                repository: "quay.io/cilium/hubble-ui".to_string(),
                tag: "v0.13.6".to_string(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.envoy.image,
            ImageDetails {
                repository: "quay.io/cilium/cilium-envoy".to_string(),
                tag: "v1.39.6-1794557904-dee711ff0e84b106edd0abcdd71961af1b870359".to_string(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.operator.image,
            ImageDetails {
                repository: "quay.io/cilium/operator".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.nodeinit.image,
            ImageDetails {
                repository: "quay.io/cilium/startup-script".to_string(),
                tag: "1782916218-36ae25f".to_string(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.preflight.image,
            ImageDetails {
                repository: "quay.io/cilium/cilium".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.clustermesh.apiserver.image,
            ImageDetails {
                repository: "quay.io/cilium/clustermesh-apiserver".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(true),
            }
        );
    }

    #[test]
    fn test_cilium_values_for_cluster_with_custom_registry() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder()
                .container_infra_prefix(Some("registry.example.com".to_string()))
                .build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CiliumValues = cluster.clone().try_into().expect("failed to create values");

        assert_eq!(
            values.image,
            ImageDetails {
                repository: "registry.example.com/cilium-cilium".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.certgen.image,
            ImageDetails {
                repository: "registry.example.com/cilium-certgen".to_string(),
                tag: "v0.4.14".to_string(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.hubble.relay.image,
            ImageDetails {
                repository: "registry.example.com/cilium-hubble-relay".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.hubble.ui.backend.image,
            ImageDetails {
                repository: "registry.example.com/cilium-hubble-ui-backend".to_string(),
                tag: "v0.13.6".to_string(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.hubble.ui.frontend.image,
            ImageDetails {
                repository: "registry.example.com/cilium-hubble-ui".to_string(),
                tag: "v0.13.6".to_string(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.envoy.image,
            ImageDetails {
                repository: "registry.example.com/cilium-cilium-envoy".to_string(),
                tag: "v1.39.6-1794557904-dee711ff0e84b106edd0abcdd71961af1b870359".to_string(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.operator.image,
            ImageDetails {
                repository: "registry.example.com/cilium-operator".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.nodeinit.image,
            ImageDetails {
                repository: "registry.example.com/cilium-startup-script".to_string(),
                tag: "1782916218-36ae25f".to_string(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.preflight.image,
            ImageDetails {
                repository: "registry.example.com/cilium-cilium".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.clustermesh.apiserver.image,
            ImageDetails {
                repository: "registry.example.com/cilium-clustermesh-apiserver".to_string(),
                tag: cluster.labels.cilium_tag.clone(),
                use_digest: Some(false),
            }
        );
    }

    #[test]
    fn test_get_manifests() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder().build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let addon = Addon::new(cluster.clone());
        addon.manifests().expect("failed to get manifests");
    }

    fn rendered_images(labels: magnum::ClusterLabels) -> Vec<String> {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels,
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };
        let manifests = Addon::new(cluster)
            .manifests()
            .expect("failed to get manifests");

        let mut images: Vec<String> = manifests["cilium.yaml"]
            .lines()
            .filter_map(|line| line.trim().trim_start_matches("- ").strip_prefix("image: "))
            .map(|image| image.trim_matches('"').to_string())
            .collect();
        images.sort();
        images.dedup();
        images
    }

    // The node images have the images of this list preloaded.
    #[test]
    fn test_rendered_images_are_in_the_list_for_node_images() {
        let listed: Vec<&str> = include_str!("../../magnum_cluster_api/manifests/cni-images.txt")
            .lines()
            .filter(|image| image.starts_with("quay.io/cilium/"))
            .collect();

        assert_eq!(
            rendered_images(magnum::ClusterLabels::builder().build()),
            listed
        );
    }

    #[test]
    fn test_rendered_images_with_another_tag() {
        let images = rendered_images(
            magnum::ClusterLabels::builder()
                .cilium_tag("v1.20.4".to_owned())
                .build(),
        );

        // The digests in the chart are those of another version.
        assert!(images.contains(&"quay.io/cilium/cilium:v1.20.4".to_string()));
        assert!(images.contains(&"quay.io/cilium/operator-generic:v1.20.4".to_string()));
    }

    #[test]
    fn test_operator_tolerates_every_taint() {
        let values: CiliumValues = magnum::Cluster {
            labels: magnum::ClusterLabels::builder().build(),
            ..Default::default()
        }
        .try_into()
        .expect("failed to create values");

        assert_eq!(
            serde_yaml::to_string(&values.operator.tolerations).unwrap(),
            "- operator: Exists\n"
        );
    }

    #[test]
    fn test_cilium_values_hubble_ui_disabled_by_default() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder().build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CiliumValues = cluster.try_into().expect("failed to create values");

        // HubbleUI should be disabled by default (None means not set, uses chart default)
        assert_eq!(values.hubble.relay.enabled, None);
        assert_eq!(values.hubble.ui.enabled, None);
    }

    #[test]
    fn test_cilium_values_hubble_ui_enabled() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder()
                .cilium_hubble_ui_enabled("true".to_owned())
                .build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CiliumValues = cluster.try_into().expect("failed to create values");

        // HubbleUI and relay should be enabled
        assert_eq!(values.hubble.relay.enabled, Some(true));
        assert_eq!(values.hubble.ui.enabled, Some(true));
    }

    #[test]
    fn test_get_manifests_with_hubble_ui_enabled() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder()
                .cilium_hubble_ui_enabled("true".to_owned())
                .build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let addon = Addon::new(cluster.clone());
        let manifests = addon.manifests().expect("failed to get manifests");

        // Verify HubbleUI resources are included in the manifests
        let cilium_yaml = manifests.get("cilium.yaml").expect("cilium.yaml not found");

        // Parse all YAML documents and check for Service resources
        let docs: Vec<serde_yaml::Value> = serde_yaml::Deserializer::from_str(cilium_yaml)
            .map(serde_yaml::Value::deserialize)
            .collect::<Result<_, _>>()
            .expect("failed to parse rendered documents");

        let mut hubble_relay_service_found = false;
        let mut hubble_ui_service_found = false;

        for doc in &docs {
            if let Some(kind) = doc.get("kind").and_then(|v| v.as_str()) {
                if kind == "Service" {
                    if let Some(name) = doc
                        .get("metadata")
                        .and_then(|m| m.get("name"))
                        .and_then(|n| n.as_str())
                    {
                        if name == "hubble-relay" {
                            hubble_relay_service_found = true;
                        } else if name == "hubble-ui" {
                            hubble_ui_service_found = true;
                        }
                    }
                }
            }
        }

        assert!(
            hubble_relay_service_found,
            "hubble-relay Service should be in manifests when hubble_ui is enabled"
        );
        assert!(
            hubble_ui_service_found,
            "hubble-ui Service should be in manifests when hubble_ui is enabled"
        );
    }

    #[test]
    fn test_get_manifests_without_hubble_ui_no_services() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder()
                .cilium_hubble_ui_enabled("false".to_owned())
                .build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let addon = Addon::new(cluster.clone());
        let manifests = addon.manifests().expect("failed to get manifests");

        let cilium_yaml = manifests.get("cilium.yaml").expect("cilium.yaml not found");

        // Parse all YAML documents and check for Service resources
        let docs: Vec<serde_yaml::Value> = serde_yaml::Deserializer::from_str(cilium_yaml)
            .map(serde_yaml::Value::deserialize)
            .collect::<Result<_, _>>()
            .expect("failed to parse rendered documents");

        for doc in &docs {
            if let Some(kind) = doc.get("kind").and_then(|v| v.as_str()) {
                if kind == "Service" {
                    if let Some(name) = doc
                        .get("metadata")
                        .and_then(|m| m.get("name"))
                        .and_then(|n| n.as_str())
                    {
                        assert!(
                            name != "hubble-relay" && name != "hubble-ui",
                            "hubble-relay and hubble-ui Services should NOT be in manifests when hubble_ui is disabled, but found: {}",
                            name
                        );
                    }
                }
            }
        }
    }
}
