use serde_json::json;

use super::{Bundle, Phase, Value};

const SERVICE: &str = "projects/example-project/locations/asia-east1/services/example-api";
const URI: &str = "https://example-api-123.asia-east1.run.app";
const NATIVE_ORIGIN: &str = "https://example-web-123.asia-east1.run.app";
const FORMAL_ORIGIN: &str = "https://trust.example.test";
const NATIVE: &str = "example-api-native-001";
const FORMAL: &str = "example-api-formal-002";
const IMAGE: &str = concat!(
    "asia-east1-docker.pkg.dev/example-project/example-images/api@sha256:",
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
);
const ACCOUNT: &str = "example-runtime@example-project.iam.gserviceaccount.com";
const TAG: &str = "origin-probe";
const TAG_URI: &str = "https://origin-probe---example-api-synthetic.a.run.app";
const PINNED: &str = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION";
const LATEST: &str = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST";

fn ref_name(revision: &str) -> String {
    format!("{SERVICE}/revisions/{revision}")
}

fn template(origin: &str) -> Value {
    json!({
        "serviceAccount": ACCOUNT,
        "timeout": "30s",
        "maxInstanceRequestConcurrency": 16,
        "containers": [{
            "image": IMAGE,
            "env": [
                {"name": "TRUSTFORGE_PUBLIC_ORIGIN", "value": origin},
                {"name": "APP_PLACEHOLDER", "value": "/run/app/placeholder"}
            ],
            "resources": {"limits": {"cpu": "1", "memory": "512Mi"}},
            "volumeMounts": [{"name": "app-settings", "mountPath": "/run/app"}]
        }],
        "volumes": [{"name": "app-settings", "emptyDir": {}}]
    })
}

fn revision(name: &str, origin: &str) -> Value {
    let mut document = template(origin);
    document["name"] = json!(ref_name(name));
    document["uid"] = json!(format!("{name}-synthetic-id"));
    document["service"] = json!(SERVICE);
    document["generation"] = json!("1");
    document["observedGeneration"] = json!("1");
    document["conditions"] = json!([
        {"type": "Ready", "state": "CONDITION_SUCCEEDED"},
        {"type": "ContainerHealthy", "state": "CONDITION_SUCCEEDED"}
    ]);
    document
}

fn service(generation: u64, latest: &str, origin: &str, live: &str) -> Value {
    let desired = json!([{"type": PINNED, "revision": live, "percent": 100}]);
    let observed = json!([{
        "type": PINNED, "revision": ref_name(live), "percent": 100, "uri": URI
    }]);
    json!({
        "name": SERVICE,
        "uid": "example-service-synthetic-id",
        "generation": generation.to_string(),
        "observedGeneration": generation.to_string(),
        "terminalCondition": {"type": "Ready", "state": "CONDITION_SUCCEEDED"},
        "latestReadyRevision": latest,
        "latestCreatedRevision": ref_name(latest),
        "template": template(origin),
        "traffic": desired,
        "trafficStatuses": observed,
        "uri": URI,
        "urls": [URI],
        "ingress": "INGRESS_TRAFFIC_ALL",
        "customAudiences": [],
        "scaling": {"maxInstanceCount": 2}
    })
}

fn receipt() -> Value {
    let mut baseline = service(11, NATIVE, NATIVE_ORIGIN, NATIVE);
    baseline.as_object_mut().unwrap().remove("traffic");
    baseline["trafficStatuses"][0]["type"] = json!(LATEST);
    let mut canary = service(12, FORMAL, FORMAL_ORIGIN, NATIVE);
    canary["traffic"]
        .as_array_mut()
        .unwrap()
        .push(json!({"type": PINNED, "revision": FORMAL, "tag": TAG}));
    canary["trafficStatuses"]
        .as_array_mut()
        .unwrap()
        .push(json!({
            "type": PINNED, "revision": ref_name(FORMAL), "tag": TAG, "uri": TAG_URI
        }));
    canary["urls"] = json!([URI, TAG_URI]);
    json!({
        "scope": {
            "apiService": SERVICE, "apiUri": URI, "nativeOrigin": NATIVE_ORIGIN,
            "formalOrigin": FORMAL_ORIGIN, "nativeRevision": NATIVE, "formalRevision": FORMAL,
            "canaryTag": TAG, "canaryUri": TAG_URI, "image": IMAGE, "runtimeAccount": ACCOUNT
        },
        "baseline": baseline,
        "canary": canary,
        "cutover": service(13, FORMAL, FORMAL_ORIGIN, FORMAL),
        "rollback": service(14, FORMAL, FORMAL_ORIGIN, NATIVE),
        "nativeRevision": revision(NATIVE, NATIVE_ORIGIN),
        "formalRevision": revision(FORMAL, FORMAL_ORIGIN)
    })
}

