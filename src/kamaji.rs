//! Hosted control planes.
//!
//! A cluster with a hosted control plane uses a second `ClusterClass`, where
//! Kamaji runs the control plane as pods on the management cluster instead of
//! kubeadm on virtual machines. The infrastructure and the workers are the
//! same as in the default class, so their patches are taken from the cluster
//! features and only the control plane has patches of its own.

use crate::{
    cluster_api::{
        clusterclasses::{
            ClusterClass, ClusterClassControlPlane, ClusterClassControlPlaneNamingStrategy,
            ClusterClassPatches, ClusterClassPatchesDefinitions,
            ClusterClassPatchesDefinitionsJsonPatches,
            ClusterClassPatchesDefinitionsJsonPatchesValueFrom,
            ClusterClassPatchesDefinitionsSelector,
            ClusterClassPatchesDefinitionsSelectorMatchResources, ClusterClassVariables,
            ClusterClassVariablesSchema,
        },
        kamajicontrolplanes::{
            KamajiControlPlaneTemplate, KamajiControlPlaneTemplateSpec,
            KamajiControlPlaneTemplateTemplate,
        },
        kubeadmcontrolplanetemplates::KubeadmControlPlaneTemplate,
    },
    features::ClusterClassVariablesSchemaExt,
    resources::ClusterClassBuilder,
};
use k8s_openapi::api::core::v1::ObjectReference;
use kube::{api::ObjectMeta, Resource};
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::{collections::BTreeMap, sync::LazyLock};

pub const CONTROL_PLANE_PROVIDER: &str = "kamaji";

pub static CLUSTER_CLASS_NAME: LazyLock<String> =
    LazyLock::new(|| format!("{}-kamaji", crate::CLUSTER_CLASS_NAME.as_str()));

const VARIABLE: &str = "hostedControlPlane";

#[derive(Clone, Default, Serialize, Deserialize, JsonSchema)]
#[schemars(inline)]
pub struct ComponentResources {
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub requests: BTreeMap<String, String>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub limits: BTreeMap<String, String>,
}

/// What the operator decides about the control planes that they host. The
/// values come from the `[kamaji]` section of the Magnum configuration.
#[derive(Clone, Default, Serialize, Deserialize, JsonSchema)]
#[serde(rename_all = "camelCase")]
pub struct HostedControlPlaneConfig {
    pub data_store_name: String,
    pub service_labels: BTreeMap<String, String>,
    pub service_annotations: BTreeMap<String, String>,
    pub node_selector: BTreeMap<String, String>,
    pub api_server_resources: ComponentResources,
    pub controller_manager_resources: ComponentResources,
    pub scheduler_resources: ComponentResources,
}

pub fn control_plane_template(metadata: ObjectMeta) -> KamajiControlPlaneTemplate {
    KamajiControlPlaneTemplate {
        metadata,
        spec: KamajiControlPlaneTemplateSpec {
            template: KamajiControlPlaneTemplateTemplate {
                spec: json!({
                    "dataStoreName": "default",
                    "addons": {
                        "coreDNS": {},
                        "kubeProxy": {},
                        "konnectivity": {
                            "server": {
                                "port": 8132,
                                "resources": {
                                    "requests": {"cpu": "10m", "memory": "32Mi"},
                                    "limits": {"memory": "256Mi"},
                                },
                            },
                        },
                    },
                    // A JSON patch can only append to a list that exists and
                    // the API server drops empty ones, so every list that a
                    // patch appends to has an entry here.
                    "apiServer": {"extraArgs": ["--profiling=false"]},
                    "controllerManager": {
                        "extraArgs": ["--cloud-provider=external", "--profiling=false"],
                    },
                    "scheduler": {"extraArgs": ["--profiling=false"]},
                    "deployment": {},
                    "kubelet": {
                        "cgroupfs": "systemd",
                        "preferredAddressTypes": ["InternalIP", "ExternalIP", "Hostname"],
                    },
                    "network": {"serviceType": "LoadBalancer"},
                }),
            },
        },
    }
}

