use std::collections::VecDeque;
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use bytes::Bytes;
use futures::{Stream, StreamExt, stream};
use reqwest::header::{ACCEPT, CONTENT_TYPE, HeaderValue};
use reqwest::{Method, RequestBuilder, Response};
use serde::Serialize;
use serde::de::DeserializeOwned;
use url::Url;

use crate::auth::CredentialProvider;
use crate::dto::*;
use crate::error::{ApiError, NormalizedProblem};
use crate::service::{ApprovalFilter, EventStream, EventStreamMessage, PuntyApi};
use crate::sse::{SseDecoder, SseItem, decode_canonical_event};

const MAX_JSON_BYTES: usize = 16 * 1024 * 1024;
const MAX_BINARY_BYTES: usize = 512 * 1024 * 1024;
const MAX_UPLOAD_BYTES: usize = 100 * 1024 * 1024;
pub const DEFAULT_REST_REQUEST_TIMEOUT: Duration = Duration::from_secs(60);

#[derive(Clone)]
pub struct ReqwestPuntyApi {
    base_url: Url,
    client: reqwest::Client,
    credentials: Arc<dyn CredentialProvider>,
    rest_request_timeout: Duration,
}

impl std::fmt::Debug for ReqwestPuntyApi {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("ReqwestPuntyApi")
            .field("base_url", &self.base_url)
            .field("credentials", &"CredentialProvider([REDACTED])")
            .field("rest_request_timeout", &self.rest_request_timeout)
            .finish_non_exhaustive()
    }
}

impl ReqwestPuntyApi {
    pub fn new(
        base_url: &str,
        client: reqwest::Client,
        credentials: Arc<dyn CredentialProvider>,
    ) -> Result<Self, ApiError> {
        let mut base_url =
            Url::parse(base_url).map_err(|error| ApiError::InvalidBaseUrl(error.to_string()))?;
        if !matches!(base_url.scheme(), "http" | "https") || base_url.cannot_be_a_base() {
            return Err(ApiError::InvalidBaseUrl(
                "backend URL must be an HTTP(S) base URL".to_owned(),
            ));
        }
        if !base_url.username().is_empty() || base_url.password().is_some() {
            return Err(ApiError::InvalidBaseUrl(
                "backend URL must not contain credentials".to_owned(),
            ));
        }
        base_url.set_query(None);
        base_url.set_fragment(None);
        if !base_url.path().ends_with('/') {
            base_url.set_path(&format!("{}/", base_url.path()));
        }
        Ok(Self {
            base_url,
            client,
            credentials,
            rest_request_timeout: DEFAULT_REST_REQUEST_TIMEOUT,
        })
    }

    /// Overrides the whole-request deadline applied to ordinary REST calls.
    ///
    /// The deadline is deliberately attached to individual JSON/binary requests rather than the
    /// shared `reqwest::Client`: a client-wide timeout would also terminate the long-lived SSE
    /// response while it is healthy and receiving heartbeats.
    pub fn with_rest_request_timeout(mut self, timeout: Duration) -> Result<Self, ApiError> {
        if timeout.is_zero() {
            return Err(ApiError::Protocol(
                "REST request timeout must be greater than zero".to_owned(),
            ));
        }
        self.rest_request_timeout = timeout;
        Ok(self)
    }

    pub fn base_url(&self) -> &Url {
        &self.base_url
    }

    fn endpoint(&self, segments: &[&str]) -> Result<Url, ApiError> {
        let mut url = self.base_url.clone();
        {
            let mut path = url.path_segments_mut().map_err(|_| {
                ApiError::InvalidBaseUrl("backend URL cannot contain path segments".to_owned())
            })?;
            path.pop_if_empty();
            path.push("api").push("v1");
            for segment in segments {
                path.push(segment);
            }
        }
        Ok(url)
    }

    fn model_endpoint(
        &self,
        provider: &str,
        model: &str,
        suffix: Option<&str>,
    ) -> Result<Url, ApiError> {
        if provider.trim().is_empty() || model.trim().is_empty() {
            return Err(ApiError::Protocol(
                "model provider and model identifier must be non-empty".to_owned(),
            ));
        }
        let mut segments = vec!["models", provider];
        segments.extend(model.split('/'));
        if let Some(suffix) = suffix {
            segments.push(suffix);
        }
        self.endpoint(&segments)
    }