fn verify(value: Value, phase: Phase) -> Result<(), String> {
    serde_json::from_value::<Bundle>(value)
        .map_err(|_| "invalid receipt JSON".to_owned())?
        .verify(phase)
        .map_err(|error| error.to_string())
}

fn reject(value: Value, phase: Phase, expected: &str) {
    assert_eq!(verify(value, phase).unwrap_err(), expected);
}

#[test]
fn all_supported_phases_including_cutover_without_rollback() {
    let mut value = receipt();
    assert!(verify(value.clone(), Phase::Rollback).is_ok());
    value["rollback"] = Value::Null;
    assert!(verify(value.clone(), Phase::Cutover).is_ok());
    value["cutover"] = Value::Null;
    assert!(verify(value.clone(), Phase::Canary).is_ok());
    value["canary"] = Value::Null;
    value["formalRevision"] = Value::Null;
    assert!(verify(value, Phase::Baseline).is_ok());
}

#[test]
fn rollback_can_follow_successful_canary_without_cutover() {
    let mut value = receipt();
    value["cutover"] = Value::Null;
    assert!(verify(value, Phase::Rollback).is_ok());
}

#[test]
fn completed_phases_reject_a_probe_url_without_a_tagged_traffic_target() {
    for phase in [Phase::Cutover, Phase::Rollback] {
        let mut value = receipt();
        if phase == Phase::Cutover {
            value["rollback"] = Value::Null;
        }
        value[phase.name()]["urls"] = json!([URI, TAG_URI]);
        reject(
            value,
            phase,
            &format!("{}: service URLs retain the canary URI", phase.name()),
        );
    }
}

#[test]
fn completed_phases_allow_missing_empty_or_untagged_service_urls() {
    let mut value = receipt();
    value["cutover"].as_object_mut().unwrap().remove("urls");
    value["rollback"]["urls"] = json!([]);
    assert!(verify(value.clone(), Phase::Rollback).is_ok());
    value["cutover"]["urls"] = json!([URI, "https://example-formal-alias.example.com"]);
    value["rollback"]["urls"] = json!([URI, "https://example-native-alias.example.com"]);
    assert!(verify(value, Phase::Rollback).is_ok());
}

#[test]
fn completed_phases_reject_malformed_service_urls() {
    for invalid in [Value::Null, json!(URI), json!([URI, 37])] {
        let mut value = receipt();
        value["cutover"]["urls"] = invalid;
        reject(
            value,
            Phase::Rollback,
            "cutover: service URLs must be an array of strings",
        );
    }
}

#[test]
fn requested_phase_and_complete_history_are_required() {
    reject(
        receipt(),
        Phase::Canary,
        "canary: receipt does not end at the requested phase",
    );
    let mut value = receipt();
    value["canary"] = Value::Null;
    reject(
        value,
        Phase::Rollback,
        "rollback: missing earlier snapshot or unexpected revision evidence",
    );
}

#[test]
fn stale_or_failed_reconciliation_cannot_confirm_current_traffic() {
    for (field, replacement) in [
        ("reconciling", json!(true)),
        ("observedGeneration", json!("12")),
        ("terminalCondition", json!({"state": "CONDITION_FAILED"})),
        ("terminalCondition", json!({"state": "CONDITION_PENDING"})),
    ] {
        let mut value = receipt();
        value["cutover"][field] = replacement;
        reject(
            value,
            Phase::Rollback,
            "cutover: service reconciliation failed, pending or stale",
        );
    }
    let mut value = receipt();
    value["rollback"]["generation"] = json!("13");
    value["rollback"]["observedGeneration"] = json!("13");
    reject(
        value,
        Phase::Rollback,
        "rollback: service snapshot generation did not advance",
    );
}