fn add_variable(path: &str, variable: &str) -> ClusterClassPatchesDefinitionsJsonPatches {
    ClusterClassPatchesDefinitionsJsonPatches {
        op: "add".into(),
        path: format!("/spec/template/spec/{path}"),
        value_from: Some(ClusterClassPatchesDefinitionsJsonPatchesValueFrom {
            variable: Some(variable.into()),
            ..Default::default()
        }),
        ..Default::default()
    }
}

fn add_template(path: &str, template: &str) -> ClusterClassPatchesDefinitionsJsonPatches {
    ClusterClassPatchesDefinitionsJsonPatches {
        op: "add".into(),
        path: format!("/spec/template/spec/{path}"),
        value_from: Some(ClusterClassPatchesDefinitionsJsonPatchesValueFrom {
            template: Some(template.into()),
            ..Default::default()
        }),
        ..Default::default()
    }
}

fn control_plane_patch(
    name: &str,
    enabled_if: Option<&str>,
    json_patches: Vec<ClusterClassPatchesDefinitionsJsonPatches>,
) -> ClusterClassPatches {
    ClusterClassPatches {
        name: name.into(),
        enabled_if: enabled_if.map(Into::into),
        definitions: Some(vec![ClusterClassPatchesDefinitions {
            selector: ClusterClassPatchesDefinitionsSelector {
                api_version: KamajiControlPlaneTemplate::api_version(&()).into(),
                kind: KamajiControlPlaneTemplate::kind(&()).into(),
                match_resources: ClusterClassPatchesDefinitionsSelectorMatchResources {
                    control_plane: Some(true),
                    ..Default::default()
                },
            },
            json_patches,
        }]),
        ..Default::default()
    }
}

