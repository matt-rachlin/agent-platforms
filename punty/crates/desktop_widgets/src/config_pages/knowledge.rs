use std::collections::BTreeMap;

use desktop_api::{
    CreateKnowledgeBase, JsonObject, KnowledgeBase, KnowledgeBaseId, UpdateKnowledgeBase,
    WorkspaceId,
};
use desktop_components::{BadgeTone, SelectOption, UiEvent, UiNode, UiNodeKind};
use desktop_shell::{ConfigPage, ConfigPageFactory};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel};

pub(super) struct KnowledgePageFactory;

impl ConfigPageFactory for KnowledgePageFactory {
    fn id(&self) -> ConfigPageId {
        ConfigPageId::from("kb")
    }

    fn label(&self) -> &'static str {
        "KB"
    }

    fn icon(&self) -> &'static str {
        desktop_theme::icon_ids::KNOWLEDGE
    }

    fn order(&self) -> i32 {
        20
    }

    fn create(&self) -> Box<dyn ConfigPage> {
        Box::new(KnowledgePage::default())
    }
}

struct KnowledgePage {
    id: ConfigPageId,
    workspace_id: Option<WorkspaceId>,
    knowledge_bases: BTreeMap<KnowledgeBaseId, KnowledgeBase>,
    name: String,
    kind: String,
    source: String,
    memory_write_mode: String,
    retrieval_limit: String,
}

impl Default for KnowledgePage {
    fn default() -> Self {
        Self {
            id: ConfigPageId::from("kb"),
            workspace_id: None,
            knowledge_bases: BTreeMap::new(),
            name: String::new(),
            kind: "memory".to_owned(),
            source: "workspace-memory".to_owned(),
            memory_write_mode: "candidate".to_owned(),
            retrieval_limit: "20".to_owned(),
        }
    }
}

