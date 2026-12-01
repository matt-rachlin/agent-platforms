use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

use desktop_api::{AgentInstanceId, RunId};
use desktop_components::{
    BadgeTone, ScrollAxis, UiBorder, UiFlexBasis, UiInsets, UiLength, UiNode, UiNodeKind, UiStyle,
};
use desktop_shell::{
    DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory, WidgetId,
    WidgetInstanceId,
};
use desktop_state::{
    DesktopAction, DesktopReadModel, ResourceClass, ResourceState, TopologyEdgeKind,
};
use desktop_theme::{BorderToken, ColorToken, RadiusToken, SpaceToken, TextStyleToken};

use crate::common::{TypedWidgetFactory, WidgetBehavior, empty_or_list, event_parts, state_tone};

pub(crate) fn roster_factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<AgentRoster>::new(descriptor(
        "agents-roster",
        "Running agents",
        desktop_theme::icon_ids::AGENT,
    )))
}

pub(crate) fn topology_factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<AgentTopology>::new(descriptor(
        "agent-topology",
        "Agent topology",
        desktop_theme::icon_ids::AGENT,
    )))
}

fn descriptor(id: &str, title: &'static str, icon: &'static str) -> WidgetDescriptor {
    WidgetDescriptor {
        id: WidgetId::from(id),
        title,
        icon,
        default_region: DockRegion::Left,
        min_size: LogicalSize {
            width: 220.0,
            height: 180.0,
        },
        preferred_size: LogicalSize {
            width: 340.0,
            height: 370.0,
        },
        singleton: false,
        capabilities: &[
            WidgetCapability::Selection,
            WidgetCapability::Search,
            WidgetCapability::Resize,
        ],
    }
}

#[derive(Default)]
struct AgentRoster {
    run_id: Option<RunId>,
}

impl WidgetBehavior for AgentRoster {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        self.run_id = state.selected_run_id.clone();
        let active = self
            .run_id
            .as_ref()
            .and_then(|run| state.active_agent_by_run.get(run));
        let mut agents: Vec<_> = state
            .agents
            .values()
            .filter(|agent| Some(&agent.run_id) == self.run_id.as_ref())
            .collect();
        agents.sort_by_key(|agent| {
            (
                agent.parent_agent_instance_id.is_some(),
                agent.created_at.clone(),
                agent.name.clone(),
            )
        });
        let rows = agents
            .iter()
            .map(|agent| {
                let is_active = active == Some(&agent.id);
                let parent = agent.parent_agent_instance_id.as_ref().map_or_else(
                    || "Orchestrator root".to_owned(),
                    |id| {
                        state
                            .agents
                            .get(id)
                            .map_or_else(|| format!("Parent · {id}"), |value| value.title.clone())
                    },
                );
                agent_card(
                    format!("agent.row.{}", agent.id),
                    vec![
                        UiNode::row(vec![
                            UiNode::badge(
                                if agent.parent_agent_instance_id.is_none() {
                                    "ROOT"
                                } else {
                                    "AGENT"
                                },
                                if agent.parent_agent_instance_id.is_none() {
                                    desktop_components::BadgeTone::Root
                                } else {
                                    desktop_components::BadgeTone::Auxiliary
                                },
                            ),
                            UiNode::text(agent.title.clone()),
                            UiNode::badge(agent.state.as_str(), state_tone(agent.state.as_str())),
                            if is_active {
                                UiNode::badge("ACTIVE", BadgeTone::Success)
                            } else {
                                UiNode::badge("AVAILABLE", BadgeTone::Neutral)
                            },
                        ]),
                        UiNode::text(format!(
                            "{} · {} · {}",
                            agent.name, parent, agent.model_profile
                        )),
                        command_button(
                            &format!("agent.select.{}", agent.id),
                            if is_active {
                                "Active agent"
                            } else {
                                "Set active"
                            },
                            &format!("agent.select:{}", agent.id),
                            is_active,
                        ),
                    ],
                )
            })
            .collect();
        let topology = state.topology_for_selected_run();
        let mut body = Vec::new();
        if let Some(notice) = agent_resource_notice(state) {
            body.push(notice);
        }
        body.push(intrinsic_list(empty_or_list(
            "agents.list",
            "Run agents",
            if self.run_id.is_none() {
                "Select a run to inspect its agents"
            } else {
                "No agent instances have been projected for this run"
            },
            rows,
        )));
        body.push(UiNode::new(desktop_components::UiNodeKind::Divider));
        body.push(UiNode::row(vec![
            UiNode::badge(format!("{} NODES", topology.agents.len()), BadgeTone::Info),
            UiNode::badge(
                format!("{} EDGES", topology.edges.len()),
                BadgeTone::Neutral,
            ),
            UiNode::badge(
                format!("{} TEAMS", topology.teams.len()),
                BadgeTone::Auxiliary,
            ),
        ]));
        body.push(UiNode::text(
            "The Agent topology panel provides the full authoritative edge navigator.",
        ));
        UiNode::panel(
            "widget.agents",
            "Running agents",
            Some(format!("{} active instances", agents.len())),
            vec![UiNode::scroll_manual(
                ScrollAxis::Vertical,
                UiNode::column(body).with_id("agents.body"),
            )],
        )
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, _) = event_parts(instance, event)?;
        let id = action.strip_prefix("agent.select:")?;
        Some(DesktopAction::SelectAgent {
            run_id: self.run_id.clone()?,
            agent_instance_id: AgentInstanceId::new(id),
        })
    }
}