/// The patches of the hosted control plane, which do what the cluster features
/// do for the kubeadm one.
fn control_plane_patches() -> Vec<ClusterClassPatches> {
    const API_SERVER_ARGS: &str = "apiServer/extraArgs/-";

    vec![
        control_plane_patch(
            "hostedControlPlane",
            None,
            vec![
                add_variable("dataStoreName", "hostedControlPlane.dataStoreName"),
                add_variable(
                    "apiServer/resources",
                    "hostedControlPlane.apiServerResources",
                ),
                add_variable(
                    "controllerManager/resources",
                    "hostedControlPlane.controllerManagerResources",
                ),
                add_variable(
                    "scheduler/resources",
                    "hostedControlPlane.schedulerResources",
                ),
                add_template(
                    API_SERVER_ARGS,
                    r#""--tls-cipher-suites={{ .apiServerTLSCipherSuites }}""#,
                ),
            ],
        ),
        // The provider drops empty maps when it writes the control plane, and the
        // topology controller puts them back, forever. So never set one.
        control_plane_patch(
            "hostedServiceLabels",
            Some("{{ if .hostedControlPlane.serviceLabels }}true{{end}}"),
            vec![add_variable(
                "network/serviceLabels",
                "hostedControlPlane.serviceLabels",
            )],
        ),
        control_plane_patch(
            "hostedServiceAnnotations",
            Some("{{ if .hostedControlPlane.serviceAnnotations }}true{{end}}"),
            vec![add_variable(
                "network/serviceAnnotations",
                "hostedControlPlane.serviceAnnotations",
            )],
        ),
        control_plane_patch(
            "hostedNodeSelector",
            Some("{{ if .hostedControlPlane.nodeSelector }}true{{end}}"),
            vec![add_variable(
                "deployment/nodeSelector",
                "hostedControlPlane.nodeSelector",
            )],
        ),
        control_plane_patch(
            "hostedAdmissionControlList",
            Some("{{ if .admissionControlList }}true{{end}}"),
            vec![add_template(
                "admissionControllers",
                "[{{ .admissionControlList }}]",
            )],
        ),
        control_plane_patch(
            "hostedAPIServerSANs",
            Some("{{ if .apiServerSANs }}true{{end}}"),
            vec![add_template("network/certSANs", "{{ .apiServerSANs }}")],
        ),
        control_plane_patch(
            "hostedImageRepository",
            Some(r#"{{ if ne .imageRepository "" }}true{{end}}"#),
            vec![
                add_variable("addons/coreDNS/imageRepository", "imageRepository"),
                add_variable("addons/kubeProxy/imageRepository", "imageRepository"),
                add_template(
                    "addons/konnectivity/agent",
                    r#"{"image": "{{ .imageRepository }}/proxy-agent"}"#,
                ),
            ],
        ),
        control_plane_patch(
            "hostedOpenidConnect",
            Some("{{ if .openidConnect.issuerUrl }}true{{end}}"),
            [
                ("oidc-issuer-url", "issuerUrl"),
                ("oidc-client-id", "clientId"),
                ("oidc-username-claim", "usernameClaim"),
                ("oidc-username-prefix", "usernamePrefix"),
                ("oidc-groups-claim", "groupsClaim"),
                ("oidc-groups-prefix", "groupsPrefix"),
            ]
            .into_iter()
            .map(|(flag, field)| {
                add_template(
                    API_SERVER_ARGS,
                    &format!(r#""--{flag}={{{{ .openidConnect.{field} }}}}""#),
                )
            })
            .collect(),
        ),
    ]
}

/// Keep what a patch does outside of the control plane.
///
/// Cluster API refuses a selector that matches nothing, and here nothing in
/// the control plane is a kubeadm template or a machine template.
fn without_kubeadm_control_plane(mut patch: ClusterClassPatches) -> Option<ClusterClassPatches> {
    let definitions: Vec<_> = patch
        .definitions
        .take()
        .unwrap_or_default()
        .into_iter()
        .filter(|definition| {
            definition.selector.kind != KubeadmControlPlaneTemplate::kind(&()).as_ref()
        })
        .filter_map(|mut definition| {
            let resources = &mut definition.selector.match_resources;
            resources.control_plane = None;

            (resources.infrastructure_cluster.is_some()
                || resources.machine_deployment_class.is_some()
                || resources.machine_pool_class.is_some())
            .then_some(definition)
        })
        .collect();

    if definitions.is_empty() {
        return None;
    }

    patch.definitions = Some(definitions);
    Some(patch)
}

pub fn cluster_class(metadata: ObjectMeta) -> ClusterClass {
    let mut cluster_class = ClusterClassBuilder::default(metadata.clone());

    let mut patches: Vec<_> = cluster_class
        .spec
        .patches
        .take()
        .unwrap_or_default()
        .into_iter()
        .filter_map(without_kubeadm_control_plane)
        .collect();
    patches.extend(control_plane_patches());
    cluster_class.spec.patches = Some(patches);

    cluster_class
        .spec
        .variables
        .get_or_insert_default()
        .push(ClusterClassVariables {
            name: VARIABLE.into(),
            required: true,
            schema: ClusterClassVariablesSchema::from_object::<HostedControlPlaneConfig>(),
            ..Default::default()
        });

    cluster_class.spec.control_plane = Some(ClusterClassControlPlane {
        // Kamaji keeps the certificate authority in a secret that is named
        // after the control plane, and uses the one that it finds. With the
        // name of the cluster, that is the authority Magnum signs the
        // credentials of the users with.
        naming_strategy: Some(ClusterClassControlPlaneNamingStrategy {
            template: Some("{{ .cluster.name }}".into()),
        }),
        r#ref: ObjectReference {
            api_version: Some(KamajiControlPlaneTemplate::api_version(&()).into()),
            kind: Some(KamajiControlPlaneTemplate::kind(&()).into()),
            name: metadata.name,
            namespace: metadata.namespace,
            ..Default::default()
        },
        ..Default::default()
    });

    cluster_class
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{features::test::ToPatch, resources::fixtures::default_values, resources::Values};
    use maplit::btreemap;
    use pretty_assertions::assert_eq;
    use serde_gtmpl::ToGtmplValue;

    #[derive(Serialize, Deserialize)]
    struct HostedValues {
        #[serde(flatten)]
        values: Values,
        #[serde(rename = "hostedControlPlane")]
        hosted_control_plane: HostedControlPlaneConfig,
    }

    fn metadata() -> ObjectMeta {
        ObjectMeta {
            name: Some("test".into()),
            namespace: Some("default".into()),
            ..Default::default()
        }
    }

    fn hosted_values(values: Values) -> HostedValues {
        HostedValues {
            values,
            hosted_control_plane: HostedControlPlaneConfig {
                data_store_name: "magnum".into(),
                service_labels: btreemap! {"pool".into() => "private".into()},
                node_selector: btreemap! {"role".into() => "control".into()},
                api_server_resources: ComponentResources {
                    requests: btreemap! {"cpu".into() => "100m".into()},
                    limits: btreemap! {"memory".into() => "2Gi".into()},
                },
                ..Default::default()
            },
        }
    }

    /// Apply the enabled patches with the given names, or all of them.
    fn patched_spec(names: &[&str], values: &HostedValues) -> serde_json::Value {
        let mut template = serde_json::to_value(control_plane_template(metadata())).unwrap();

        for patch in control_plane_patches() {
            let enabled = patch.enabled_if.is_none_or(|template| {
                gtmpl::template(&template, values.to_gtmpl_value("v1.36.7")).unwrap() == "true"
            });
            if !enabled || !(names.is_empty() || names.contains(&patch.name.as_str())) {
                continue;
            }
            for definition in patch.definitions.unwrap() {
                let patch = definition.json_patches.to_patch("v1.36.7", values);
                json_patch::patch(&mut template, &patch).unwrap();
            }
        }

        template["spec"]["template"]["spec"].clone()
    }

    #[test]
    fn test_control_plane_is_hosted() {
        let class = cluster_class(metadata());
        let control_plane = class.spec.control_plane.unwrap();

        assert_eq!(
            control_plane.r#ref.kind.as_deref(),
            Some("KamajiControlPlaneTemplate")
        );
        assert_eq!(
            control_plane.r#ref.api_version.as_deref(),
            Some("controlplane.cluster.x-k8s.io/v1alpha2")
        );
        assert_eq!(
            control_plane.naming_strategy.unwrap().template.as_deref(),
            Some("{{ .cluster.name }}")
        );
        // Both are only allowed for a control plane that has machines.
        assert!(control_plane.machine_infrastructure.is_none());
        assert!(control_plane.machine_health_check.is_none());
    }

    #[test]
    fn test_selectors_match_the_class() {
        let class = cluster_class(metadata());

        for patch in class.spec.patches.unwrap() {
            let definitions = patch.definitions.unwrap();
            assert!(!definitions.is_empty(), "{} has no definition", patch.name);

            for definition in definitions {
                let selector = definition.selector;
                assert_ne!(selector.kind, "KubeadmControlPlaneTemplate");
                assert_eq!(
                    selector.match_resources.control_plane == Some(true),
                    selector.kind == "KamajiControlPlaneTemplate",
                    "{} selects {} in the control plane",
                    patch.name,
                    selector.kind
                );
            }
        }
    }

    #[test]
    fn test_worker_patches_are_kept() {
        fn worker_patches(class: ClusterClass) -> Vec<(String, usize)> {
            class
                .spec
                .patches
                .unwrap()
                .into_iter()
                .map(|patch| {
                    let count = patch
                        .definitions
                        .unwrap()
                        .into_iter()
                        .filter(|d| {
                            let resources = &d.selector.match_resources;
                            resources.machine_deployment_class.is_some()
                                || resources.infrastructure_cluster.is_some()
                        })
                        .map(|d| d.json_patches.len())
                        .sum();
                    (patch.name, count)
                })
                .filter(|(_, count)| *count > 0)
                .collect()
        }

        let mut default = worker_patches(ClusterClassBuilder::default(metadata()));
        let mut hosted = worker_patches(cluster_class(metadata()));
        default.sort();
        hosted.sort();

        assert_eq!(default, hosted);
    }

    #[test]
    fn test_default_class_is_unchanged() {
        let class = ClusterClassBuilder::default(metadata());

        assert!(!class
            .spec
            .variables
            .unwrap()
            .iter()
            .any(|variable| variable.name == VARIABLE));
        assert!(class.spec.control_plane.unwrap().naming_strategy.is_none());
    }

    #[test]
    fn test_schema_has_no_references() {
        let class = serde_json::to_string(&cluster_class(metadata())).unwrap();

        // Cluster API doesn't know them, and refuses the class.
        assert!(!class.contains("\"$ref\""));
    }

    #[test]
    fn test_operator_configuration() {
        let names = [
            "hostedControlPlane",
            "hostedServiceLabels",
            "hostedServiceAnnotations",
            "hostedNodeSelector",
        ];
        let spec = patched_spec(&names, &hosted_values(default_values()));

        assert_eq!(spec["dataStoreName"], "magnum");
        assert_eq!(spec["network"]["serviceType"], "LoadBalancer");
        assert_eq!(spec["network"]["serviceLabels"], json!({"pool": "private"}));
        assert_eq!(
            spec["deployment"]["nodeSelector"],
            json!({"role": "control"})
        );
        assert_eq!(
            spec["apiServer"]["resources"],
            json!({"requests": {"cpu": "100m"}, "limits": {"memory": "2Gi"}})
        );
        assert_eq!(
            spec["apiServer"]["extraArgs"],
            json!([
                "--profiling=false",
                format!(
                    "--tls-cipher-suites={}",
                    default_values().api_server_tls_cipher_suites
                ),
            ])
        );
    }

    #[test]
    fn test_empty_maps_are_not_set() {
        let mut values = hosted_values(default_values());
        values.hosted_control_plane = HostedControlPlaneConfig {
            api_server_resources: ComponentResources {
                requests: btreemap! {"cpu".into() => "100m".into()},
                ..Default::default()
            },
            ..Default::default()
        };

        let spec = patched_spec(&[], &values);

        assert_eq!(spec["network"], json!({"serviceType": "LoadBalancer"}));
        assert_eq!(spec["deployment"], json!({}));
        assert_eq!(
            spec["apiServer"]["resources"],
            json!({"requests": {"cpu": "100m"}})
        );
    }

    #[test]
    fn test_admission_control_list() {
        let mut values = default_values();
        values.admission_control_list = "NodeRestriction,AlwaysPullImages".into();

        let spec = patched_spec(&["hostedAdmissionControlList"], &hosted_values(values));

        assert_eq!(
            spec["admissionControllers"],
            json!(["NodeRestriction", "AlwaysPullImages"])
        );
    }

    #[test]
    fn test_api_server_sans() {
        let mut values = default_values();
        values.api_server_sans = "- api.example.com\n- 192.0.2.10".into();

        let spec = patched_spec(&["hostedAPIServerSANs"], &hosted_values(values));

        assert_eq!(
            spec["network"]["certSANs"],
            json!(["api.example.com", "192.0.2.10"])
        );
    }

    #[test]
    fn test_image_repository() {
        let spec = patched_spec(&["hostedImageRepository"], &hosted_values(default_values()));
        let repository = "registry.example.com/cluster-api";

        assert_eq!(spec["addons"]["coreDNS"]["imageRepository"], repository);
        assert_eq!(spec["addons"]["kubeProxy"]["imageRepository"], repository);
        assert_eq!(
            spec["addons"]["konnectivity"]["agent"]["image"],
            format!("{repository}/proxy-agent")
        );
    }

    #[test]
    fn test_openid_connect() {
        let spec = patched_spec(&["hostedOpenidConnect"], &hosted_values(default_values()));

        assert_eq!(
            spec["apiServer"]["extraArgs"],
            json!([
                "--profiling=false",
                "--oidc-issuer-url=https://example.com",
                "--oidc-client-id=client-id",
                "--oidc-username-claim=email",
                "--oidc-username-prefix=email:",
                "--oidc-groups-claim=groups",
                "--oidc-groups-prefix=groups:",
            ])
        );
    }
}
