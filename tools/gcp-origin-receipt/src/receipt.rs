use std::collections::HashSet;
use std::fmt;

use serde::Deserialize;
use serde_json::{Map, Value};

#[cfg(test)]
mod tests;

type JsonObject = Map<String, Value>;
type Check = Result<(), Failure>;
const ORIGIN_ENV: &str = "TRUSTFORGE_PUBLIC_ORIGIN";
const READY: &str = "CONDITION_SUCCEEDED";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    Baseline,
    Canary,
    Cutover,
    Rollback,
}

impl Phase {
    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "baseline" => Some(Self::Baseline),
            "canary" => Some(Self::Canary),
            "cutover" => Some(Self::Cutover),
            "rollback" => Some(Self::Rollback),
            _ => None,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::Baseline => "baseline",
            Self::Canary => "canary",
            Self::Cutover => "cutover",
            Self::Rollback => "rollback",
        }
    }
}

#[derive(Debug)]
pub struct Failure {
    phase: Phase,
    reason: &'static str,
}

impl fmt::Display for Failure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.phase.name(), self.reason)
    }
}

fn need(condition: bool, phase: Phase, reason: &'static str) -> Check {
    condition.then_some(()).ok_or(Failure { phase, reason })
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Bundle {
    scope: Scope,
    baseline: Service,
    canary: Option<Service>,
    cutover: Option<Service>,
    rollback: Option<Service>,
    native_revision: Revision,
    formal_revision: Option<Revision>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Scope {
    api_service: String,
    api_uri: String,
    native_origin: String,
    formal_origin: String,
    native_revision: String,
    formal_revision: String,
    canary_tag: String,
    canary_uri: String,
    image: String,
    runtime_account: String,
}

impl Scope {
    fn valid(&self) -> bool {
        let parts: Vec<_> = self.api_service.split('/').collect();
        let [
            "projects",
            project,
            "locations",
            region,
            "services",
            service,
        ] = parts.as_slice()
        else {
            return false;
        };
        [*project, *region, *service].iter().all(|v| dns_label(v))
            && dns_label(&self.native_revision)
            && dns_label(&self.formal_revision)
            && self.native_revision != self.formal_revision
            && [&self.native_revision, &self.formal_revision]
                .iter()
                .all(|v| v.starts_with(&format!("{service}-")))
            && dns_label(&self.canary_tag)
            && cloud_run_host(&self.api_uri).is_some()
            && cloud_run_host(&self.native_origin).is_some()
            && https_host(&self.formal_origin).is_some()
            && cloud_run_host(&self.canary_uri)
                .is_some_and(|host| host.starts_with(&format!("{}---", self.canary_tag)))
            && [
                &self.api_uri,
                &self.native_origin,
                &self.formal_origin,
                &self.canary_uri,
            ]
            .iter()
            .collect::<HashSet<_>>()
            .len()
                == 4
            && valid_image(&self.image)
            && self
                .runtime_account
                .split_once('@')
                .is_some_and(|(name, host)| {
                    dns_label(name)
                        && host
                            .strip_suffix(".iam.gserviceaccount.com")
                            .is_some_and(dns_label)
                })
    }

    fn revision_is(&self, reference: &str, revision: &str) -> bool {
        reference == revision
            || reference
                .strip_prefix(&self.api_service)
                .and_then(|path| path.strip_prefix("/revisions/"))
                == Some(revision)
    }
}

fn dns_label(value: &str) -> bool {
    let valid_edge = |b: &u8| b.is_ascii_lowercase() || b.is_ascii_digit();
    value.len() <= 63
        && value.as_bytes().first().is_some_and(valid_edge)
        && value.as_bytes().last().is_some_and(valid_edge)
        && value.as_bytes().iter().all(|b| valid_edge(b) || *b == b'-')
}

fn https_host(origin: &str) -> Option<&str> {
    let host = origin.strip_prefix("https://")?;
    (host.len() <= 253 && host.contains('.') && host.split('.').all(dns_label)).then_some(host)
}

fn cloud_run_host(origin: &str) -> Option<&str> {
    https_host(origin).filter(|host| host.ends_with(".run.app"))
}

fn valid_image(image: &str) -> bool {
    let Some((path, digest)) = image.split_once("@sha256:") else {
        return false;
    };
    let Some((host, image_path)) = path.split_once('/') else {
        return false;
    };
    let segments: Vec<_> = image_path.split('/').collect();
    host.strip_suffix("-docker.pkg.dev").is_some_and(dns_label)
        && segments.len() >= 3
        && segments.iter().all(|part| {
            !part.is_empty()
                && *part != "."
                && *part != ".."
                && part.bytes().all(|b| {
                    b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'-' | b'_' | b'.')
                })
        })
        && digest.len() == 64
        && digest
            .bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Service {
    name: String,
    uid: String,
    generation: String,
    observed_generation: String,
    #[serde(default)]
    reconciling: bool,
    terminal_condition: Condition,
    latest_ready_revision: String,
    latest_created_revision: String,
    uri: String,
    #[serde(default)]
    invoker_iam_disabled: bool,
    #[serde(default)]
    default_uri_disabled: bool,
    template: JsonObject,
    #[serde(default)]
    traffic: Vec<Route>,
    traffic_statuses: Vec<Route>,
    #[serde(flatten)]
    other: JsonObject,
}

#[derive(Deserialize)]
struct Condition {
    #[serde(rename = "type", default)]
    kind: String,
    state: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Revision {
    name: String,
    uid: String,
    #[serde(default)]
    reconciling: bool,
    conditions: Vec<Condition>,
    #[serde(flatten)]
    settings: JsonObject,
}

#[derive(Deserialize, PartialEq, Eq)]
enum Allocation {
    #[serde(rename = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST")]
    Latest,
    #[serde(rename = "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION")]
    Revision,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Route {
    #[serde(rename = "type")]
    kind: Allocation,
    #[serde(default)]
    revision: String,
    #[serde(default)]
    percent: u8,
    #[serde(default)]
    tag: String,
    #[serde(default)]
    uri: String,
}

impl Bundle {
    pub fn verify(&self, requested: Phase) -> Check {
        let scope = &self.scope;
        let last = if self.rollback.is_some() {
            Phase::Rollback
        } else if self.cutover.is_some() {
            Phase::Cutover
        } else if self.canary.is_some() {
            Phase::Canary
        } else {
            Phase::Baseline
        };
        need(
            last == requested,
            requested,
            "receipt does not end at the requested phase",
        )?;
        need(
            (self.cutover.is_none() && self.rollback.is_none() || self.canary.is_some())
                && self.canary.is_some() == self.formal_revision.is_some(),
            requested,
            "missing earlier snapshot or unexpected revision evidence",
        )?;
        need(scope.valid(), Phase::Baseline, "invalid approved scope")?;

        let baseline_settings = stable_service_settings(&self.baseline);
        let native_template = verify_template(&self.baseline, scope, Phase::Baseline)?;
        let native_revision = verify_revision(&self.native_revision, scope, Phase::Baseline)?;
        let mut previous_generation = 0;
        for (phase, service) in [
            (Phase::Baseline, Some(&self.baseline)),
            (Phase::Canary, self.canary.as_ref()),
            (Phase::Cutover, self.cutover.as_ref()),
            (Phase::Rollback, self.rollback.as_ref()),
        ] {
            let Some(service) = service else { continue };
            let generation = service.verify(scope, &self.baseline.uid, phase)?;
            need(
                generation > previous_generation,
                phase,
                "service snapshot generation did not advance",
            )?;
            previous_generation = generation;
            need(
                stable_service_settings(service) == baseline_settings,
                phase,
                "service settings changed outside the traffic and origin update",
            )?;
            need(
                verify_template(service, scope, phase)? == native_template,
                phase,
                "service template changed outside the origin update",
            )?;
        }
        if let Some(formal_revision) = &self.formal_revision {
            need(
                formal_revision.uid != self.native_revision.uid,
                Phase::Canary,
                "native and formal revisions share a resource identity",
            )?;
            need(
                verify_revision(formal_revision, scope, Phase::Canary)? == native_revision,
                Phase::Canary,
                "revision settings changed outside the origin update",
            )?;
        }
        Ok(())
    }
}

impl Service {
    fn verify(&self, scope: &Scope, target_uid: &str, phase: Phase) -> Result<i64, Failure> {
        need(
            self.name == scope.api_service
                && self.uri == scope.api_uri
                && !target_uid.is_empty()
                && self.uid == target_uid
                && !self.other.contains_key("deleteTime")
                && !self.other.contains_key("expireTime"),
            phase,
            "service identity or canonical API URI changed",
        )?;
        need(
            !self.invoker_iam_disabled && !self.default_uri_disabled,
            phase,
            "invoker IAM check or canonical API URI disabled",
        )?;
        let generation = self.generation.parse::<i64>().unwrap_or(0);
        need(
            generation > 0
                && self.observed_generation == self.generation
                && !self.reconciling
                && self.terminal_condition.state == READY,
            phase,
            "service reconciliation failed, pending or stale",
        )?;
        let expected_latest = if phase == Phase::Baseline {
            &scope.native_revision
        } else {
            &scope.formal_revision
        };
        need(
            scope.revision_is(&self.latest_created_revision, expected_latest)
                && (scope.revision_is(&self.latest_ready_revision, expected_latest)
                    || phase == Phase::Rollback
                        && scope.revision_is(&self.latest_ready_revision, &scope.native_revision)),
            phase,
            "latest revision does not agree with this phase",
        )?;
        self.verify_traffic(&self.traffic, scope, phase, false)?;
        self.verify_traffic(&self.traffic_statuses, scope, phase, true)?;
        if matches!(phase, Phase::Cutover | Phase::Rollback)
            && let Some(urls) = self.other.get("urls")
        {
            let urls = urls
                .as_array()
                .filter(|urls| urls.iter().all(Value::is_string))
                .ok_or(Failure {
                    phase,
                    reason: "service URLs must be an array of strings",
                })?;
            need(
                !urls
                    .iter()
                    .any(|url| url.as_str() == Some(&scope.canary_uri)),
                phase,
                "service URLs retain the canary URI",
            )?;
        }
        Ok(generation)
    }

    fn verify_traffic(
        &self,
        routes: &[Route],
        scope: &Scope,
        phase: Phase,
        observed: bool,
    ) -> Check {
        let live_revision = if phase == Phase::Cutover {
            &scope.formal_revision
        } else {
            &scope.native_revision
        };
        if phase == Phase::Baseline && !observed && routes.is_empty() {
            // Cloud Run defaults an omitted desired traffic policy to 100% LATEST.
            return Ok(());
        }

        let mut live_targets = 0;
        let mut probe_targets = 0;
        let mut zero_targets = HashSet::new();
        for route in routes {
            if !observed {
                need(
                    route.uri.is_empty(),
                    phase,
                    "desired traffic includes a status URI",
                )?;
            }
            let revision = if route.kind == Allocation::Latest {
                need(
                    phase == Phase::Baseline
                        && route.tag.is_empty()
                        && (if observed {
                            scope.revision_is(&route.revision, &scope.native_revision)
                        } else {
                            route.revision.is_empty()
                        }),
                    phase,
                    "floating traffic allocation lacks an approved baseline revision",
                )?;
                scope.native_revision.as_str()
            } else if scope.revision_is(&route.revision, &scope.native_revision) {
                scope.native_revision.as_str()
            } else {
                need(
                    phase != Phase::Baseline
                        && scope.revision_is(&route.revision, &scope.formal_revision),
                    phase,
                    "traffic points outside the approved revisions",
                )?;
                scope.formal_revision.as_str()
            };

            if !route.tag.is_empty() {
                need(
                    phase == Phase::Canary
                        && route.percent == 0
                        && route.tag == scope.canary_tag
                        && revision == scope.formal_revision
                        && (!observed || route.uri == scope.canary_uri),
                    phase,
                    "unexpected tagged traffic target or canary URI",
                )?;
                probe_targets += 1;
            } else if route.percent == 0 {
                need(
                    route.kind == Allocation::Revision
                        && route.uri.is_empty()
                        && revision != live_revision
                        && zero_targets.insert(revision),
                    phase,
                    "unexpected zero-percent traffic target",
                )?;
            } else {
                need(
                    route.percent == 100
                        && revision == live_revision
                        && (route.uri.is_empty() || route.uri == scope.api_uri),
                    phase,
                    "ordinary traffic is not 100% on the expected revision",
                )?;
                live_targets += 1;
            }
        }
        need(
            live_targets == 1
                && probe_targets == usize::from(phase == Phase::Canary)
                && (phase != Phase::Canary || zero_targets.is_empty()),
            phase,
            "unexpected number of ordinary or probe traffic targets",
        )
    }
}

fn stable_service_settings(service: &Service) -> JsonObject {
    let mut value = service.other.clone();
    for key in [
        "createTime",
        "updateTime",
        "creator",
        "lastModifier",
        "client",
        "clientVersion",
        "conditions",
        "urls",
        "satisfiesPzs",
        "etag",
    ] {
        value.remove(key);
    }
    value
}

fn verify_template(service: &Service, scope: &Scope, phase: Phase) -> Result<JsonObject, Failure> {
    let mut settings = service.template.clone();
    let expected = if phase == Phase::Baseline {
        &scope.native_revision
    } else {
        &scope.formal_revision
    };
    // A service that let Cloud Run generate the initial revision can omit this field.
    if let Some(revision) = settings.remove("revision") {
        need(
            revision
                .as_str()
                .is_some_and(|name| scope.revision_is(name, expected)),
            phase,
            "template references an unexpected revision",
        )?;
    }
    settings.remove("client");
    settings.remove("clientVersion");
    verify_settings(settings, scope, phase)
}

fn verify_revision(
    revision: &Revision,
    scope: &Scope,
    phase: Phase,
) -> Result<JsonObject, Failure> {
    let mut settings = revision.settings.clone();
    let expected = if phase == Phase::Baseline {
        &scope.native_revision
    } else {
        &scope.formal_revision
    };
    let mut ready = revision
        .conditions
        .iter()
        .filter(|condition| condition.kind == "Ready");
    need(
        revision.name == format!("{}/revisions/{expected}", scope.api_service)
            && !revision.uid.is_empty()
            && !revision.reconciling
            && ready
                .next()
                .is_some_and(|condition| condition.state == READY)
            && ready.next().is_none(),
        phase,
        "revision identity or readiness does not agree with this phase",
    )?;
    need(
        settings
            .get("service")
            .and_then(Value::as_str)
            .is_some_and(|parent| {
                parent == scope.api_service || scope.api_service.rsplit('/').next() == Some(parent)
            })
            && !settings.contains_key("deleteTime")
            && !settings.contains_key("expireTime"),
        phase,
        "revision parent or lifecycle does not agree with this scope",
    )?;
    let generation = settings.get("generation").and_then(Value::as_str);
    let observed_generation = settings.get("observedGeneration").and_then(Value::as_str);
    // Some immutable Revision reads omit both generation fields. Compare the pair if supplied.
    if settings.contains_key("generation") || settings.contains_key("observedGeneration") {
        need(
            generation
                .and_then(|value| value.parse::<i64>().ok())
                .is_some_and(|value| value > 0)
                && generation == observed_generation,
            phase,
            "revision generations are incomplete or stale",
        )?;
    }
    for key in [
        "generation",
        "observedGeneration",
        "service",
        "createTime",
        "updateTime",
        "logUri",
        "satisfiesPzs",
        "scalingStatus",
        "containerStatuses",
        "creator",
        "client",
        "clientVersion",
        "etag",
    ] {
        settings.remove(key);
    }
    verify_settings(settings, scope, phase)
}

fn verify_settings(
    mut settings: JsonObject,
    scope: &Scope,
    phase: Phase,
) -> Result<JsonObject, Failure> {
    need(
        settings.get("serviceAccount").and_then(Value::as_str) == Some(&scope.runtime_account),
        phase,
        "runtime identity does not agree with this scope",
    )?;
    let invalid = |reason| Failure { phase, reason };
    let containers = settings
        .get_mut("containers")
        .and_then(Value::as_array_mut)
        .ok_or_else(|| invalid("missing API container"))?;
    let [container] = containers.as_mut_slice() else {
        return Err(invalid("expected exactly one API container"));
    };
    let container = container
        .as_object_mut()
        .ok_or_else(|| invalid("invalid API container"))?;
    need(
        container.get("image").and_then(Value::as_str) == Some(&scope.image),
        phase,
        "image does not agree with the approved digest reference",
    )?;
    let expected_origin = if phase == Phase::Baseline {
        &scope.native_origin
    } else {
        &scope.formal_origin
    };
    let env = container
        .get_mut("env")
        .and_then(Value::as_array_mut)
        .ok_or_else(|| invalid("missing API environment"))?;
    let mut names = HashSet::new();
    let mut origin_index = None;
    for (index, entry) in env.iter().enumerate() {
        let name = entry
            .get("name")
            .and_then(Value::as_str)
            .filter(|name| !name.is_empty())
            .ok_or_else(|| invalid("invalid environment entry"))?;
        need(names.insert(name), phase, "duplicate environment entry")?;
        if name == ORIGIN_ENV {
            need(
                entry.get("value").and_then(Value::as_str) == Some(expected_origin)
                    && entry.as_object().is_some_and(|fields| fields.len() == 2),
                phase,
                "API origin does not agree with this phase",
            )?;
            origin_index = Some(index);
        }
    }
    env.remove(origin_index.ok_or_else(|| invalid("missing API origin"))?);
    container.remove("buildInfo");
    Ok(settings)
}