#[derive(Default)]
struct AgentTopology {
    run_id: Option<RunId>,
}

impl WidgetBehavior for AgentTopology {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        self.run_id = state.selected_run_id.clone();
        let topology = state.topology_for_selected_run();
        let mut children = Vec::new();
        if let Some(notice) = agent_resource_notice(state) {
            children.push(notice);
        }
        children.push(topology_diagram(state, "topology.full"));
        UiNode::panel(
            "widget.topology",
            "Agent topology",
            Some(format!(
                "{} nodes · {} authoritative edges",
                topology.agents.len(),
                topology.edges.len()
            )),
            children,
        )
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, _) = event_parts(instance, event)?;
        let id = action.strip_prefix("agent.select:")?;
        Some(DesktopAction::SelectAgent {
            run_id: self.run_id.clone()?,
            agent_instance_id: AgentInstanceId::new(id),
        })
    }
}

fn agent_resource_notice(state: &DesktopReadModel) -> Option<UiNode> {
    if state.selected_run_id.is_none() {
        return Some(agent_notice(
            "agents.no-run",
            "NO RUN SELECTED",
            "Select a run to inspect agent instances and topology.",
            BadgeTone::Neutral,
        ));
    }
    let agents_state_notice = match state.resource_state(ResourceClass::Agents) {
        Some(ResourceState::Loading) => Some(agent_notice(
            "agents.loading",
            "LOADING AGENTS",
            "Fetching the authoritative agent projection.",
            BadgeTone::Info,
        )),
        Some(ResourceState::Unavailable { reason }) => Some(agent_notice(
            "agents.unavailable",
            "AGENTS UNAVAILABLE",
            reason,
            BadgeTone::Warning,
        )),
        Some(ResourceState::Failed { reason }) => Some(agent_notice(
            "agents.failed",
            "AGENT LOAD FAILED",
            reason,
            BadgeTone::Danger,
        )),
        Some(ResourceState::Stale { reason }) => Some(agent_notice(
            "agents.stale",
            "AGENT VIEW STALE",
            reason,
            BadgeTone::Warning,
        )),
        Some(ResourceState::Ready) | None => None,
    };
    if agents_state_notice.is_some() {
        return agents_state_notice;
    }
    match state.resource_state(ResourceClass::Teams) {
        Some(ResourceState::Loading) => Some(agent_notice(
            "agents.teams-loading",
            "LOADING TEAM LINKS",
            "Agent instances are visible while team membership is refreshed.",
            BadgeTone::Info,
        )),
        Some(ResourceState::Unavailable { reason }) => Some(agent_notice(
            "agents.teams-unavailable",
            "TEAM LINKS UNAVAILABLE",
            reason,
            BadgeTone::Warning,
        )),
        Some(ResourceState::Failed { reason }) => Some(agent_notice(
            "agents.teams-failed",
            "TEAM LINK LOAD FAILED",
            reason,
            BadgeTone::Danger,
        )),
        Some(ResourceState::Stale { reason }) => Some(agent_notice(
            "agents.teams-stale",
            "TEAM LINKS STALE",
            reason,
            BadgeTone::Warning,
        )),
        Some(ResourceState::Ready) | None => None,
    }
}

