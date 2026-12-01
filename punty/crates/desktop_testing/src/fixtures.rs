use std::collections::BTreeMap;

use desktop_artifacts::{
    ApprovalCardState, ArtifactId, ArtifactRef, MessageContent, PlanTaskContent, ToolCallState,
};
use desktop_terminal::{LogLevel, LogRecord, LogStreamKind};
use serde::{Deserialize, Serialize};
use serde_json::json;
use thiserror::Error;

use crate::FixtureViewport;

pub const FIXTURE_TIMESTAMP: &str = "2026-08-10T14:30:00Z";
pub const FIXTURE_SCHEMA_VERSION: u32 = 1;

#[derive(Clone, Copy, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum FixtureScenario {
    FullWorkbench,
    WaitingApproval,
    FailedRun,
    LongTranscript,
    DeepTree,
    ConfigPages,
}

impl FixtureScenario {
    pub const ALL: [Self; 6] = [
        Self::FullWorkbench,
        Self::WaitingApproval,
        Self::FailedRun,
        Self::LongTranscript,
        Self::DeepTree,
        Self::ConfigPages,
    ];

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::FullWorkbench => "full-workbench",
            Self::WaitingApproval => "waiting-approval",
            Self::FailedRun => "failed-run",
            Self::LongTranscript => "long-transcript",
            Self::DeepTree => "deep-tree",
            Self::ConfigPages => "config-pages",
        }
    }
}

impl std::str::FromStr for FixtureScenario {
    type Err = FixtureError;