#[test]
fn service_identity_uri_and_private_setting_cannot_drift() {
    for (field, replacement) in [
        (
            "name",
            json!("projects/elsewhere/locations/asia-east1/services/example-api"),
        ),
        ("uri", json!(TAG_URI)),
        ("uid", json!("replacement-service")),
        ("deleteTime", json!("2000-01-01T00:00:00Z")),
        ("expireTime", json!("2000-01-01T00:00:00Z")),
    ] {
        let mut value = receipt();
        value["canary"][field] = replacement;
        reject(
            value,
            Phase::Rollback,
            "canary: service identity or canonical API URI changed",
        );
    }
    for field in ["invokerIamDisabled", "defaultUriDisabled"] {
        let mut value = receipt();
        value["cutover"][field] = json!(true);
        reject(
            value,
            Phase::Rollback,
            "cutover: invoker IAM check or canonical API URI disabled",
        );
    }
}

#[test]
fn baseline_default_latest_needs_exact_observed_target() {
    let mut value = receipt();
    value["baseline"]["trafficStatuses"][0]["revision"] = json!(FORMAL);
    reject(
        value,
        Phase::Rollback,
        "baseline: floating traffic allocation lacks an approved baseline revision",
    );
    let mut value = receipt();
    value["cutover"]["traffic"][0] = json!({"type": LATEST, "percent": 100});
    reject(
        value,
        Phase::Rollback,
        "cutover: floating traffic allocation lacks an approved baseline revision",
    );
}

#[test]
fn weighted_or_unknown_traffic_does_not_pass() {
    let unknown = "projects/elsewhere/locations/asia-east1/services/example-api/revisions/example-api-formal-002";
    for (field, replacement, message) in [
        (
            "percent",
            json!(10),
            "cutover: ordinary traffic is not 100% on the expected revision",
        ),
        (
            "revision",
            json!(NATIVE),
            "cutover: ordinary traffic is not 100% on the expected revision",
        ),
        (
            "revision",
            json!(unknown),
            "cutover: traffic points outside the approved revisions",
        ),
    ] {
        let mut value = receipt();
        value["cutover"]["trafficStatuses"][0][field] = replacement;
        reject(value, Phase::Rollback, message);
    }
}

#[test]
fn approved_tag_points_at_zero_traffic_formal_and_is_removed_after_probe() {
    for (field, replacement) in [
        ("tag", json!("additional-route")),
        ("uri", json!(URI)),
        ("revision", json!(NATIVE)),
        ("percent", json!(100)),
    ] {
        let mut value = receipt();
        value["canary"]["trafficStatuses"][1][field] = replacement;
        reject(
            value,
            Phase::Rollback,
            "canary: unexpected tagged traffic target or canary URI",
        );
    }
    let mut value = receipt();
    let probe = value["canary"]["trafficStatuses"][1].clone();
    value["rollback"]["trafficStatuses"]
        .as_array_mut()
        .unwrap()
        .push(probe);
    reject(
        value,
        Phase::Rollback,
        "rollback: unexpected tagged traffic target or canary URI",
    );
}

#[test]
fn zero_percent_untagged_previous_revision_during_rollback_is_inactive() {
    let mut value = receipt();
    for field in ["traffic", "trafficStatuses"] {
        value["rollback"][field]
            .as_array_mut()
            .unwrap()
            .push(json!({"type": PINNED, "revision": FORMAL, "percent": 0}));
    }
    assert!(verify(value, Phase::Rollback).is_ok());
}