    fn workspace_git_diff_endpoint(
        &self,
        workspace_id: &WorkspaceId,
        query: &WorkspaceGitDiffQuery,
    ) -> Result<Url, ApiError> {
        query.validate().map_err(ApiError::Protocol)?;
        let mut url = self.endpoint(&["workspaces", workspace_id.as_str(), "git", "diff"])?;
        let context_lines = query.context_lines.to_string();
        url.query_pairs_mut()
            .append_pair("staged", if query.staged { "true" } else { "false" })
            .append_pair("context_lines", &context_lines);
        if let Some(path) = query.path.as_deref() {
            url.query_pairs_mut().append_pair("path", path);
        }
        Ok(url)
    }

    fn event_stream_endpoint(
        &self,
        run_id: &RunId,
        after_sequence: u64,
        kinds: &[EventKind],
    ) -> Result<Url, ApiError> {
        let mut url = self.endpoint(&["runs", run_id.as_str(), "events"])?;
        {
            let mut query = url.query_pairs_mut();
            query.append_pair("after_sequence", &after_sequence.to_string());
            if !kinds.is_empty() {
                query.append_pair(
                    "kinds",
                    &kinds
                        .iter()
                        .map(EventKind::as_str)
                        .collect::<Vec<_>>()
                        .join(","),
                );
            }
        }
        Ok(url)
    }

    fn bounded_rest_request(&self, request: RequestBuilder) -> RequestBuilder {
        request.timeout(self.rest_request_timeout)
    }

    async fn authorize(&self, builder: RequestBuilder) -> Result<RequestBuilder, ApiError> {
        Ok(match self.credentials.bearer().await? {
            Some(credential) => builder.bearer_auth(credential.expose()),
            None => builder,
        })
    }

    async fn public_json<T: DeserializeOwned>(&self, url: Url) -> Result<T, ApiError> {
        self.decode_json(self.client.get(url)).await
    }

    async fn get_json<T: DeserializeOwned>(&self, url: Url) -> Result<T, ApiError> {
        let request = self.authorize(self.client.get(url)).await?;
        self.decode_json(request).await
    }

    async fn body_json<T: DeserializeOwned, B: Serialize + ?Sized>(
        &self,
        method: Method,
        url: Url,
        body: &B,
    ) -> Result<T, ApiError> {
        let request = self
            .authorize(self.client.request(method, url).json(body))
            .await?;
        self.decode_json(request).await
    }

    async fn decode_json<T: DeserializeOwned>(
        &self,
        request: RequestBuilder,
    ) -> Result<T, ApiError> {
        let response = self
            .bounded_rest_request(request)
            .header(ACCEPT, "application/json, application/problem+json")
            .send()
            .await
            .map_err(transport_error)?;
        let status = response.status();
        let body = read_bounded(response, MAX_JSON_BYTES).await?;
        if !status.is_success() {
            return Err(ApiError::Http {
                status: status.as_u16(),
                problem: Box::new(NormalizedProblem::from_body(status.as_u16(), &body)),
            });
        }
        serde_json::from_slice(&body).map_err(|error| ApiError::Decode {
            context: "JSON response".to_owned(),
            detail: error.to_string(),
        })
    }

    async fn get_binary(&self, url: Url) -> Result<Vec<u8>, ApiError> {
        let request = self.authorize(self.client.get(url)).await?;
        let response = self
            .bounded_rest_request(request)
            .send()
            .await
            .map_err(transport_error)?;
        let status = response.status();
        let limit = if status.is_success() {
            MAX_BINARY_BYTES
        } else {
            MAX_JSON_BYTES
        };
        let body = read_bounded(response, limit).await?;
        if !status.is_success() {
            return Err(ApiError::Http {
                status: status.as_u16(),
                problem: Box::new(NormalizedProblem::from_body(status.as_u16(), &body)),
            });
        }
        Ok(body)
    }
}

async fn read_bounded(response: Response, limit: usize) -> Result<Vec<u8>, ApiError> {
    if response
        .content_length()
        .is_some_and(|size| size > limit as u64)
    {
        return Err(ApiError::ResponseTooLarge { limit });
    }
    let mut output = Vec::new();
    let mut stream = response.bytes_stream();
    while let Some(chunk) = stream.next().await {
        let chunk = chunk.map_err(transport_error)?;
        if output.len().saturating_add(chunk.len()) > limit {
            return Err(ApiError::ResponseTooLarge { limit });
        }
        output.extend_from_slice(&chunk);
    }
    Ok(output)
}

fn transport_error(error: reqwest::Error) -> ApiError {
    let category = if error.is_timeout() {
        "request timed out"
    } else if error.is_connect() {
        "connection failed"
    } else if error.is_decode() {
        "response decoding failed"
    } else {
        "request failed"
    };
    // Reqwest does not include sensitive headers in Display, and stripping the URL also keeps
    // operator-owned file paths/query values out of persistent UI error state.
    let detail = error.without_url().to_string();
    ApiError::Transport(format!("{category}: {detail}"))
}