fn agent_notice(id: &str, label: &str, detail: &str, tone: BadgeTone) -> UiNode {
    agent_card(
        id.to_owned(),
        vec![UiNode::badge(label, tone), UiNode::text(detail.to_owned())],
    )
}

fn agent_card(id: String, children: Vec<UiNode>) -> UiNode {
    let mut card = UiNode::column(children).with_id(id);
    card.style = UiStyle {
        background: Some(ColorToken::Paper),
        foreground: Some(ColorToken::TextPrimaryDark),
        border: Some(UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::BorderSoft,
        }),
        radius: RadiusToken::Subtle,
        padding: UiInsets::all(SpaceToken::Sm),
        gap: SpaceToken::Xs,
        width: UiLength::Fill,
        min_width: Some(0),
        ..UiStyle::default()
    };
    card.semantics.label = Some("Agent status".to_owned());
    card
}

fn command_button(id: &str, label: &str, action: &str, disabled: bool) -> UiNode {
    let mut button = UiNode::button(id, label, action);
    if let UiNodeKind::Button {
        disabled: current, ..
    } = &mut button.kind
    {
        *current = disabled;
    }
    button.semantics.disabled = disabled;
    button
}

fn intrinsic_list(mut node: UiNode) -> UiNode {
    node.style.flex_basis = UiFlexBasis::Auto;
    node.style.grow = 0;
    node.style.shrink = Some(0);
    node
}

fn topology_diagram(state: &DesktopReadModel, id: &str) -> UiNode {
    let topology = state.topology_for_selected_run();
    if topology.agents.is_empty() {
        return UiNode::text("No topology for this run").with_id(format!("{id}.empty"));
    }

    let by_id: BTreeMap<_, _> = topology
        .agents
        .iter()
        .map(|agent| (agent.id.clone(), agent))
        .collect();
    let mut layers: BTreeMap<usize, Vec<_>> = BTreeMap::new();
    for agent in &topology.agents {
        layers
            .entry(agent_depth(agent, &by_id))
            .or_default()
            .push(agent);
    }
    let active = state
        .selected_run_id
        .as_ref()
        .and_then(|run_id| state.active_agent_by_run.get(run_id));
    let mut widest_layer = 1usize;
    let layer_rows = layers
        .into_iter()
        .map(|(depth, mut agents)| {
            agents.sort_by_key(|agent| (agent.created_at.clone(), agent.id.clone()));
            widest_layer = widest_layer.max(agents.len());
            let nodes = agents
                .into_iter()
                .map(|agent| {
                    let inbound = topology
                        .edges
                        .iter()
                        .filter(|edge| edge.to == agent.id)
                        .count();
                    let outbound = topology
                        .edges
                        .iter()
                        .filter(|edge| edge.from == agent.id)
                        .count();
                    topology_node(
                        agent,
                        depth,
                        inbound,
                        outbound,
                        active == Some(&agent.id),
                        id,
                    )
                })
                .collect();
            UiNode::column(vec![
                UiNode::badge(
                    if depth == 0 {
                        "ROOT LAYER".to_owned()
                    } else {
                        format!("DELEGATION LAYER {depth}")
                    },
                    if depth == 0 {
                        desktop_components::BadgeTone::Root
                    } else {
                        desktop_components::BadgeTone::Neutral
                    },
                ),
                UiNode::row(nodes),
                UiNode::text("↓ authoritative edges continue below"),
            ])
            .with_id(format!("{id}.layer.{depth}"))
        })
        .collect::<Vec<_>>();

    let edge_rows = topology
        .edges
        .iter()
        .enumerate()
        .map(|(index, edge)| {
            let from = by_id
                .get(&edge.from)
                .map_or_else(|| edge.from.to_string(), |agent| agent.title.clone());
            let to = by_id
                .get(&edge.to)
                .map_or_else(|| edge.to.to_string(), |agent| agent.title.clone());
            let (label, tone) = match edge.kind {
                TopologyEdgeKind::Parent => {
                    ("DELEGATES".to_owned(), desktop_components::BadgeTone::Info)
                }
                TopologyEdgeKind::TeamMembership => (
                    edge.team_id
                        .as_ref()
                        .map_or_else(|| "TEAM".to_owned(), |team_id| format!("TEAM · {team_id}")),
                    desktop_components::BadgeTone::Auxiliary,
                ),
            };
            UiNode::row(vec![
                UiNode::text(from),
                UiNode::badge(label, tone),
                UiNode::text(format!("→ {to}")),
                UiNode::button(
                    format!("{id}.edge.{index}.target"),
                    "Focus target",
                    format!("agent.select:{}", edge.to),
                ),
            ])
            .with_id(format!("{id}.edge.{index}"))
        })
        .collect::<Vec<_>>();

    let parent_edges = topology
        .edges
        .iter()
        .filter(|edge| matches!(edge.kind, TopologyEdgeKind::Parent))
        .count();
    let team_edges = topology.edges.len().saturating_sub(parent_edges);
    let mut canvas = UiNode::column(vec![
        UiNode::row(vec![
            UiNode::text("LIVE TOPOLOGY"),
            UiNode::badge(
                format!("{parent_edges} delegate"),
                desktop_components::BadgeTone::Info,
            ),
            UiNode::badge(
                format!("{team_edges} team"),
                desktop_components::BadgeTone::Neutral,
            ),
        ]),
        UiNode::column(layer_rows).with_id(format!("{id}.layers")),
        UiNode::new(desktop_components::UiNodeKind::Divider),
        UiNode::text("EDGE NAVIGATOR"),
        intrinsic_list(empty_or_list(
            &format!("{id}.edges"),
            "Topology edges",
            "No relationships have been projected",
            edge_rows,
        )),
    ]);
    canvas.style.width = UiLength::Px(
        widest_layer
            .saturating_mul(236)
            .clamp(300, usize::from(u16::MAX)) as u16,
    );
    canvas.style.min_width = Some(300);
    canvas.style.gap = SpaceToken::Sm;
    let mut diagram = UiNode::scroll_manual(ScrollAxis::Both, canvas);
    diagram.id = Some(id.into());
    diagram
}