#[test]
fn immutable_image_runtime_identity_and_literal_origin_are_required() {
    let mut value = receipt();
    value["formalRevision"]["containers"][0]["image"] = json!("example-private-image:latest");
    reject(
        value,
        Phase::Rollback,
        "canary: image does not agree with the approved digest reference",
    );
    let mut value = receipt();
    value["formalRevision"]["serviceAccount"] =
        json!("changed@example-project.iam.gserviceaccount.com");
    reject(
        value,
        Phase::Rollback,
        "canary: runtime identity does not agree with this scope",
    );
    let mut value = receipt();
    value["formalRevision"]["containers"][0]["env"][0]["value"] = json!(NATIVE_ORIGIN);
    reject(
        value,
        Phase::Rollback,
        "canary: API origin does not agree with this phase",
    );
    let mut value = receipt();
    value["formalRevision"]["containers"][0]["env"][1] =
        value["formalRevision"]["containers"][0]["env"][0].clone();
    reject(
        value,
        Phase::Rollback,
        "canary: duplicate environment entry",
    );
}

#[test]
fn unrelated_service_template_and_revision_drift_fail_closed() {
    let mut value = receipt();
    value["cutover"]["customAudiences"] = json!(["https://another-audience.example"]);
    reject(
        value,
        Phase::Rollback,
        "cutover: service settings changed outside the traffic and origin update",
    );
    let mut value = receipt();
    value["canary"]["template"]["maxInstanceRequestConcurrency"] = json!(17);
    reject(
        value,
        Phase::Rollback,
        "canary: service template changed outside the origin update",
    );
    let mut value = receipt();
    value["formalRevision"]["containers"][0]["resources"]["limits"]["cpu"] = json!("2");
    reject(
        value,
        Phase::Rollback,
        "canary: revision settings changed outside the origin update",
    );
    let mut value = receipt();
    value["formalRevision"]["volumes"][0]["emptyDir"]["sizeLimit"] = json!("1Gi");
    reject(
        value,
        Phase::Rollback,
        "canary: revision settings changed outside the origin update",
    );
}

#[test]
fn revision_identity_and_readiness_are_independent_of_service_status() {
    let mut value = receipt();
    value["formalRevision"]["name"] = json!(ref_name(NATIVE));
    reject(
        value,
        Phase::Rollback,
        "canary: revision identity or readiness does not agree with this phase",
    );
    let mut value = receipt();
    value["formalRevision"]["uid"] = value["nativeRevision"]["uid"].clone();
    reject(
        value,
        Phase::Rollback,
        "canary: native and formal revisions share a resource identity",
    );
    let mut value = receipt();
    value["formalRevision"]["conditions"][0]["state"] = json!("CONDITION_FAILED");
    reject(
        value,
        Phase::Rollback,
        "canary: revision identity or readiness does not agree with this phase",
    );
    let mut value = receipt();
    value["formalRevision"]["observedGeneration"] = json!("2");
    reject(
        value,
        Phase::Rollback,
        "canary: revision generations are incomplete or stale",
    );
    let mut value = receipt();
    value["formalRevision"]["expireTime"] = json!("2000-01-01T00:00:00Z");
    reject(
        value,
        Phase::Rollback,
        "canary: revision parent or lifecycle does not agree with this scope",
    );
}

#[test]
fn expected_scope_cannot_name_a_tag_image_or_noncanonical_origin() {
    for (field, replacement) in [
        (
            "image",
            json!("asia-east1-docker.pkg.dev/example-project/example-images/api:latest"),
        ),
        (
            "formalOrigin",
            json!("https://trust.example.test/something"),
        ),
        ("nativeOrigin", json!(FORMAL_ORIGIN)),
        ("formalRevision", json!(NATIVE)),
        ("canaryUri", json!(URI)),
    ] {
        let mut value = receipt();
        value["scope"][field] = replacement;
        reject(value, Phase::Rollback, "baseline: invalid approved scope");
    }
}

#[test]
fn errors_do_not_echo_private_inputs() {
    let mut value = receipt();
    value["formalRevision"]["containers"][0]["env"][1]["value"] = json!("PRIVATE_TEST_MARKER");
    reject(
        value,
        Phase::Rollback,
        "canary: revision settings changed outside the origin update",
    );
}