struct HttpSseState {
    bytes: std::pin::Pin<Box<dyn Stream<Item = Result<Bytes, reqwest::Error>> + Send>>,
    decoder: SseDecoder,
    pending: VecDeque<SseItem>,
    ended: bool,
}

fn decode_sse_response(response: Response) -> EventStream {
    let state = HttpSseState {
        bytes: Box::pin(response.bytes_stream()),
        decoder: SseDecoder::default(),
        pending: VecDeque::new(),
        ended: false,
    };
    let wire = stream::try_unfold(state, |mut state| async move {
        loop {
            if let Some(item) = state.pending.pop_front() {
                return Ok(Some((item, state)));
            }
            if state.ended {
                return Ok(None);
            }
            match state.bytes.next().await {
                Some(Ok(chunk)) => {
                    state.pending.extend(
                        state
                            .decoder
                            .feed(&chunk)
                            .map_err(|error| ApiError::Protocol(error.to_string()))?,
                    );
                }
                Some(Err(error)) => return Err(transport_error(error)),
                None => {
                    state.pending.extend(
                        state
                            .decoder
                            .finish()
                            .map_err(|error| ApiError::Protocol(error.to_string()))?,
                    );
                    state.ended = true;
                }
            }
        }
    });
    Box::pin(wire.map(|result| {
        result.and_then(|item| match item {
            SseItem::Comment(comment) => Ok(EventStreamMessage::Heartbeat { comment }),
            SseItem::Event(frame) => decode_canonical_event(frame)
                .map(Box::new)
                .map(EventStreamMessage::Event)
                .map_err(|error| ApiError::Protocol(error.to_string())),
        })
    }))
}

#[async_trait]
impl PuntyApi for ReqwestPuntyApi {
    async fn auth_config(&self) -> Result<AuthConfig, ApiError> {
        self.public_json(self.endpoint(&["auth", "config"])?).await
    }

    async fn health(&self) -> Result<Health, ApiError> {
        self.public_json(self.endpoint(&["health"])?).await
    }

    async fn capabilities(&self) -> Result<Capabilities, ApiError> {
        self.get_json(self.endpoint(&["system", "capabilities"])?)
            .await
    }

    async fn event_contract(&self) -> Result<EventContract, ApiError> {
        self.get_json(self.endpoint(&["system", "event-contract"])?)
            .await
    }

    async fn list_workspaces(&self) -> Result<Vec<Workspace>, ApiError> {
        self.get_json(self.endpoint(&["workspaces"])?).await
    }

    async fn create_workspace(&self, request: &CreateWorkspace) -> Result<Workspace, ApiError> {
        self.body_json(Method::POST, self.endpoint(&["workspaces"])?, request)
            .await
    }

    async fn update_workspace(
        &self,
        workspace_id: &WorkspaceId,
        request: &UpdateWorkspace,
    ) -> Result<Workspace, ApiError> {
        self.body_json(
            Method::PATCH,
            self.endpoint(&["workspaces", workspace_id.as_str()])?,
            request,
        )
        .await
    }