    fn from_str(value: &str) -> Result<Self, Self::Err> {
        Self::ALL
            .into_iter()
            .find(|scenario| scenario.as_str() == value)
            .ok_or_else(|| FixtureError::UnknownScenario(value.to_string()))
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FixtureConnection {
    pub state: String,
    pub endpoint: String,
    pub stale: bool,
    pub last_sequence: u64,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct FixtureRun {
    pub id: String,
    pub title: String,
    pub state: String,
    pub model_requested: String,
    pub model_effective: String,
    pub mode: String,
    pub thinking: String,
    pub spent_usd: f64,
    pub budget_usd: f64,
    pub activity: String,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FixtureTask {
    pub id: String,
    pub title: String,
    pub description: String,
    pub state: String,
    pub assignee: Option<String>,
    pub color_token: String,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FixtureAgent {
    pub id: String,
    pub name: String,
    pub title: String,
    pub state: String,
    pub activity: String,
    pub parent_id: Option<String>,
    pub task_id: Option<String>,
    pub color_token: String,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FixtureTopologyEdge {
    pub from: String,
    pub to: String,
    pub relation: String,
    pub active: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct FixtureTranscriptEntry {
    pub event_id: String,
    pub sequence: u64,
    pub occurred_at: String,
    pub actor_label: String,
    pub actor_kind: String,
    pub content: MessageContent,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FixtureFileKind {
    Directory,
    File,
    Symlink,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FixtureFileNode {
    pub name: String,
    pub path: String,
    pub kind: FixtureFileKind,
    pub git_state: Option<String>,
    pub children: Vec<FixtureFileNode>,
}

impl FixtureFileNode {
    pub fn max_depth(&self) -> usize {
        1 + self.children.iter().map(Self::max_depth).max().unwrap_or(0)
    }

    pub fn node_count(&self) -> usize {
        1 + self.children.iter().map(Self::node_count).sum::<usize>()
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FixtureConversation {
    pub run_id: String,
    pub title: String,
    pub summary: String,
    pub state: String,
    pub last_activity: String,
    pub agent_count: usize,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct FixtureConfigItem {
    pub id: String,
    pub title: String,
    pub summary: String,
    pub state: String,
    pub detail: BTreeMap<String, serde_json::Value>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct FixtureConfigPage {
    pub id: String,
    pub label: String,
    pub items: Vec<FixtureConfigItem>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct WorkbenchFixture {
    pub schema_version: u32,
    pub scenario: FixtureScenario,
    pub generated_at: String,
    pub viewport: FixtureViewport,
    pub connection: FixtureConnection,
    pub workspace_id: String,
    pub workspace_name: String,
    pub run: FixtureRun,
    pub tasks: Vec<FixtureTask>,
    pub agents: Vec<FixtureAgent>,
    pub topology_edges: Vec<FixtureTopologyEdge>,
    pub transcript: Vec<FixtureTranscriptEntry>,
    pub terminal: Vec<LogRecord>,
    pub file_tree: FixtureFileNode,
    pub conversations: Vec<FixtureConversation>,
    pub config_pages: Vec<FixtureConfigPage>,
    pub selected_config_page: String,
}

pub trait FixtureProvider: Send + Sync {
    fn scenarios(&self) -> &[FixtureScenario];
    fn load(&self, scenario: FixtureScenario) -> Result<WorkbenchFixture, FixtureError>;
}

#[derive(Clone, Copy, Debug, Default)]
pub struct DeterministicFixtureProvider;

impl FixtureProvider for DeterministicFixtureProvider {
    fn scenarios(&self) -> &[FixtureScenario] {
        &FixtureScenario::ALL
    }

    fn load(&self, scenario: FixtureScenario) -> Result<WorkbenchFixture, FixtureError> {
        Ok(match scenario {
            FixtureScenario::FullWorkbench => full_workbench(),
            FixtureScenario::WaitingApproval => waiting_approval(),
            FixtureScenario::FailedRun => failed_run(),
            FixtureScenario::LongTranscript => long_transcript(),
            FixtureScenario::DeepTree => deep_tree(),
            FixtureScenario::ConfigPages => config_pages(),
        })
    }
}

#[derive(Debug, Error, Clone, Eq, PartialEq)]
pub enum FixtureError {
    #[error("unknown desktop fixture scenario {0}")]
    UnknownScenario(String),
}

fn base(scenario: FixtureScenario) -> WorkbenchFixture {
    WorkbenchFixture {
        schema_version: FIXTURE_SCHEMA_VERSION,
        scenario,
        generated_at: FIXTURE_TIMESTAMP.to_string(),
        viewport: FixtureViewport::new(1920, 1080, 1_000),
        connection: FixtureConnection {
            state: "connected".to_string(),
            endpoint: "http://127.0.0.1:8000".to_string(),
            stale: false,
            last_sequence: 57,
        },
        workspace_id: "ws_fixture_punty".to_string(),
        workspace_name: "punty".to_string(),
        run: FixtureRun {
            id: "run_fixture_42".to_string(),
            title: "Workspace browser implementation".to_string(),
            state: "running".to_string(),
            model_requested: "ollama-cloud:qwen3.5".to_string(),
            model_effective: "ollama-cloud:qwen3.5".to_string(),
            mode: "execute".to_string(),
            thinking: "high".to_string(),
            spent_usd: 1.42,
            budget_usd: 5.0,
            activity: "thinking".to_string(),
        },
        tasks: fixture_tasks(),
        agents: fixture_agents(),
        topology_edges: fixture_edges(),
        transcript: fixture_transcript(),
        terminal: fixture_terminal(),
        file_tree: fixture_tree(),
        conversations: fixture_conversations(),
        config_pages: fixture_config_pages(),
        selected_config_page: "tools".to_string(),
    }
}

fn full_workbench() -> WorkbenchFixture {
    base(FixtureScenario::FullWorkbench)
}

fn waiting_approval() -> WorkbenchFixture {
    let mut fixture = base(FixtureScenario::WaitingApproval);
    fixture.run.state = "interrupted".to_string();
    fixture.run.activity = "waiting_for_approval".to_string();
    fixture.connection.last_sequence = 61;
    fixture.transcript.push(FixtureTranscriptEntry {
        event_id: "evt_fixture_approval".to_string(),
        sequence: 61,
        occurred_at: FIXTURE_TIMESTAMP.to_string(),
        actor_label: "POLICY ENGINE".to_string(),
        actor_kind: "system".to_string(),
        content: MessageContent::Approval {
            approval_id: "approval_fixture_1".to_string(),
            title: "Outbound access to registry.fedoraproject.org".to_string(),
            summary: "The worker requested a network route outside its current grant.".to_string(),
            state: ApprovalCardState::Pending,
            requested_scope: Some("once".to_string()),
        },
    });
    fixture
}

fn failed_run() -> WorkbenchFixture {
    let mut fixture = base(FixtureScenario::FailedRun);
    fixture.run.state = "failed".to_string();
    fixture.run.activity = "failed".to_string();
    fixture.tasks[1].state = "failed".to_string();
    fixture.connection.last_sequence = 64;
    fixture.transcript.push(FixtureTranscriptEntry {
        event_id: "evt_fixture_failure".to_string(),
        sequence: 64,
        occurred_at: FIXTURE_TIMESTAMP.to_string(),
        actor_label: "TOOL RESULT / TEST.RUN".to_string(),
        actor_kind: "tool".to_string(),
        content: MessageContent::Tool {
            tool_name: "test.run".to_string(),
            invocation_id: Some("inv_fixture_failed".to_string()),
            state: ToolCallState::Failed,
            summary: "3 tests failed; run stopped before integration.".to_string(),
            detail: Some("Open the runtime panel for bounded stderr and evidence.".to_string()),
        },
    });
    fixture.terminal.push(log_record(
        64,
        LogStreamKind::Stderr,
        LogLevel::Error,
        "error: assertion failed in workspace path containment",
    ));
    fixture
}

fn long_transcript() -> WorkbenchFixture {
    let mut fixture = base(FixtureScenario::LongTranscript);
    fixture.transcript = (1..=10_000)
        .map(|sequence| FixtureTranscriptEntry {
            event_id: format!("evt_fixture_{sequence:05}"),
            sequence,
            occurred_at: format!(
                "2026-08-10T14:{:02}:{:02}Z",
                (sequence / 60) % 60,
                sequence % 60
            ),
            actor_label: if sequence.is_multiple_of(2) {
                "ROOT / ORCHESTRATOR".to_string()
            } else {
                "USER".to_string()
            },
            actor_kind: if sequence.is_multiple_of(2) {
                "agent".to_string()
            } else {
                "operator".to_string()
            },
            content: if sequence.is_multiple_of(137) {
                MessageContent::Code {
                    language: Some("rust".to_string()),
                    code: format!("fn fixture_{sequence}() {{ /* deterministic */ }}"),
                    filename: Some(format!("fixture_{sequence}.rs")),
                }
            } else {
                MessageContent::Text {
                    text: format!("Deterministic transcript row {sequence:05}"),
                }
            },
        })
        .collect();
    fixture.connection.last_sequence = 10_000;
    fixture
}

fn deep_tree() -> WorkbenchFixture {
    let mut fixture = base(FixtureScenario::DeepTree);
    let mut node = FixtureFileNode {
        name: "leaf.rs".to_string(),
        path: "deep/leaf.rs".to_string(),
        kind: FixtureFileKind::File,
        git_state: Some("modified".to_string()),
        children: Vec::new(),
    };
    for depth in (1..=64).rev() {
        node = FixtureFileNode {
            name: format!("level-{depth:02}"),
            path: format!("deep/level-{depth:02}"),
            kind: FixtureFileKind::Directory,
            git_state: None,
            children: vec![node],
        };
    }
    fixture.file_tree = FixtureFileNode {
        name: "punty".to_string(),
        path: "".to_string(),
        kind: FixtureFileKind::Directory,
        git_state: None,
        children: vec![node],
    };
    fixture
}

fn config_pages() -> WorkbenchFixture {
    let mut fixture = base(FixtureScenario::ConfigPages);
    fixture.selected_config_page = "conf".to_string();
    fixture
}

fn fixture_tasks() -> Vec<FixtureTask> {
    vec![
        FixtureTask {
            id: "task_fixture_1".to_string(),
            title: "Map workspace architecture".to_string(),
            description: "Record module and authority boundaries.".to_string(),
            state: "completed".to_string(),
            assignee: Some("agent-1".to_string()),
            color_token: "green".to_string(),
        },
        FixtureTask {
            id: "task_fixture_2".to_string(),
            title: "Implement widget registry".to_string(),
            description: "Compile-time factories and layout descriptors.".to_string(),
            state: "running".to_string(),
            assignee: Some("agent-2".to_string()),
            color_token: "green".to_string(),
        },
        FixtureTask {
            id: "task_fixture_3".to_string(),
            title: "Review sandbox permissions".to_string(),
            description: "Confirm mount and path containment.".to_string(),
            state: "queued".to_string(),
            assignee: Some("agent-3".to_string()),
            color_token: "orange".to_string(),
        },
        FixtureTask {
            id: "task_fixture_4".to_string(),
            title: "Run integration suite".to_string(),
            description: "Wait for the combined build.".to_string(),
            state: "blocked".to_string(),
            assignee: Some("agent-4".to_string()),
            color_token: "red".to_string(),
        },
    ]
}

fn fixture_agents() -> Vec<FixtureAgent> {
    vec![
        agent(
            "root",
            "ROOT",
            "Root Architect",
            "planning",
            None,
            None,
            "cyan",
        ),
        agent(
            "agent-1",
            "AGENT-1",
            "Repository Analyst",
            "completed",
            Some("root"),
            Some("task_fixture_1"),
            "green",
        ),
        agent(
            "agent-2",
            "AGENT-2",
            "Interface Engineer",
            "running",
            Some("root"),
            Some("task_fixture_2"),
            "green",
        ),
        agent(
            "agent-3",
            "AGENT-3",
            "Security Reviewer",
            "waiting",
            Some("root"),
            Some("task_fixture_3"),
            "orange",
        ),
        agent(
            "agent-4",
            "AGENT-4",
            "Integration Engineer",
            "blocked",
            Some("agent-2"),
            Some("task_fixture_4"),
            "red",
        ),
    ]
}

fn agent(
    id: &str,
    name: &str,
    title: &str,
    state: &str,
    parent_id: Option<&str>,
    task_id: Option<&str>,
    color: &str,
) -> FixtureAgent {
    FixtureAgent {
        id: id.to_string(),
        name: name.to_string(),
        title: title.to_string(),
        state: state.to_string(),
        activity: format!("{state} deterministic fixture"),
        parent_id: parent_id.map(str::to_string),
        task_id: task_id.map(str::to_string),
        color_token: color.to_string(),
    }
}

fn fixture_edges() -> Vec<FixtureTopologyEdge> {
    vec![
        edge("root", "agent-1", false),
        edge("root", "agent-2", true),
        edge("root", "agent-3", false),
        edge("agent-2", "agent-4", true),
    ]
}

fn edge(from: &str, to: &str, active: bool) -> FixtureTopologyEdge {
    FixtureTopologyEdge {
        from: from.to_string(),
        to: to.to_string(),
        relation: "delegated".to_string(),
        active,
    }
}

fn fixture_transcript() -> Vec<FixtureTranscriptEntry> {
    let html = ArtifactRef {
        id: ArtifactId::new("artifact_fixture_html"),
        name: "workspace-changes.html".to_string(),
        media_type: "text/html".to_string(),
        sha256: "0123456789abcdef".repeat(4),
        size_bytes: 4_096,
        metadata: BTreeMap::new(),
    };
    vec![
        transcript(
            1,
            "USER",
            "operator",
            MessageContent::Text {
                text: "Build the workspace browser, then have a second agent review path safety."
                    .to_string(),
            },
        ),
        transcript(
            2,
            "ROOT / ORCHESTRATOR",
            "agent",
            MessageContent::Markdown {
                source: "I split the work into **implementation** and **review**.".to_string(),
            },
        ),
        transcript(
            3,
            "SYSTEM EVENT",
            "system",
            MessageContent::Plan {
                title: "Dynamic team instantiated".to_string(),
                summary: Some(
                    "Root plus implementation, security, and integration agents.".to_string(),
                ),
                tasks: vec![PlanTaskContent {
                    id: Some("task_fixture_2".to_string()),
                    title: "Implement widget registry".to_string(),
                    state: "running".to_string(),
                    assignee: Some("agent-2".to_string()),
                }],
            },
        ),
        transcript(
            4,
            "AGENT-2 / INTERFACE ENGINEER",
            "agent",
            MessageContent::HtmlArtifact {
                artifact: html,
                title: "Workspace changes".to_string(),
            },
        ),
        transcript(
            5,
            "TOOL RESULT / TEST.RUN",
            "tool",
            MessageContent::Tool {
                tool_name: "test.run".to_string(),
                invocation_id: Some("inv_fixture_31fd".to_string()),
                state: ToolCallState::Completed,
                summary: "42 passed, 2 skipped in 1.27s".to_string(),
                detail: Some("Artifact workspace-browser-test-report.json captured.".to_string()),
            },
        ),
    ]
}

fn transcript(
    sequence: u64,
    actor_label: &str,
    actor_kind: &str,
    content: MessageContent,
) -> FixtureTranscriptEntry {
    FixtureTranscriptEntry {
        event_id: format!("evt_fixture_{sequence}"),
        sequence,
        occurred_at: FIXTURE_TIMESTAMP.to_string(),
        actor_label: actor_label.to_string(),
        actor_kind: actor_kind.to_string(),
        content,
    }
}

fn fixture_terminal() -> Vec<LogRecord> {
    vec![
        log_record(
            51,
            LogStreamKind::Tool,
            LogLevel::Info,
            "tool.call workspace.write path=crates/desktop_shell/src/layout.rs",
        ),
        log_record(
            52,
            LogStreamKind::Stdout,
            LogLevel::Info,
            "11 files changed, 824 insertions(+), 17 deletions(-)",
        ),
        log_record(
            53,
            LogStreamKind::Runtime,
            LogLevel::Info,
            "cargo test --workspace --locked",
        ),
        log_record(
            54,
            LogStreamKind::Stdout,
            LogLevel::Info,
            "ok 42 passed; 0 failed; 2 ignored",
        ),
    ]
}

fn log_record(sequence: u64, stream: LogStreamKind, level: LogLevel, text: &str) -> LogRecord {
    LogRecord {
        id: format!("log_fixture_{sequence}"),
        sequence,
        occurred_at: FIXTURE_TIMESTAMP.to_string(),
        stream,
        level,
        agent_id: Some("agent-2".to_string()),
        job_id: Some("job_fixture_31fd".to_string()),
        text: text.to_string(),
        fields: BTreeMap::new(),
    }
}

fn fixture_tree() -> FixtureFileNode {
    FixtureFileNode {
        name: "punty".to_string(),
        path: "".to_string(),
        kind: FixtureFileKind::Directory,
        git_state: None,
        children: vec![FixtureFileNode {
            name: "crates".to_string(),
            path: "crates".to_string(),
            kind: FixtureFileKind::Directory,
            git_state: None,
            children: vec![
                FixtureFileNode {
                    name: "desktop_shell".to_string(),
                    path: "crates/desktop_shell".to_string(),
                    kind: FixtureFileKind::Directory,
                    git_state: None,
                    children: vec![FixtureFileNode {
                        name: "layout.rs".to_string(),
                        path: "crates/desktop_shell/src/layout.rs".to_string(),
                        kind: FixtureFileKind::File,
                        git_state: Some("modified".to_string()),
                        children: Vec::new(),
                    }],
                },
                FixtureFileNode {
                    name: "desktop_widgets".to_string(),
                    path: "crates/desktop_widgets".to_string(),
                    kind: FixtureFileKind::Directory,
                    git_state: Some("added".to_string()),
                    children: Vec::new(),
                },
            ],
        }],
    }
}

fn fixture_conversations() -> Vec<FixtureConversation> {
    vec![
        FixtureConversation {
            run_id: "run_fixture_42".to_string(),
            title: "Workspace browser implementation".to_string(),
            summary: "File tree, Git state, dynamic review, and path safety.".to_string(),
            state: "running".to_string(),
            last_activity: FIXTURE_TIMESTAMP.to_string(),
            agent_count: 5,
        },
        FixtureConversation {
            run_id: "run_fixture_39".to_string(),
            title: "Execution broker design".to_string(),
            summary: "Sandbox contracts, worker leases, and result envelopes.".to_string(),
            state: "completed".to_string(),
            last_activity: "2026-08-09T18:00:00Z".to_string(),
            agent_count: 4,
        },
    ]
}

fn fixture_config_pages() -> Vec<FixtureConfigPage> {
    vec![
        config_page(
            "tools",
            "Tools",
            vec![
                config_item(
                    "shell.exec",
                    "Shell",
                    "healthy",
                    json!({"authority": "sandbox"}),
                ),
                config_item(
                    "workspace.read",
                    "Filesystem",
                    "healthy",
                    json!({"scope": "workspace"}),
                ),
                config_item("git.status", "Git", "healthy", json!({"approval": "none"})),
            ],
        ),
        config_page(
            "kb",
            "KB",
            vec![config_item(
                "punty-code",
                "Punty Code",
                "attached",
                json!({"chunks": 18442, "backend": "lancedb"}),
            )],
        ),
        config_page(
            "agent",
            "Agent",
            vec![config_item(
                "root-architect",
                "Root Architect",
                "enabled",
                json!({"delegation": true}),
            )],
        ),
        config_page(
            "cron",
            "Cron",
            vec![config_item(
                "nightly-review",
                "Nightly repository review",
                "enabled",
                json!({"schedule": "0 02 * * *", "timezone": "America/New_York"}),
            )],
        ),
        config_page(
            "conf",
            "Conf",
            vec![config_item(
                "appearance",
                "Appearance",
                "configured",
                json!({"theme": "plum-charcoal", "density": "compact"}),
            )],
        ),
    ]
}

fn config_page(id: &str, label: &str, items: Vec<FixtureConfigItem>) -> FixtureConfigPage {
    FixtureConfigPage {
        id: id.to_string(),
        label: label.to_string(),
        items,
    }
}

fn config_item(id: &str, title: &str, state: &str, detail: serde_json::Value) -> FixtureConfigItem {
    FixtureConfigItem {
        id: id.to_string(),
        title: title.to_string(),
        summary: format!("Deterministic {title} fixture"),
        state: state.to_string(),
        detail: detail
            .as_object()
            .cloned()
            .unwrap_or_default()
            .into_iter()
            .collect(),
    }
}