fn topology_node(
    agent: &desktop_api::AgentInstance,
    depth: usize,
    inbound: usize,
    outbound: usize,
    active: bool,
    diagram_id: &str,
) -> UiNode {
    let mut node = UiNode::column(vec![
        UiNode::row(vec![
            UiNode::badge(
                if depth == 0 { "ROOT" } else { "AGENT" },
                if depth == 0 {
                    desktop_components::BadgeTone::Root
                } else {
                    desktop_components::BadgeTone::Auxiliary
                },
            ),
            UiNode::text(agent.title.clone()),
            UiNode::badge(agent.state.as_str(), state_tone(agent.state.as_str())),
        ]),
        UiNode::row(vec![
            UiNode::badge(
                format!("{inbound} IN"),
                desktop_components::BadgeTone::Neutral,
            ),
            UiNode::badge(
                format!("{outbound} OUT"),
                desktop_components::BadgeTone::Neutral,
            ),
        ]),
        command_button(
            &format!("{diagram_id}.node.{}.select", agent.id),
            if active { "Active agent" } else { "Set active" },
            &format!("agent.select:{}", agent.id),
            active,
        ),
    ]);
    node.id = Some(format!("{diagram_id}.node.{}", agent.id).into());
    node.style = UiStyle {
        background: Some(if depth == 0 {
            ColorToken::PanelRaised
        } else {
            ColorToken::PanelControl
        }),
        border: Some(UiBorder {
            width: BorderToken::Hairline,
            color: if active || depth == 0 {
                ColorToken::AccentCyan
            } else {
                ColorToken::BorderSoft
            },
        }),
        radius: RadiusToken::Subtle,
        padding: UiInsets::symmetric(SpaceToken::Xs, SpaceToken::Sm),
        gap: SpaceToken::Xs,
        width: UiLength::Px(220),
        min_width: Some(220),
        text_style: Some(TextStyleToken::Metadata),
        ..UiStyle::default()
    };
    node
}

fn agent_depth(
    agent: &desktop_api::AgentInstance,
    by_id: &BTreeMap<AgentInstanceId, &desktop_api::AgentInstance>,
) -> usize {
    let mut depth = 0usize;
    let mut parent = agent.parent_agent_instance_id.as_ref();
    let mut visited = BTreeSet::from([agent.id.clone()]);
    while let Some(parent_id) = parent {
        if !visited.insert(parent_id.clone()) {
            break;
        }
        let Some(parent_agent) = by_id.get(parent_id) else {
            break;
        };
        depth = depth.saturating_add(1);
        parent = parent_agent.parent_agent_instance_id.as_ref();
    }
    depth
}

#[cfg(test)]
mod tests {
    use desktop_api::{AgentDefinitionId, AgentInstance, AgentState, JsonObject};