    async fn workspace_git_status(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<WorkspaceGitStatus, ApiError> {
        self.get_json(self.endpoint(&["workspaces", workspace_id.as_str(), "git", "status"])?)
            .await
    }

    async fn workspace_git_diff(
        &self,
        workspace_id: &WorkspaceId,
        query: &WorkspaceGitDiffQuery,
    ) -> Result<WorkspaceGitDiff, ApiError> {
        self.get_json(self.workspace_git_diff_endpoint(workspace_id, query)?)
            .await
    }

    async fn list_runs(&self, workspace_id: &WorkspaceId) -> Result<Vec<Run>, ApiError> {
        self.get_json(self.endpoint(&["workspaces", workspace_id.as_str(), "runs"])?)
            .await
    }

    async fn get_run(&self, run_id: &RunId) -> Result<Run, ApiError> {
        self.get_json(self.endpoint(&["runs", run_id.as_str()])?)
            .await
    }

    async fn create_run(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateRun,
        idempotency_key: Option<&str>,
    ) -> Result<Run, ApiError> {
        let url = self.endpoint(&["workspaces", workspace_id.as_str(), "runs"])?;
        let mut builder = self.client.post(url).json(request);
        if let Some(key) = idempotency_key {
            let value = HeaderValue::from_str(key)
                .map_err(|_| ApiError::Protocol("invalid Idempotency-Key header".to_owned()))?;
            builder = builder.header("Idempotency-Key", value);
        }
        self.decode_json(self.authorize(builder).await?).await
    }

    async fn update_run_model(
        &self,
        run_id: &RunId,
        request: &UpdateRunModel,
    ) -> Result<Run, ApiError> {
        self.body_json(
            Method::PATCH,
            self.endpoint(&["runs", run_id.as_str()])?,
            request,
        )
        .await
    }

    async fn send_message(
        &self,
        run_id: &RunId,
        request: &SendMessage,
    ) -> Result<CommandReceipt, ApiError> {
        let value = HeaderValue::from_str(&request.idempotency_key)
            .map_err(|_| ApiError::Protocol("invalid Idempotency-Key header".to_owned()))?;
        let builder = self
            .client
            .post(self.endpoint(&["runs", run_id.as_str(), "messages"])?)
            .header("Idempotency-Key", value)
            .json(request);
        self.decode_json(self.authorize(builder).await?).await
    }

    async fn cancel_run(&self, run_id: &RunId) -> Result<Run, ApiError> {
        let request = self
            .authorize(
                self.client
                    .post(self.endpoint(&["runs", run_id.as_str(), "cancel"])?),
            )
            .await?;
        self.decode_json(request).await
    }

    async fn event_snapshot(
        &self,
        run_id: &RunId,
        after_sequence: u64,
    ) -> Result<Vec<EventEnvelope>, ApiError> {
        let mut url = self.endpoint(&["runs", run_id.as_str(), "events", "snapshot"])?;
        url.query_pairs_mut()
            .append_pair("after_sequence", &after_sequence.to_string());
        self.get_json(url).await
    }

    async fn event_stream(
        &self,
        run_id: &RunId,
        after_sequence: u64,
        kinds: &[EventKind],
    ) -> Result<EventStream, ApiError> {
        let url = self.event_stream_endpoint(run_id, after_sequence, kinds)?;
        let response = self
            .authorize(self.client.get(url).header(ACCEPT, "text/event-stream"))
            .await?
            .send()
            .await
            .map_err(transport_error)?;
        if !response.status().is_success() {
            let status = response.status();
            let body = read_bounded(response, MAX_JSON_BYTES).await?;
            return Err(ApiError::Http {
                status: status.as_u16(),
                problem: Box::new(NormalizedProblem::from_body(status.as_u16(), &body)),
            });
        }
        let content_type = response
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default();
        if !is_event_stream_content_type(content_type) {
            return Err(ApiError::Protocol(format!(
                "event endpoint returned unexpected content type {content_type:?}"
            )));
        }
        Ok(decode_sse_response(response))
    }

    async fn verify_event_chain(&self, run_id: &RunId) -> Result<EventChainStatus, ApiError> {
        self.get_json(self.endpoint(&["runs", run_id.as_str(), "event-chain", "verify"])?)
            .await
    }

    async fn list_tasks(&self, run_id: &RunId) -> Result<Vec<Task>, ApiError> {
        self.get_json(self.endpoint(&["runs", run_id.as_str(), "tasks"])?)
            .await
    }

    async fn create_task(&self, run_id: &RunId, request: &CreateTask) -> Result<Task, ApiError> {
        self.body_json(
            Method::POST,
            self.endpoint(&["runs", run_id.as_str(), "tasks"])?,
            request,
        )
        .await
    }

    async fn update_task(&self, task_id: &TaskId, request: &UpdateTask) -> Result<Task, ApiError> {
        self.body_json(
            Method::PATCH,
            self.endpoint(&["tasks", task_id.as_str()])?,
            request,
        )
        .await
    }

    async fn delete_task(&self, task_id: &TaskId) -> Result<Task, ApiError> {
        let request = self
            .authorize(
                self.client
                    .delete(self.endpoint(&["tasks", task_id.as_str()])?),
            )
            .await?;
        self.decode_json(request).await
    }

    async fn list_agents(&self, run_id: &RunId) -> Result<Vec<AgentInstance>, ApiError> {
        self.get_json(self.endpoint(&["runs", run_id.as_str(), "agents"])?)
            .await
    }

    async fn list_teams(&self, run_id: &RunId) -> Result<Vec<TeamInstance>, ApiError> {
        self.get_json(self.endpoint(&["runs", run_id.as_str(), "teams"])?)
            .await
    }

    async fn list_agent_definitions(&self) -> Result<Vec<AgentDefinition>, ApiError> {
        self.get_json(self.endpoint(&["agent-definitions"])?).await
    }

    async fn get_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
    ) -> Result<AgentDefinition, ApiError> {
        self.get_json(self.endpoint(&["agent-definitions", definition_id.as_str()])?)
            .await
    }

