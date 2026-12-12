use crate::{
    addons::{ClusterAddon, ClusterAddonValues, ClusterAddonValuesError},
    magnum::{self, ClusterError},
};
use docker_image::DockerImage;
use include_dir::include_dir;
use k8s_openapi::api::core::v1::{HostPathVolumeSource, Toleration, Volume, VolumeMount};
use maplit::btreemap;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use typed_builder::TypedBuilder;

#[derive(Debug, Deserialize, PartialEq, Serialize, TypedBuilder)]
pub struct CloudControllerManagerValues {
    image: CloudControllerManagerImageValues,

    secret: CloudControllerManagerSecretValues,

    #[serde(rename = "extraVolumes")]
    extra_volumes: Vec<Volume>,

    #[serde(rename = "extraVolumeMounts")]
    extra_volume_mounts: Vec<VolumeMount>,

    cluster: CloudControllerManagerClusterValues,

    #[serde(rename = "nodeSelector")]
    node_selector: BTreeMap<String, Option<String>>,

    tolerations: Vec<Toleration>,
}

impl ClusterAddonValues for CloudControllerManagerValues {
    fn defaults() -> Result<Self, ClusterAddonValuesError> {
        let file = include_str!(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/magnum_cluster_api/charts/openstack-cloud-controller-manager/values.yaml"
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
    //         values.etcd.image.into(),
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
                    image.name.split('/').next_back().unwrap()
                )
            }
            None => image.to_string(),
        }
    }
}

impl TryFrom<magnum::Cluster> for CloudControllerManagerValues {
    type Error = ClusterAddonValuesError;

    fn try_from(cluster: magnum::Cluster) -> Result<Self, ClusterAddonValuesError> {
        let values = Self::defaults()?;

        // A hosted control plane has no nodes to run on, so this runs on the
        // workers. Helm merges the values with those of the chart, and only
        // a null removes the selector that the chart has.
        let mut node_selector = values.node_selector;
        let mut tolerations = values.tolerations;
        if cluster.labels.is_control_plane_hosted() {
            node_selector.values_mut().for_each(|value| *value = None);

            // Cluster API puts this taint on workers, and takes it away when
            // they have a provider ID, which only comes from here.
            tolerations.push(Toleration {
                key: Some("node.cluster.x-k8s.io/uninitialized".to_string()),
                effect: Some("NoSchedule".to_string()),
                ..Default::default()
            });
        }

        let image = DockerImage::parse(&values.image.repository)?;
        let values = Self::builder()
            .image(
                CloudControllerManagerImageValues::builder()
                    .repository(Self::get_mirrored_image_name(
                        image,
                        &cluster.labels.container_infra_prefix,
                    ))
                    .tag(cluster.labels.get_cloud_provider_tag())
                    .build(),
            )
            .secret(
                CloudControllerManagerSecretValues::builder()
                    .create(false)
                    .build(),
            )
            .extra_volumes(vec![
                Volume {
                    name: "k8s-certs".to_string(),
                    host_path: Some(HostPathVolumeSource {
                        path: "/etc/kubernetes/pki".to_string(),
                        type_: Some("Directory".to_string()),
                    }),
                    ..Default::default()
                },
                Volume {
                    name: "ca-certs".to_string(),
                    host_path: Some(HostPathVolumeSource {
                        path: "/etc/ssl/certs".to_string(),
                        type_: Some("DirectoryOrCreate".to_string()),
                    }),
                    ..Default::default()
                },
            ])
            .extra_volume_mounts(vec![
                VolumeMount {
                    name: "k8s-certs".to_string(),
                    mount_path: "/etc/kubernetes/pki".to_string(),
                    read_only: Some(true),
                    ..Default::default()
                },
                VolumeMount {
                    name: "ca-certs".to_string(),
                    mount_path: "/etc/ssl/certs".to_string(),
                    read_only: Some(true),
                    ..Default::default()
                },
            ])
            .cluster(
                CloudControllerManagerClusterValues::builder()
                    .name(cluster.uuid)
                    .build(),
            )
            .node_selector(node_selector)
            .tolerations(tolerations)
            .build();

        Ok(values)
    }
}

#[derive(Debug, Deserialize, PartialEq, Serialize, TypedBuilder)]
pub struct CloudControllerManagerImageValues {
    repository: String,
    tag: String,
}

#[derive(Debug, Deserialize, PartialEq, Serialize, TypedBuilder)]
pub struct CloudControllerManagerSecretValues {
    create: bool,
}

