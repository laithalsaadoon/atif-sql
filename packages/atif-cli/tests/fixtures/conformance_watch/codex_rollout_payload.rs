// Excerpt of codex-rs/history/src/rollout_payload.rs from https://github.com/openai/codex at tag rust-v0.175.0
// (Apache-2.0, Copyright OpenAI), lines 48 to 95, unchanged. A test fixture for
// scripts/conformance_release_watch.py: it is parsed as text and never compiled.

/// Persisted rollout item used by core history and rollout storage.
#[derive(Serialize, Deserialize, JsonSchema)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(super) enum RolloutItemWire<'a> {
    SessionMeta {
        payload: Cow<'a, SessionMetaLine>,
    },
    DynamicToolsUpdated {
        payload: DynamicToolsUpdatedPayload<'a>,
    },
    ResponseItem {
        payload: ItemPayload<'a, ResponseItem>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        metadata: Option<Cow<'a, CodexHarnessMetadata>>,
    },
    InterAgentCommunication {
        payload: ItemPayload<'a, InterAgentCommunication>,
    },
    InterAgentCommunicationMetadata {
        payload: InterAgentCommunicationMetadataPayload,
    },
    Compacted {
        payload: Cow<'a, Box<CompactedItem>>,
    },
    TurnContext {
        #[serde(serialize_with = "serialize_turn_context")]
        payload: Cow<'a, TurnContextItem>,
    },
    TokenUsageRecord {
        payload: Cow<'a, TokenUsageRecord>,
    },
    WorldState {
        payload: Cow<'a, WorldStateItem>,
    },
    RetainedContext {
        payload: Cow<'a, crate::RetainedContextEvent>,
    },
    SecurityRiskScore {
        payload: Cow<'a, SecurityRiskScore>,
    },
    EventMsg {
        #[schemars(with = "EventMsg")]
        payload: RolloutEventPayload<'a>,
    },
    RealtimeItem {
        payload: Cow<'a, RealtimeItem>,
    },
}