    async fn create_agent_definition(
        &self,
        definition: &AgentDefinition,
    ) -> Result<AgentDefinition, ApiError> {
        self.body_json(
            Method::POST,
            self.endpoint(&["agent-definitions"])?,
            definition,
        )
        .await
    }

    async fn replace_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
        definition: &AgentDefinition,
    ) -> Result<AgentDefinition, ApiError> {
        self.body_json(
            Method::PUT,
            self.endpoint(&["agent-definitions", definition_id.as_str()])?,
            definition,
        )
        .await
    }

    async fn retire_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
    ) -> Result<AgentDefinition, ApiError> {
        let request = self
            .authorize(
                self.client
                    .delete(self.endpoint(&["agent-definitions", definition_id.as_str()])?),
            )
            .await?;
        self.decode_json(request).await
    }

    async fn list_contexts(&self, run_id: &RunId) -> Result<Vec<ContextManifest>, ApiError> {
        self.get_json(self.endpoint(&["runs", run_id.as_str(), "contexts"])?)
            .await
    }

    async fn list_executions(&self, run_id: &RunId) -> Result<Vec<ExecutionJob>, ApiError> {
        self.get_json(self.endpoint(&["runs", run_id.as_str(), "executions"])?)
            .await
    }

    async fn list_approvals(&self, filter: &ApprovalFilter) -> Result<Vec<Approval>, ApiError> {
        let mut url = self.endpoint(&["approvals"])?;
        {
            let mut query = url.query_pairs_mut();
            if let Some(state) = &filter.state {
                query.append_pair("state", state);
            }
            if let Some(run_id) = &filter.run_id {
                query.append_pair("run_id", run_id.as_str());
            }
        }
        self.get_json(url).await
    }

    async fn decide_approval(
        &self,
        approval_id: &ApprovalId,
        request: &DecideApproval,
    ) -> Result<Approval, ApiError> {
        self.body_json(
            Method::POST,
            self.endpoint(&["approvals", approval_id.as_str(), "decision"])?,
            request,
        )
        .await
    }

    async fn list_models(&self) -> Result<Vec<ModelEntry>, ApiError> {
        self.get_json(self.endpoint(&["models"])?).await
    }

    async fn list_model_providers(&self) -> Result<Vec<ModelProvider>, ApiError> {
        self.get_json(self.endpoint(&["model-providers"])?).await
    }

    async fn discover_models(&self, provider: &str) -> Result<Vec<DiscoveredModel>, ApiError> {
        self.get_json(self.endpoint(&["model-providers", provider, "models"])?)
            .await
    }

    async fn register_model(&self, request: &RegisterModel) -> Result<ModelEntry, ApiError> {
        self.body_json(Method::POST, self.endpoint(&["models"])?, request)
            .await
    }

    async fn update_model(
        &self,
        provider: &str,
        model: &str,
        request: &UpdateModel,
    ) -> Result<ModelEntry, ApiError> {
        self.body_json(
            Method::PATCH,
            self.model_endpoint(provider, model, None)?,
            request,
        )
        .await
    }

    async fn remove_model(&self, provider: &str, model: &str) -> Result<RemovedModel, ApiError> {
        let request = self
            .authorize(
                self.client
                    .delete(self.model_endpoint(provider, model, None)?),
            )
            .await?;
        self.decode_json(request).await
    }

    async fn refresh_model(&self, provider: &str, model: &str) -> Result<ModelEntry, ApiError> {
        let request = self
            .authorize(
                self.client
                    .post(self.model_endpoint(provider, model, Some("refresh"))?),
            )
            .await?;
        self.decode_json(request).await
    }

    async fn model_health(&self) -> Result<Vec<JsonObject>, ApiError> {
        self.get_json(self.endpoint(&["models", "health"])?).await
    }

    async fn model_leases(&self) -> Result<JsonObject, ApiError> {
        self.get_json(self.endpoint(&["models", "leases"])?).await
    }

    async fn list_artifacts(
        &self,
        workspace_id: &WorkspaceId,
        run_id: Option<&RunId>,
    ) -> Result<Vec<Artifact>, ApiError> {
        let mut url = self.endpoint(&["workspaces", workspace_id.as_str(), "artifacts"])?;
        if let Some(run_id) = run_id {
            url.query_pairs_mut().append_pair("run_id", run_id.as_str());
        }
        self.get_json(url).await
    }

    async fn create_artifact(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateArtifact,
    ) -> Result<Artifact, ApiError> {
        self.body_json(
            Method::POST,
            self.endpoint(&["workspaces", workspace_id.as_str(), "artifacts"])?,
            request,
        )
        .await
    }

    async fn artifact_state(&self, artifact_id: &ArtifactId) -> Result<ArtifactState, ApiError> {
        self.get_json(self.endpoint(&["artifacts", artifact_id.as_str(), "state"])?)
            .await
    }

    async fn update_artifact_state(
        &self,
        artifact_id: &ArtifactId,
        request: &UpdateArtifactState,
    ) -> Result<ArtifactState, ApiError> {
        self.body_json(
            Method::POST,
            self.endpoint(&["artifacts", artifact_id.as_str(), "state"])?,
            request,
        )
        .await
    }

    async fn commit_artifact_state(
        &self,
        artifact_id: &ArtifactId,
        request: &CommitArtifactState,
    ) -> Result<ArtifactState, ApiError> {
        self.body_json(
            Method::POST,
            self.endpoint(&["artifacts", artifact_id.as_str(), "state", "commit"])?,
            request,
        )
        .await
    }

    async fn download_artifact(&self, artifact_id: &ArtifactId) -> Result<Vec<u8>, ApiError> {
        self.get_binary(self.endpoint(&["artifacts", artifact_id.as_str(), "download"])?)
            .await
    }

    async fn preview_artifact(&self, artifact_id: &ArtifactId) -> Result<Vec<u8>, ApiError> {
        self.get_binary(self.endpoint(&["artifacts", artifact_id.as_str(), "preview"])?)
            .await
    }

    async fn list_knowledge_bases(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<Vec<KnowledgeBase>, ApiError> {
        self.get_json(self.endpoint(&["workspaces", workspace_id.as_str(), "knowledge-bases"])?)
            .await
    }

    async fn create_knowledge_base(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateKnowledgeBase,
    ) -> Result<KnowledgeBase, ApiError> {
        self.body_json(
            Method::POST,
            self.endpoint(&["workspaces", workspace_id.as_str(), "knowledge-bases"])?,
            request,
        )
        .await
    }

    async fn update_knowledge_base(
        &self,
        knowledge_base_id: &KnowledgeBaseId,
        request: &UpdateKnowledgeBase,
    ) -> Result<KnowledgeBase, ApiError> {
        self.body_json(
            Method::PATCH,
            self.endpoint(&["knowledge-bases", knowledge_base_id.as_str()])?,
            request,
        )
        .await
    }

    async fn list_schedules(
        &self,
        workspace_id: &WorkspaceId,
        include_archived: bool,
    ) -> Result<Vec<Schedule>, ApiError> {
        let mut url = self.endpoint(&["workspaces", workspace_id.as_str(), "schedules"])?;
        url.query_pairs_mut().append_pair(
            "include_archived",
            if include_archived { "true" } else { "false" },
        );
        self.get_json(url).await
    }

    async fn create_schedule(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateSchedule,
    ) -> Result<Schedule, ApiError> {
        self.body_json(
            Method::POST,
            self.endpoint(&["workspaces", workspace_id.as_str(), "schedules"])?,
            request,
        )
        .await
    }

    async fn update_schedule(
        &self,
        schedule_id: &ScheduleId,
        request: &UpdateSchedule,
    ) -> Result<Schedule, ApiError> {
        self.body_json(
            Method::PATCH,
            self.endpoint(&["schedules", schedule_id.as_str()])?,
            request,
        )
        .await
    }

    async fn archive_schedule(&self, schedule_id: &ScheduleId) -> Result<Schedule, ApiError> {
        let request = self
            .authorize(
                self.client
                    .delete(self.endpoint(&["schedules", schedule_id.as_str()])?),
            )
            .await?;
        self.decode_json(request).await
    }

    async fn set_schedule_enabled(
        &self,
        schedule_id: &ScheduleId,
        enabled: bool,
    ) -> Result<Schedule, ApiError> {
        let operation = if enabled { "enable" } else { "disable" };
        let request = self
            .authorize(self.client.post(self.endpoint(&[
                "schedules",
                schedule_id.as_str(),
                operation,
            ])?))
            .await?;
        self.decode_json(request).await
    }

    async fn run_schedule_now(&self, schedule_id: &ScheduleId) -> Result<Run, ApiError> {
        let request = self
            .authorize(self.client.post(self.endpoint(&[
                "schedules",
                schedule_id.as_str(),
                "run-now",
            ])?))
            .await?;
        self.decode_json(request).await
    }

    async fn list_tools(&self) -> Result<Vec<ToolManifest>, ApiError> {
        self.get_json(self.endpoint(&["tools"])?).await
    }

    async fn update_tool(
        &self,
        tool_name: &str,
        request: &UpdateTool,
    ) -> Result<ToolManifest, ApiError> {
        self.body_json(
            Method::PATCH,
            self.endpoint(&["tools", tool_name])?,
            request,
        )
        .await
    }

    async fn list_files(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<Vec<FileEntry>, ApiError> {
        let mut url = self.endpoint(&["workspaces", workspace_id.as_str(), "files"])?;
        url.query_pairs_mut().append_pair("path", path);
        self.get_json(url).await
    }

    async fn read_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<FileContents, ApiError> {
        let mut url = self.endpoint(&["workspaces", workspace_id.as_str(), "file"])?;
        url.query_pairs_mut().append_pair("path", path);
        self.get_json(url).await
    }

    async fn write_file(
        &self,
        workspace_id: &WorkspaceId,
        request: &WriteFile,
    ) -> Result<FileEntry, ApiError> {
        self.body_json(
            Method::PUT,
            self.endpoint(&["workspaces", workspace_id.as_str(), "file"])?,
            request,
        )
        .await
    }

    async fn delete_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<DeleteFileReceipt, ApiError> {
        let mut url = self.endpoint(&["workspaces", workspace_id.as_str(), "file"])?;
        url.query_pairs_mut().append_pair("path", path);
        let request = self.authorize(self.client.delete(url)).await?;
        self.decode_json(request).await
    }

    async fn upload_file(
        &self,
        workspace_id: &WorkspaceId,
        filename: &str,
        target_dir: &str,
        overwrite: bool,
        media_type: &str,
        content: Vec<u8>,
    ) -> Result<FileEntry, ApiError> {
        if content.len() > MAX_UPLOAD_BYTES {
            return Err(ApiError::RequestTooLarge {
                limit: MAX_UPLOAD_BYTES,
            });
        }
        let content_type = HeaderValue::from_str(media_type)
            .map_err(|_| ApiError::Protocol("invalid upload media type".to_owned()))?;
        let mut url = self.endpoint(&["workspaces", workspace_id.as_str(), "files", "upload"])?;
        url.query_pairs_mut()
            .append_pair("filename", filename)
            .append_pair("target_dir", target_dir)
            .append_pair("overwrite", if overwrite { "true" } else { "false" });
        let request = self
            .authorize(
                self.client
                    .post(url)
                    .header(CONTENT_TYPE, content_type)
                    .body(content),
            )
            .await?;
        self.decode_json(request).await
    }

    async fn download_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<Vec<u8>, ApiError> {
        let mut url = self.endpoint(&["workspaces", workspace_id.as_str(), "files", "download"])?;
        url.query_pairs_mut().append_pair("path", path);
        self.get_binary(url).await
    }

    async fn download_workspace_archive(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<Vec<u8>, ApiError> {
        self.get_binary(self.endpoint(&["workspaces", workspace_id.as_str(), "archive"])?)
            .await
    }
}

fn is_event_stream_content_type(content_type: &str) -> bool {
    content_type
        .split(';')
        .next()
        .is_some_and(|essence| essence.trim().eq_ignore_ascii_case("text/event-stream"))
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;
    use std::time::Duration;

    use crate::auth::{BearerCredential, NoCredential, StaticCredentialProvider};

    use super::*;

    #[test]
    fn path_segments_are_encoded_and_base_prefix_is_preserved() {
        let api = ReqwestPuntyApi::new(
            "http://127.0.0.1:8000/prefix",
            reqwest::Client::new(),
            Arc::new(NoCredential),
        )
        .expect("valid base URL");
        let url = api
            .endpoint(&["runs", "run with/slash", "events"])
            .expect("valid endpoint");
        assert_eq!(
            url.as_str(),
            "http://127.0.0.1:8000/prefix/api/v1/runs/run%20with%2Fslash/events"
        );
        assert_eq!(
            api.model_endpoint("ollama-cloud", "library/qwen3:32b", Some("refresh"))
                .expect("valid model endpoint")
                .as_str(),
            "http://127.0.0.1:8000/prefix/api/v1/models/ollama-cloud/library/qwen3:32b/refresh"
        );
    }

    #[test]
    fn base_url_credentials_are_rejected() {
        let result = ReqwestPuntyApi::new(
            "http://operator:secret@127.0.0.1:8000",
            reqwest::Client::new(),
            Arc::new(NoCredential),
        );
        assert!(matches!(result, Err(ApiError::InvalidBaseUrl(_))));
    }

    #[test]
    fn event_stream_content_type_requires_an_exact_media_type() {
        assert!(is_event_stream_content_type("text/event-stream"));
        assert!(is_event_stream_content_type(
            "Text/Event-Stream; charset=utf-8"
        ));
        assert!(!is_event_stream_content_type("text/event-streamish"));
        assert!(!is_event_stream_content_type("application/json"));
    }

    #[test]
    fn zero_rest_request_timeout_is_rejected() {
        let api = ReqwestPuntyApi::new(
            "http://127.0.0.1:8000",
            reqwest::Client::new(),
            Arc::new(NoCredential),
        )
        .expect("valid base URL");
        assert!(matches!(
            api.with_rest_request_timeout(Duration::ZERO),
            Err(ApiError::Protocol(_))
        ));
    }

    #[tokio::test]
    async fn authorization_header_and_api_debug_remain_redacted() {
        let secret = "sensitive-operator-token-that-must-never-print";
        let credentials = Arc::new(StaticCredentialProvider::new(
            BearerCredential::new(secret).expect("valid bearer credential"),
        ));
        let api =
            ReqwestPuntyApi::new("http://127.0.0.1:8000", reqwest::Client::new(), credentials)
                .expect("valid client");
        let request = api
            .authorize(api.client.get(api.endpoint(&["health"]).expect("endpoint")))
            .await
            .expect("authorization")
            .build()
            .expect("request");
        let authorization = request
            .headers()
            .get(reqwest::header::AUTHORIZATION)
            .expect("bearer header");

        assert!(authorization.is_sensitive());
        assert!(!format!("{request:?}").contains(secret));
        assert!(!format!("{api:?}").contains(secret));
    }

    #[tokio::test]
    async fn ordinary_rest_requests_are_bounded_but_sse_is_not() {
        let secret = "another-sensitive-operator-token-never-to-print";
        let api = ReqwestPuntyApi::new(
            "http://127.0.0.1:8000",
            reqwest::Client::new(),
            Arc::new(StaticCredentialProvider::new(
                BearerCredential::new(secret).expect("valid credential"),
            )),
        )
        .expect("valid client")
        .with_rest_request_timeout(Duration::from_millis(25))
        .expect("positive timeout");
        let endpoint = api.endpoint(&["health"]).expect("health endpoint");
        let rest = api
            .authorize(api.client.get(endpoint))
            .await
            .expect("authorization");
        let rest = api
            .bounded_rest_request(rest)
            .build()
            .expect("REST request");
        assert_eq!(rest.timeout(), Some(&Duration::from_millis(25)));

        let run_id = RunId::from("run_00000000000000000000000001");
        let stream_url = api
            .event_stream_endpoint(&run_id, 41, &[EventKind::from("task.started")])
            .expect("stream endpoint");
        assert_eq!(
            stream_url.query(),
            Some("after_sequence=41&kinds=task.started")
        );
        let sse = api
            .authorize(
                api.client
                    .get(stream_url)
                    .header(ACCEPT, "text/event-stream"),
            )
            .await
            .expect("authorization")
            .build()
            .expect("SSE request");
        assert_eq!(sse.timeout(), None);
        assert!(sse.headers().get("Last-Event-ID").is_none());
        assert!(!format!("{rest:?}{sse:?}{api:?}").contains(secret));
    }

    #[test]
    fn git_diff_query_is_bounded_and_url_encoded() {
        let api = ReqwestPuntyApi::new(
            "http://127.0.0.1:8000",
            reqwest::Client::new(),
            Arc::new(NoCredential),
        )
        .expect("valid base URL");
        let workspace_id = WorkspaceId::from("ws_00000000000000000000000001");
        let query = WorkspaceGitDiffQuery {
            staged: true,
            path: Some("folder/a file?.rs".to_owned()),
            context_lines: 12,
        };
        assert_eq!(
            api.workspace_git_diff_endpoint(&workspace_id, &query)
                .expect("valid query")
                .as_str(),
            "http://127.0.0.1:8000/api/v1/workspaces/ws_00000000000000000000000001/git/diff?staged=true&context_lines=12&path=folder%2Fa+file%3F.rs"
        );

        let invalid = WorkspaceGitDiffQuery {
            context_lines: 21,
            ..WorkspaceGitDiffQuery::default()
        };
        assert!(matches!(
            api.workspace_git_diff_endpoint(&workspace_id, &invalid),
            Err(ApiError::Protocol(_))
        ));
    }
}