#[derive(Debug, Deserialize, PartialEq, Serialize, TypedBuilder)]
pub struct CloudControllerManagerClusterValues {
    name: String,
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
        true
    }

    fn secret_name(&self) -> Result<String, ClusterError> {
        Ok(format!("{}-cloud-provider", self.cluster.stack_id()?))
    }

    fn manifests(&self) -> Result<BTreeMap<String, String>, helm::HelmTemplateError> {
        let values = &CloudControllerManagerValues::try_from(self.cluster.clone())
            .expect("failed to create values");

        Ok(btreemap! {
            "cloud-controller-manager.yaml".to_owned() => helm::template_using_include_dir(
                include_dir!("magnum_cluster_api/charts/openstack-cloud-controller-manager"),
                "openstack-ccm",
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
    use rstest::rstest;

    #[test]
    fn test_occm_values_for_cluster_without_custom_registry() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder().build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CloudControllerManagerValues =
            cluster.clone().try_into().expect("failed to create values");

        assert_eq!(
            values.image.repository,
            "registry.k8s.io/provider-os/openstack-cloud-controller-manager"
        );
        assert_eq!(values.image.tag, "v1.30.3");
    }

    #[test]
    fn test_occm_values_for_cluster_with_custom_registry_and_tag() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder()
                .container_infra_prefix(Some("registry.example.com".to_string()))
                .cloud_provider_tag(Some("v1.32.0".to_string()))
                .build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CloudControllerManagerValues =
            cluster.clone().try_into().expect("failed to create values");

        assert_eq!(
            values.image.repository,
            "registry.example.com/openstack-cloud-controller-manager"
        );
        assert_eq!(values.image.tag, "v1.32.0");
    }

    #[test]
    fn test_occm_values_for_cluster() {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder().build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let values: CloudControllerManagerValues =
            cluster.clone().try_into().expect("failed to create values");

        assert_eq!(values.secret.create, false);
        assert_eq!(
            values.extra_volumes,
            vec![
                Volume {
                    name: "k8s-certs".to_string(),
                    host_path: Some(HostPathVolumeSource {
                        path: "/etc/kubernetes/pki".to_string(),
                        type_: Some("Directory".to_string()),
                    }),
                    ..Default::default()
                },
                Volume {
                    name: "ca-certs".to_string(),
                    host_path: Some(HostPathVolumeSource {
                        path: "/etc/ssl/certs".to_string(),
                        type_: Some("DirectoryOrCreate".to_string()),
                    }),
                    ..Default::default()
                },
            ]
        );
        assert_eq!(
            values.extra_volume_mounts,
            vec![
                VolumeMount {
                    name: "k8s-certs".to_string(),
                    mount_path: "/etc/kubernetes/pki".to_string(),
                    read_only: Some(true),
                    ..Default::default()
                },
                VolumeMount {
                    name: "ca-certs".to_string(),
                    mount_path: "/etc/ssl/certs".to_string(),
                    read_only: Some(true),
                    ..Default::default()
                },
            ]
        );
        assert_eq!(values.cluster.name, cluster.uuid,);
    }

    #[rstest]
    #[case("kubeadm", true)]
    #[case("kamaji", false)]
    fn test_manifest_scheduling(#[case] provider: &str, #[case] control_plane_nodes: bool) {
        let cluster = magnum::Cluster {
            uuid: "sample-uuid".to_string(),
            labels: magnum::ClusterLabels::builder()
                .control_plane_provider(provider.to_string())
                .build(),
            stack_id: "kube-abcde".to_string().into(),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_string(),
            },
            ..Default::default()
        };

        let manifests = Addon::new(cluster).manifests().unwrap();
        let daemon_set = serde_yaml::Deserializer::from_str(
            manifests.get("cloud-controller-manager.yaml").unwrap(),
        )
        .map(|document| serde_yaml::Value::deserialize(document).unwrap())
        .find(|document| document["kind"] == "DaemonSet")
        .expect("no DaemonSet in the manifest");

        let spec = &daemon_set["spec"]["template"]["spec"];
        let tolerated: Vec<_> = spec["tolerations"]
            .as_sequence()
            .unwrap()
            .iter()
            .filter_map(|toleration| toleration["key"].as_str())
            .collect();

        assert_eq!(
            spec["nodeSelector"]
                .get("node-role.kubernetes.io/control-plane")
                .is_some(),
            control_plane_nodes
        );
        assert_eq!(
            tolerated.contains(&"node.cluster.x-k8s.io/uninitialized"),
            !control_plane_nodes
        );
        assert!(tolerated.contains(&"node.cloudprovider.kubernetes.io/uninitialized"));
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
}
