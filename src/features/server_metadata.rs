use crate::{
    cluster_api::{
        clusterclasses::{
            ClusterClassPatches, ClusterClassPatchesDefinitions,
            ClusterClassPatchesDefinitionsJsonPatches,
            ClusterClassPatchesDefinitionsJsonPatchesValueFrom,
            ClusterClassPatchesDefinitionsSelector,
            ClusterClassPatchesDefinitionsSelectorMatchResources,
            ClusterClassPatchesDefinitionsSelectorMatchResourcesMachineDeploymentClass,
            ClusterClassVariables, ClusterClassVariablesSchema,
        },
        openstackmachinetemplates::OpenStackMachineTemplate,
    },
    features::{
        ClusterClassVariablesSchemaExt, ClusterFeatureEntry, ClusterFeaturePatches,
        ClusterFeatureVariables,
    },
};
use cluster_feature_derive::ClusterFeatureValues;
use kube::CustomResourceExt;
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};
use typed_builder::TypedBuilder;

// Inline: in a list schemars emits `$ref` for the item type, which CAPI's
// variable schema does not support.
#[derive(Clone, Serialize, Deserialize, JsonSchema, TypedBuilder)]
#[schemars(inline)]
pub struct ServerMetadataItem {
    pub key: String,
    pub value: String,
}

// build.rs prefixes the type of a field with this module, so it needs a name.
pub type ServerMetadata = Vec<ServerMetadataItem>;

#[derive(Serialize, Deserialize, ClusterFeatureValues)]
#[allow(dead_code)]
pub struct FeatureValues {
    /// Nova metadata of the servers. The cluster value is used for the control
    /// plane, every node group overrides it with its own.
    #[serde(rename = "serverMetadata")]
    pub server_metadata: ServerMetadata,
}

pub struct Feature {}

impl ClusterFeaturePatches for Feature {
    fn patches(&self) -> Vec<ClusterClassPatches> {
        vec![ClusterClassPatches {
            name: "serverMetadata".into(),
            // The API server drops an empty list from the template, and the
            // patch would then change the template on every reconcile.
            enabled_if: Some("{{ if .serverMetadata }}true{{end}}".into()),
            definitions: Some(vec![ClusterClassPatchesDefinitions {
                selector: ClusterClassPatchesDefinitionsSelector {
                    api_version: OpenStackMachineTemplate::api_resource().api_version,
                    kind: OpenStackMachineTemplate::api_resource().kind,
                    match_resources: ClusterClassPatchesDefinitionsSelectorMatchResources {
                        control_plane: Some(true),
                        machine_deployment_class: Some(
                            ClusterClassPatchesDefinitionsSelectorMatchResourcesMachineDeploymentClass {
                                names: Some(vec!["default-worker".to_string()]),
                            },
                        ),
                        ..Default::default()
                    },
                },
                json_patches: vec![ClusterClassPatchesDefinitionsJsonPatches {
                    op: "add".into(),
                    path: "/spec/template/spec/serverMetadata".into(),
                    value_from: Some(ClusterClassPatchesDefinitionsJsonPatchesValueFrom {
                        variable: Some("serverMetadata".into()),
                        ..Default::default()
                    }),
                    ..Default::default()
                }],
            }]),
            ..Default::default()
        }]
    }
}

inventory::submit! {
    ClusterFeatureEntry{ feature: &Feature {} }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        cluster_api::openstackmachinetemplates::OpenStackMachineTemplateTemplateSpecServerMetadata,
        features::test::TestClusterResources, resources::fixtures::default_values,
    };
    use pretty_assertions::assert_eq;

    #[test]
    fn test_apply_patches() {
        let feature = Feature {};

        let values = default_values();
        let patches = feature.patches();

        let mut resources = TestClusterResources::new();
        resources.apply_patches(&patches, &values);

        for template in [
            &resources.control_plane_openstack_machine_template,
            &resources.worker_openstack_machine_template,
        ] {
            assert_eq!(
                template.spec.template.spec.server_metadata,
                Some(vec![OpenStackMachineTemplateTemplateSpecServerMetadata {
                    key: "magnum_cluster_uuid".into(),
                    value: "cluster-uuid".into(),
                }])
            );
        }
    }

    #[test]
    fn test_schema_is_accepted_by_capi() {
        let variables = Feature {}.variables();
        let schema = serde_json::to_value(&variables[0].schema.open_apiv3_schema).unwrap();

        assert_eq!(variables[0].name, "serverMetadata");
        assert_eq!(schema["type"], "array");
        assert_eq!(schema["items"]["type"], "object");
        assert_eq!(schema["items"]["properties"]["key"]["type"], "string");
        assert!(!schema.to_string().contains("$ref"));
    }

    #[test]
    fn test_no_metadata_leaves_the_template_alone() {
        let feature = Feature {};

        let mut values = default_values();
        values.server_metadata = vec![];
        let patches = feature.patches();

        let mut resources = TestClusterResources::new();
        resources.apply_patches(&patches, &values);

        assert_eq!(
            resources
                .worker_openstack_machine_template
                .spec
                .template
                .spec
                .server_metadata,
            None
        );
    }
}
