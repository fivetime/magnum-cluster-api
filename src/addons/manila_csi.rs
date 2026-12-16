use crate::{
    addons::{
        csi::CSIComponent, ClusterAddon, ClusterAddonValues, ClusterAddonValuesError, ImageDetails,
    },
    magnum::{self, ClusterError},
};
use docker_image::DockerImage;
use include_dir::include_dir;
use k8s_openapi::api::core::v1::Toleration;
use maplit::btreemap;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Debug, Deserialize, PartialEq, Serialize)]
pub struct CSIValues {
    #[serde(rename = "shareProtocols")]
    share_protocols: Vec<ShareProtocol>,
    csimanila: CSIManila,
    nodeplugin: CSINodePlugin,
    controllerplugin: CSIControllerPlugin,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ShareProtocol {
    protocol_selector: String,
    fs_group_policy: String,
    fwd_node_plugin_endpoint: BTreeMap<String, String>,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
pub struct CSIManila {
    image: ImageDetails,

    #[serde(rename = "clientCertificates")]
    client_certificates: ClientCertificates,

    /// Added to the metadata of every new share as
    /// `manila.csi.openstack.org/cluster`.
    #[serde(rename = "clusterID")]
    cluster_id: String,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
pub struct ClientCertificates {
    enabled: bool,
    tlshd: CSIComponent,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
pub struct CSINodePlugin {
    registrar: CSIComponent,
    tolerations: Vec<Toleration>,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
pub struct CSIProvisioner {
    image: ImageDetails,

    /// Pass the PVC name and namespace and the PV name to the driver, which
    /// adds them to the metadata of the share.
    #[serde(rename = "extraCreateMetadata")]
    extra_create_metadata: bool,
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
pub struct CSIControllerPlugin {
    provisioner: CSIProvisioner,
    snapshotter: CSIComponent,
    resizer: CSIComponent,
    tolerations: Vec<Toleration>,
}

impl ClusterAddonValues for CSIValues {
    fn defaults() -> Result<Self, ClusterAddonValuesError> {
        let file = include_str!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/magnum_cluster_api/charts/openstack-manila-csi/values.yaml"
        ));
        let values: Self = serde_yaml::from_str(file)?;

        Ok(values)
    }

    fn get_mirrored_image_name(image: DockerImage, registry: &Option<String>) -> String {
        match registry {
            Some(ref registry) => format!(
                "{}/{}",
                registry.trim_end_matches('/'),
                image.name.split('/').next_back().unwrap()
            ),
            None => image.to_string(),
        }
    }
}

impl TryFrom<magnum::Cluster> for CSIValues {
    type Error = ClusterAddonValuesError;

    fn try_from(cluster: magnum::Cluster) -> Result<Self, ClusterAddonValuesError> {
        let values = Self::defaults()?;

        Ok(Self {
            share_protocols: values.share_protocols,
            csimanila: CSIManila {
                image: values
                    .csimanila
                    .image
                    .using_cluster::<Self>(&cluster, &cluster.labels.manila_csi_plugin_tag)?,
                client_certificates: values.csimanila.client_certificates,
                cluster_id: cluster.uuid.clone(),
            },
            nodeplugin: CSINodePlugin {
                registrar: CSIComponent {
                    image: values.nodeplugin.registrar.image.using_cluster::<Self>(
                        &cluster,
                        &cluster.labels.csi_node_driver_registrar_tag,
                    )?,
                },
                tolerations: vec![Toleration {
                    operator: Some("Exists".to_string()),
                    ..Default::default()
                }],
            },
            controllerplugin: CSIControllerPlugin {
                provisioner: CSIProvisioner {
                    image: values
                        .controllerplugin
                        .provisioner
                        .image
                        .using_cluster::<Self>(&cluster, &cluster.labels.csi_provisioner_tag)?,
                    extra_create_metadata: true,
                },
                snapshotter: CSIComponent {
                    image: values
                        .controllerplugin
                        .snapshotter
                        .image
                        .using_cluster::<Self>(&cluster, &cluster.labels.csi_snapshotter_tag)?,
                },
                resizer: CSIComponent {
                    image: values
                        .controllerplugin
                        .resizer
                        .image
                        .using_cluster::<Self>(&cluster, &cluster.labels.csi_resizer_tag)?,
                },
                tolerations: vec![
                    Toleration {
                        key: Some("node-role.kubernetes.io/master".to_string()),
                        effect: Some("NoSchedule".to_string()),
                        ..Default::default()
                    },
                    Toleration {
                        key: Some("node-role.kubernetes.io/control-plane".to_string()),
                        effect: Some("NoSchedule".to_string()),
                        ..Default::default()
                    },
                ],
            },
        })
    }
}

impl CSIValues {
    /// Mount NFS shares with a TLS client certificate, which takes other images.
    fn with_client_certificates(
        mut self,
        cluster: &magnum::Cluster,
        images: &ClientCertificateImages,
    ) -> Result<Self, ClusterAddonValuesError> {
        let image = |name: &str| {
            ImageDetails {
                repository: format!("{}/{}", images.repository.trim_end_matches('/'), name),
                ..Default::default()
            }
            .using_cluster::<Self>(cluster, &images.tag)
        };

        self.csimanila.image = image("manila-csi-plugin")?;
        self.csimanila.client_certificates = ClientCertificates {
            enabled: true,
            tlshd: CSIComponent {
                image: image("nfs-tlshd")?,
            },
        };
        // The root of a share belongs to root, so without this only pods that
        // run as root could write.
        for protocol in &mut self.share_protocols {
            protocol.fs_group_policy = "File".to_owned();
        }

        Ok(self)
    }
}

struct ClientCertificateImages {
    repository: String,
    tag: String,
}

pub struct Addon {
    cluster: magnum::Cluster,
    client_certificate_images: Option<ClientCertificateImages>,
}

impl Addon {
    pub fn with_client_certificates(mut self, repository: String, tag: String) -> Self {
        self.client_certificate_images = Some(ClientCertificateImages { repository, tag });
        self
    }

    fn values(&self) -> Result<CSIValues, ClusterAddonValuesError> {
        let values = CSIValues::try_from(self.cluster.clone())?;

        match &self.client_certificate_images {
            Some(images) => values.with_client_certificates(&self.cluster, images),
            None => Ok(values),
        }
    }
}

impl ClusterAddon for Addon {
    fn new(cluster: magnum::Cluster) -> Self {
        Self {
            cluster,
            client_certificate_images: None,
        }
    }

    fn enabled(&self) -> bool {
        self.cluster.labels.manila_csi_enabled.eq_ignore_ascii_case("true")
    }

    fn secret_name(&self) -> Result<String, ClusterError> {
        Ok(format!("{}-manila-csi", self.cluster.stack_id()?))
    }

    fn manifests(&self) -> Result<BTreeMap<String, String>, helm::HelmTemplateError> {
        let values = &self.values().expect("failed to create values");

        Ok(btreemap! {
            "manila-csi.yaml".to_owned() => helm::template_using_include_dir(
                include_dir!("magnum_cluster_api/charts/openstack-manila-csi"),
                "manila-csi",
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

    #[test]
    fn test_manila_csi_values_for_cluster_without_custom_registry() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder().build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CSIValues = cluster.clone().try_into().expect("failed to create values");

        assert_eq!(
            values.csimanila.image,
            ImageDetails {
                repository: "registry.k8s.io/provider-os/manila-csi-plugin".into(),
                tag: cluster.labels.manila_csi_plugin_tag,
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.nodeplugin.registrar.image,
            ImageDetails {
                repository: "registry.k8s.io/sig-storage/csi-node-driver-registrar".into(),
                tag: cluster.labels.csi_node_driver_registrar_tag,
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.controllerplugin.provisioner.image,
            ImageDetails {
                repository: "registry.k8s.io/sig-storage/csi-provisioner".into(),
                tag: cluster.labels.csi_provisioner_tag,
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.controllerplugin.snapshotter.image,
            ImageDetails {
                repository: "registry.k8s.io/sig-storage/csi-snapshotter".into(),
                tag: cluster.labels.csi_snapshotter_tag,
                use_digest: Some(true),
            }
        );
        assert_eq!(
            values.controllerplugin.resizer.image,
            ImageDetails {
                repository: "registry.k8s.io/sig-storage/csi-resizer".into(),
                tag: cluster.labels.csi_resizer_tag,
                use_digest: Some(true),
            }
        );
        assert_eq!(values.csimanila.cluster_id, cluster.uuid);
        assert!(values.controllerplugin.provisioner.extra_create_metadata);
    }

    #[test]
    fn test_manila_csi_values_for_cluster_with_custom_registry() {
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

        let values: CSIValues = cluster.clone().try_into().expect("failed to create values");

        assert_eq!(
            values.csimanila.image,
            ImageDetails {
                repository: "registry.example.com/manila-csi-plugin".into(),
                tag: cluster.labels.manila_csi_plugin_tag,
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.nodeplugin.registrar.image,
            ImageDetails {
                repository: "registry.example.com/csi-node-driver-registrar".into(),
                tag: cluster.labels.csi_node_driver_registrar_tag,
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.controllerplugin.provisioner.image,
            ImageDetails {
                repository: "registry.example.com/csi-provisioner".into(),
                tag: cluster.labels.csi_provisioner_tag,
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.controllerplugin.snapshotter.image,
            ImageDetails {
                repository: "registry.example.com/csi-snapshotter".into(),
                tag: cluster.labels.csi_snapshotter_tag,
                use_digest: Some(false),
            }
        );
        assert_eq!(
            values.controllerplugin.resizer.image,
            ImageDetails {
                repository: "registry.example.com/csi-resizer".into(),
                tag: cluster.labels.csi_resizer_tag,
                use_digest: Some(false),
            }
        );
    }

    #[test]
    fn test_common_cinder_csi_values_for_cluster() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder().build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CSIValues = cluster.clone().try_into().expect("failed to create values");

        assert_eq!(
            values.nodeplugin.tolerations,
            vec![Toleration {
                operator: Some("Exists".to_string()),
                ..Default::default()
            }]
        );
        assert_eq!(
            values.controllerplugin.tolerations,
            vec![
                Toleration {
                    key: Some("node-role.kubernetes.io/master".to_string()),
                    effect: Some("NoSchedule".to_string()),
                    ..Default::default()
                },
                Toleration {
                    key: Some("node-role.kubernetes.io/control-plane".to_string()),
                    effect: Some("NoSchedule".to_string()),
                    ..Default::default()
                },
            ]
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
        let manifests = addon.manifests().expect("failed to get manifests");

        assert!(!manifests["manila-csi.yaml"].contains("tlshd"));
        assert!(!manifests["manila-csi.yaml"].contains("--client-cert-dir"));
        assert!(manifests["manila-csi.yaml"].contains("fsGroupPolicy: None"));
        assert_eq!(
            manifests["manila-csi.yaml"]
                .matches("--cluster-id=\"sample-uuid\"")
                .count(),
            2
        );
        assert!(manifests["manila-csi.yaml"].contains("- \"--extra-create-metadata\""));
    }

    #[test]
    fn test_get_manifests_with_client_certificates() {
        for (prefix, registry) in [
            (None, "ghcr.io/example"),
            (
                Some("registry.example.com".to_string()),
                "registry.example.com",
            ),
        ] {
            let cluster = magnum::Cluster {
                uuid: "sample-uuid".to_string(),
                labels: magnum::ClusterLabels::builder()
                    .container_infra_prefix(prefix)
                    .build(),
                stack_id: "kube-abcde".to_string().into(),
                cluster_template: magnum::ClusterTemplate {
                    network_driver: "cilium".to_string(),
                },
                ..Default::default()
            };

            let addon = Addon::new(cluster)
                .with_client_certificates("ghcr.io/example/".to_string(), "v1".to_string());
            let manifests = addon.manifests().expect("failed to get manifests");
            let manifest = &manifests["manila-csi.yaml"];

            assert_eq!(
                manifest
                    .matches(&format!("image: \"{registry}/manila-csi-plugin:v1\""))
                    .count(),
                2
            );
            assert!(manifest.contains(&format!("image: \"{registry}/nfs-tlshd:v1\"")));
            assert!(manifest.contains("--client-cert-dir=/var/lib/kubelet/plugins/"));
            assert!(manifest.contains("secretName: csi-manila-secrets"));
            assert!(manifest.contains("maxSurge: 1"));
            assert!(manifest.contains("fsGroupPolicy: File"));
            assert!(!manifest.contains("fsGroupPolicy: None"));
        }
    }
}