impl ConfigPage for KnowledgePage {
    fn id(&self) -> &ConfigPageId {
        &self.id
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        self.workspace_id = state.selected_workspace_id.clone();
        self.knowledge_bases = state.knowledge_bases.clone();
        let contexts = state
            .contexts
            .values()
            .filter(|context| state.selected_run_id.as_ref() == Some(&context.run_id))
            .map(|context| {
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::badge("CONTEXT", BadgeTone::Info),
                        UiNode::text(context.context_id.to_string()),
                    ]),
                    UiNode::text(format!(
                        "{} sources · {} estimated tokens · {} omitted",
                        context.sources.len(),
                        context.total_estimated_tokens,
                        context.omitted_sources.len()
                    )),
                ])
            })
            .collect();
        let lance = state
            .health
            .as_ref()
            .map(|health| health.lancedb.to_string())
            .unwrap_or_else(|| "unknown".to_owned());
        let knowledge_rows = state
            .knowledge_bases
            .values()
            .filter(|item| Some(&item.workspace_id) == self.workspace_id.as_ref())
            .map(|item| {
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(item.name.clone()),
                        UiNode::badge(item.kind.clone(), BadgeTone::Info),
                        UiNode::badge(
                            if item.attached {
                                "ATTACHED"
                            } else {
                                "DETACHED"
                            },
                            if item.attached {
                                BadgeTone::Success
                            } else {
                                BadgeTone::Warning
                            },
                        ),
                        UiNode::badge(item.status.clone(), BadgeTone::Neutral),
                    ]),
                    UiNode::text(format!(
                        "{} · {} B · write {} · retrieval {}",
                        item.source,
                        item.size_bytes,
                        item.memory_write_mode,
                        serde_json::Value::Object(item.retrieval.clone().into_iter().collect())
                    )),
                    UiNode::row(vec![
                        UiNode::button(
                            format!("kb.toggle.{}", item.id),
                            if item.attached { "Detach" } else { "Attach" },
                            format!("kb.toggle:{}", item.id),
                        ),
                        UiNode::button(
                            format!("kb.reindex.{}", item.id),
                            "Reindex",
                            format!("kb.reindex:{}", item.id),
                        ),
                    ]),
                ])
            })
            .collect();
        UiNode::column(vec![
            UiNode::row(vec![
                UiNode::badge("LanceDB", BadgeTone::Info),
                UiNode::text(lance),
            ]),
            UiNode::panel(
                "config.kb.attach",
                "Attach knowledge base",
                Some("The Python authority persists attachment and retrieval settings".to_owned()),
                vec![
                    UiNode::text_input(
                        "kb.name",
                        "Name",
                        &self.name,
                        "Project decisions",
                        "kb.name",
                    ),
                    UiNode::row(vec![
                        UiNode::text_input("kb.kind", "Type", &self.kind, "memory", "kb.kind"),
                        UiNode::text_input(
                            "kb.source",
                            "Source",
                            &self.source,
                            "workspace-memory",
                            "kb.source",
                        ),
                    ]),
                    UiNode::row(vec![
                        UiNode::select(
                            "kb.write_mode",
                            "Memory write mode",
                            self.memory_write_mode.clone(),
                            ["read_only", "candidate", "accepted"]
                                .into_iter()
                                .map(|value| SelectOption::new(value, value))
                                .collect(),
                            "kb.write_mode",
                        ),
                        UiNode::text_input(
                            "kb.limit",
                            "Retrieval limit",
                            &self.retrieval_limit,
                            "20",
                            "kb.limit",
                        ),
                    ]),
                    create_button(
                        self.workspace_id.is_none()
                            || self.name.trim().is_empty()
                            || self.source.trim().is_empty()
                            || self
                                .retrieval_limit
                                .parse::<u64>()
                                .map_or(true, |value| value == 0 || value > 200),
                    ),
                ],
            ),
            UiNode::list(
                "config.kb.list",
                "Workspace knowledge bases",
                knowledge_rows,
            ),
            UiNode::list("config.kb.contexts", "Current run contexts", contexts),
        ])
        .with_id("config.kb")
    }

    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction> {
        let (action, value) = event_parts(event)?;
        match action {
            "kb.name" => assign(&mut self.name, value),
            "kb.kind" => assign(&mut self.kind, value),
            "kb.source" => assign(&mut self.source, value),
            "kb.write_mode" => assign(&mut self.memory_write_mode, value),
            "kb.limit" => assign(&mut self.retrieval_limit, value),
            "kb.create" => {
                let workspace_id = self.workspace_id.clone()?;
                let limit = self.retrieval_limit.parse::<u64>().ok()?;
                if self.name.trim().is_empty() || !(1..=200).contains(&limit) {
                    return None;
                }
                let mut retrieval = JsonObject::new();
                retrieval.insert("limit".to_owned(), limit.into());
                let request = CreateKnowledgeBase {
                    name: self.name.trim().to_owned(),
                    kind: self.kind.trim().to_owned(),
                    source: self.source.trim().to_owned(),
                    permissions: vec!["read".to_owned(), "write".to_owned()],
                    retrieval,
                    memory_write_mode: self.memory_write_mode.clone(),
                };
                self.name.clear();
                Some(DesktopAction::CreateKnowledgeBase {
                    workspace_id,
                    request,
                })
            }
            _ if action.starts_with("kb.toggle:") => {
                let id = KnowledgeBaseId::new(action.trim_start_matches("kb.toggle:"));
                Some(DesktopAction::UpdateKnowledgeBase {
                    knowledge_base_id: id.clone(),
                    request: UpdateKnowledgeBase {
                        attached: Some(!self.knowledge_bases.get(&id)?.attached),
                        ..UpdateKnowledgeBase::default()
                    },
                })
            }
            _ if action.starts_with("kb.reindex:") => Some(DesktopAction::UpdateKnowledgeBase {
                knowledge_base_id: KnowledgeBaseId::new(action.trim_start_matches("kb.reindex:")),
                request: UpdateKnowledgeBase {
                    reindex: true,
                    ..UpdateKnowledgeBase::default()
                },
            }),
            _ => None,
        }
    }
}

fn create_button(disabled: bool) -> UiNode {
    let mut button = UiNode::button("kb.create", "Attach knowledge base", "kb.create");
    if let UiNodeKind::Button {
        disabled: current, ..
    } = &mut button.kind
    {
        *current = disabled;
    }
    button.semantics.disabled = disabled;
    button
}

fn event_parts(event: &UiEvent) -> Option<(&str, Option<&str>)> {
    match event {
        UiEvent::Activated { action, .. } => Some((action.as_str(), None)),
        UiEvent::ValueChanged { action, value, .. }
        | UiEvent::Submitted { action, value, .. }
        | UiEvent::SelectionChanged { action, value, .. } => {
            Some((action.as_str(), Some(value.as_str())))
        }
        UiEvent::FocusChanged { .. } => None,
    }
}

fn assign(target: &mut String, value: Option<&str>) -> Option<DesktopAction> {
    *target = value.unwrap_or_default().to_owned();
    None
}