    use super::*;

    fn agent(index: usize, parent: Option<AgentInstanceId>) -> AgentInstance {
        AgentInstance {
            id: AgentInstanceId::new(format!("agent-{index}")),
            run_id: RunId::new("run-topology"),
            definition_id: AgentDefinitionId::new("definition"),
            name: format!("agent-{index}"),
            title: format!("Agent {index}"),
            state: AgentState::new("running"),
            parent_agent_instance_id: parent,
            model_profile: "logical/general".into(),
            workspace_path: None,
            version: 1,
            created_at: format!("2026-08-10T00:00:{index:02}Z"),
            updated_at: format!("2026-08-10T00:00:{index:02}Z"),
            extra: JsonObject::new(),
        }
    }

    fn visit(node: &UiNode, callback: &mut impl FnMut(&UiNode)) {
        callback(node);
        match &node.kind {
            UiNodeKind::Row { children } | UiNodeKind::Column { children } => {
                for child in children {
                    visit(child, callback);
                }
            }
            UiNodeKind::Panel {
                header_actions,
                children,
                ..
            } => {
                for child in header_actions.iter().chain(children) {
                    visit(child, callback);
                }
            }
            UiNodeKind::List { items } => {
                for child in items {
                    visit(child, callback);
                }
            }
            UiNodeKind::Scroll { child, .. } => visit(child, callback),
            _ => {}
        }
    }

    fn scroll_count(tree: &UiNode) -> usize {
        let mut count = 0;
        visit(tree, &mut |node| {
            count += usize::from(matches!(node.kind, UiNodeKind::Scroll { .. }));
        });
        count
    }

    fn has_id(tree: &UiNode, id: &str) -> bool {
        let mut found = false;
        visit(tree, &mut |node| {
            found |= node.id.as_ref().is_some_and(|value| value.0 == id);
        });
        found
    }

    #[test]
    fn topology_depth_has_no_five_level_cutoff_and_cycles_terminate() {
        let mut agents = Vec::new();
        for index in 0..9 {
            agents.push(agent(
                index,
                (index > 0).then(|| AgentInstanceId::new(format!("agent-{}", index - 1))),
            ));
        }
        let by_id: BTreeMap<_, _> = agents
            .iter()
            .map(|value| (value.id.clone(), value))
            .collect();
        assert_eq!(agent_depth(&agents[8], &by_id), 8);

        let cyclic = [
            agent(0, Some(AgentInstanceId::new("agent-1"))),
            agent(1, Some(AgentInstanceId::new("agent-0"))),
        ];
        let cyclic_by_id: BTreeMap<_, _> = cyclic
            .iter()
            .map(|value| (value.id.clone(), value))
            .collect();
        assert_eq!(agent_depth(&cyclic[0], &cyclic_by_id), 1);
    }

    #[test]
    fn roster_has_one_scroll_owner_and_an_explicit_empty_state() {
        let instance = WidgetInstanceId::from("agent-test");
        let empty = AgentRoster::default().render(&instance, &DesktopReadModel::default());
        assert_eq!(scroll_count(&empty), 1);
        assert!(has_id(&empty, "agents.no-run"));

        let run_id = RunId::new("run-topology");
        let root = agent(0, None);
        let child = agent(1, Some(root.id.clone()));
        let mut state = DesktopReadModel {
            selected_run_id: Some(run_id),
            ..DesktopReadModel::default()
        };
        state.agents.insert(root.id.clone(), root);
        state.agents.insert(child.id.clone(), child);
        let populated = AgentRoster::default().render(&instance, &state);
        assert_eq!(scroll_count(&populated), 1);
        assert!(has_id(&populated, "agent.row.agent-0"));
        assert!(has_id(&populated, "agent.row.agent-1"));
    }

    #[test]
    fn full_topology_owns_exactly_one_bidirectional_scroll_region() {
        let run_id = RunId::new("run-topology");
        let root = agent(0, None);
        let child = agent(1, Some(root.id.clone()));
        let mut state = DesktopReadModel {
            selected_run_id: Some(run_id),
            ..DesktopReadModel::default()
        };
        state.agents.insert(root.id.clone(), root);
        state.agents.insert(child.id.clone(), child);
        let tree =
            AgentTopology::default().render(&WidgetInstanceId::from("topology-test"), &state);
        assert_eq!(scroll_count(&tree), 1);
        assert!(has_id(&tree, "topology.full"));
    }
}
