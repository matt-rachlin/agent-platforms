"""Reviewed starter configurations for common tool connections.

Presets are configuration scaffolds, not credentials and not claims that an account is
ready.  The operator still chooses scopes, supplies encrypted secrets, reviews routes,
and runs a health test.  They exist to make common providers usable without asking an
operator to invent the route-table format from scratch.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from punty.tools.external_catalog import connection_scope_defaults


def _route(
    method: str,
    path: str,
    *,
    query_map: dict[str, str] | None = None,
    body_map: dict[str, str] | None = None,
    query_arguments: list[str] | None = None,
    body_arguments: list[str] | None = None,
    resource_id_field: str | None = None,
    read_only_post: bool = False,
    destructive_post: bool = False,
    destructive_write: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {"method": method, "path": path}
    if query_map:
        result["query_map"] = query_map
    if body_map:
        result["body_map"] = body_map
    if query_arguments:
        result["query_arguments"] = query_arguments
    if body_arguments:
        result["body_arguments"] = body_arguments
    if resource_id_field:
        result["resource_id_field"] = resource_id_field
    if read_only_post:
        result["read_only_post"] = True
    if destructive_post:
        result["destructive_post"] = True
    if destructive_write:
        result["destructive_write"] = True
    return result


def _preset(
    preset_id: str,
    name: str,
    provider: str,
    description: str,
    *,
    base_url: str | None,
    allowed_hosts: list[str],
    allowed_ports: list[int] | None = None,
    secret_names: list[str],
    capabilities: list[str],
    routes: dict[str, Any] | None = None,
    auth: dict[str, Any] | None = None,
    transport: str = "http",
    authorities: list[str] | None = None,
    scopes: list[str] | None = None,
    allow_private_network: bool = False,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    connection_config = dict(config or {})
    if auth:
        connection_config["auth"] = auth
    connection_config["routes"] = routes or {}
    return {
        "id": preset_id,
        "name": name,
        "provider": provider,
        "description": description,
        "transport": transport,
        "base_url": base_url,
        "allowed_hosts": allowed_hosts,
        "allowed_ports": allowed_ports or [443],
        "allow_private_network": allow_private_network,
        "authorities": authorities or ["read"],
        "scopes": (
            scopes
            if scopes is not None
            else connection_scope_defaults(provider, capabilities, routes)
        ),
        "secret_names": secret_names,
        "capabilities": capabilities,
        "config": connection_config,
    }


_PRESETS: list[dict[str, Any]] = [
    _preset(
        "generic-rest",
        "Generic allowlisted REST API",
        "generic-http",
        "A JSON REST API with an operator-owned base URL, host allowlist and reviewed per-tool routes.",
        base_url="https://api.example.com",
        allowed_hosts=["api.example.com"],
        secret_names=["API_TOKEN"],
        authorities=["read", "write", "delete"],
        capabilities=[
            "api.read",
            "api.write",
            "service.health",
            "notification.send",
            "webhook.manage",
            "workflow.trigger",
        ],
        auth={"kind": "bearer", "secret": "API_TOKEN"},
    ),
    _preset(
        "searxng",
        "SearXNG web search",
        "searxng",
        "Search through an operator-selected SearXNG instance; the model cannot change the host.",
        base_url="https://search.example.com",
        allowed_hosts=["search.example.com"],
        secret_names=[],
        capabilities=["web.search"],
        routes={
            "web.search": {
                "search": {
                    **_route("GET", "/search", query_map={"query": "q", "limit": "pageno"}),
                    "query": {"format": "json"},
                }
            }
        },
    ),
    _preset(
        "browser-service",
        "Isolated browser service",
        "chromium",
        "A reviewed browser automation gateway. Configure its exact inspect/action routes before enabling writes.",
        base_url="https://browser.example.com",
        allowed_hosts=["browser.example.com"],
        secret_names=["BROWSER_TOKEN"],
        authorities=["read", "write"],
        capabilities=[
            "browser.inspect",
            "browser.act",
            "browser.download",
            "web.fetch",
            "evidence.capture",
        ],
        auth={"kind": "bearer", "secret": "BROWSER_TOKEN"},
    ),
    _preset(
        "google-workspace",
        "Google Workspace",
        "google-workspace",
        "Gmail, Drive, Calendar, People, Tasks and Forms using a scoped OAuth access token.",
        base_url="https://www.googleapis.com",
        allowed_hosts=["www.googleapis.com"],
        secret_names=["ACCESS_TOKEN"],
        authorities=["read", "write", "delete"],
        capabilities=[
            "cloud_files.read",
            "cloud_files.manage",
            "cloud_files.delete",
            "mail.read",
            "mail.manage",
            "mail.delete",
            "calendar.read",
            "calendar.manage",
            "calendar.delete",
            "contacts.read",
            "contacts.manage",
            "contacts.delete",
            "personal_tasks.read",
            "personal_tasks.manage",
            "personal_tasks.delete",
            "forms.read",
            "forms.manage",
            "forms.delete",
        ],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
        routes={
            "cloud_files.read": {
                "search": _route(
                    "GET",
                    "/drive/v3/files",
                    query_map={"query": "q", "limit": "pageSize", "cursor": "pageToken"},
                ),
                "metadata": _route("GET", "/drive/v3/files/{resource_id}"),
                "versions": _route(
                    "GET",
                    "/drive/v3/files/{resource_id}/revisions",
                    query_map={"limit": "pageSize", "cursor": "pageToken"},
                ),
            },
            "cloud_files.manage": {
                "rename": _route(
                    "PATCH",
                    "/drive/v3/files/{resource_id}",
                    body_map={"fields.name": "name"},
                    resource_id_field="id",
                ),
                "move": _route(
                    "PATCH",
                    "/drive/v3/files/{resource_id}",
                    query_map={
                        "fields.add_parents": "addParents",
                        "fields.remove_parents": "removeParents",
                    },
                    resource_id_field="id",
                ),
                "copy": _route(
                    "POST",
                    "/drive/v3/files/{resource_id}/copy",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "cloud_files.delete": {"delete": _route("DELETE", "/drive/v3/files/{resource_id}")},
            "mail.read": {
                "search": _route(
                    "GET",
                    "/gmail/v1/users/me/messages",
                    query_map={"query": "q", "limit": "maxResults", "cursor": "pageToken"},
                ),
                "message": _route("GET", "/gmail/v1/users/me/messages/{resource_id}"),
                "thread": _route("GET", "/gmail/v1/users/me/threads/{resource_id}"),
                "labels": _route("GET", "/gmail/v1/users/me/labels"),
            },
            "mail.manage": {
                "draft": _route(
                    "POST",
                    "/gmail/v1/users/me/drafts",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "send": _route(
                    "POST",
                    "/gmail/v1/users/me/messages/send",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "mail.delete": {
                "trash": _route(
                    "POST", "/gmail/v1/users/me/messages/{resource_id}/trash", destructive_post=True
                ),
                "delete_draft": _route("DELETE", "/gmail/v1/users/me/drafts/{resource_id}"),
            },
            "calendar.read": {
                "calendars": _route(
                    "GET",
                    "/calendar/v3/users/me/calendarList",
                    query_map={"limit": "maxResults", "cursor": "pageToken"},
                ),
                "events": _route(
                    "GET",
                    "/calendar/v3/calendars/{parent_id}/events",
                    query_map={"query": "q", "limit": "maxResults", "cursor": "pageToken"},
                ),
            },
            "calendar.manage": {
                "create": _route(
                    "POST",
                    "/calendar/v3/calendars/{parent_id}/events",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "update": _route(
                    "PATCH",
                    "/calendar/v3/calendars/{parent_id}/events/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "reschedule": _route(
                    "PATCH",
                    "/calendar/v3/calendars/{parent_id}/events/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "calendar.delete": {
                "delete": _route(
                    "DELETE", "/calendar/v3/calendars/{parent_id}/events/{resource_id}"
                ),
                "cancel": _route(
                    "DELETE", "/calendar/v3/calendars/{parent_id}/events/{resource_id}"
                ),
            },
            "personal_tasks.read": {
                "lists": _route(
                    "GET",
                    "/tasks/v1/users/@me/lists",
                    query_map={"limit": "maxResults", "cursor": "pageToken"},
                ),
                "tasks": _route(
                    "GET",
                    "/tasks/v1/lists/{parent_id}/tasks",
                    query_map={"limit": "maxResults", "cursor": "pageToken"},
                ),
                "task": _route("GET", "/tasks/v1/lists/{parent_id}/tasks/{resource_id}"),
            },
            "personal_tasks.manage": {
                "create": _route(
                    "POST",
                    "/tasks/v1/lists/{parent_id}/tasks",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "update": _route(
                    "PATCH",
                    "/tasks/v1/lists/{parent_id}/tasks/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "complete": _route(
                    "PATCH",
                    "/tasks/v1/lists/{parent_id}/tasks/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "personal_tasks.delete": {
                "delete": _route("DELETE", "/tasks/v1/lists/{parent_id}/tasks/{resource_id}")
            },
            "forms.read": {
                "form": _route("GET", "/forms/v1/forms/{resource_id}"),
                "responses": _route(
                    "GET",
                    "/forms/v1/forms/{resource_id}/responses",
                    query_map={"limit": "pageSize", "cursor": "pageToken"},
                ),
            },
            "forms.manage": {
                "create": _route(
                    "POST", "/forms/v1/forms", body_arguments=["fields"], resource_id_field="formId"
                ),
                "update": _route(
                    "POST",
                    "/forms/v1/forms/{resource_id}:batchUpdate",
                    body_arguments=["fields"],
                    resource_id_field="formId",
                ),
            },
            "forms.delete": {
                "delete_response": _route(
                    "DELETE", "/forms/v1/forms/{parent_id}/responses/{resource_id}"
                )
            },
        },
    ),
    _preset(
        "microsoft-graph",
        "Microsoft 365 / Graph",
        "microsoft-graph",
        "Outlook mail/calendar/contacts, OneDrive, Teams and To Do through Microsoft Graph.",
        base_url="https://graph.microsoft.com",
        allowed_hosts=["graph.microsoft.com"],
        secret_names=["ACCESS_TOKEN"],
        authorities=["read", "write", "delete"],
        capabilities=[
            "cloud_files.read",
            "cloud_files.manage",
            "cloud_files.delete",
            "mail.read",
            "mail.manage",
            "mail.delete",
            "calendar.read",
            "calendar.manage",
            "calendar.delete",
            "contacts.read",
            "contacts.manage",
            "contacts.delete",
            "communications.read",
            "communications.manage",
            "personal_tasks.read",
            "personal_tasks.manage",
            "personal_tasks.delete",
            "meeting.read",
        ],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
        routes={
            "cloud_files.read": {
                "search": _route(
                    "GET", "/v1.0/me/drive/root/search(q='{query}')", query_map={"limit": "$top"}
                ),
                "metadata": _route("GET", "/v1.0/me/drive/items/{resource_id}"),
                "versions": _route("GET", "/v1.0/me/drive/items/{resource_id}/versions"),
            },
            "cloud_files.manage": {
                "rename": _route(
                    "PATCH",
                    "/v1.0/me/drive/items/{resource_id}",
                    body_map={"fields.name": "name"},
                    resource_id_field="id",
                ),
                "move": _route(
                    "PATCH",
                    "/v1.0/me/drive/items/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "copy": _route(
                    "POST", "/v1.0/me/drive/items/{resource_id}/copy", body_arguments=["fields"]
                ),
            },
            "cloud_files.delete": {
                "delete": _route("DELETE", "/v1.0/me/drive/items/{resource_id}")
            },
            "mail.read": {
                "search": _route(
                    "GET",
                    "/v1.0/me/messages",
                    query_map={"query": "$search", "limit": "$top", "cursor": "$skiptoken"},
                ),
                "message": _route("GET", "/v1.0/me/messages/{resource_id}"),
                "attachments": _route("GET", "/v1.0/me/messages/{resource_id}/attachments"),
            },
            "mail.manage": {
                "draft": _route(
                    "POST", "/v1.0/me/messages", body_arguments=["fields"], resource_id_field="id"
                ),
                "send": _route("POST", "/v1.0/me/sendMail", body_arguments=["fields"]),
                "reply_draft": _route(
                    "POST",
                    "/v1.0/me/messages/{resource_id}/createReply",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "mail.delete": {
                "trash": _route(
                    "POST",
                    "/v1.0/me/messages/{resource_id}/move",
                    body_arguments=["fields"],
                    destructive_post=True,
                ),
                "delete_draft": _route("DELETE", "/v1.0/me/messages/{resource_id}"),
            },
            "calendar.read": {
                "calendars": _route("GET", "/v1.0/me/calendars"),
                "events": _route(
                    "GET", "/v1.0/me/events", query_map={"limit": "$top", "query": "$search"}
                ),
                "freebusy": _route(
                    "POST",
                    "/v1.0/me/calendar/getSchedule",
                    body_arguments=["fields"],
                    read_only_post=True,
                ),
            },
            "calendar.manage": {
                "create": _route(
                    "POST", "/v1.0/me/events", body_arguments=["fields"], resource_id_field="id"
                ),
                "update": _route(
                    "PATCH",
                    "/v1.0/me/events/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "reschedule": _route(
                    "PATCH",
                    "/v1.0/me/events/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "calendar.delete": {
                "delete": _route("DELETE", "/v1.0/me/events/{resource_id}"),
                "cancel": _route(
                    "POST",
                    "/v1.0/me/events/{resource_id}/cancel",
                    body_arguments=["fields"],
                    destructive_post=True,
                ),
            },
            "contacts.read": {
                "search": _route(
                    "GET", "/v1.0/me/contacts", query_map={"query": "$search", "limit": "$top"}
                ),
                "get": _route("GET", "/v1.0/me/contacts/{resource_id}"),
            },
            "contacts.manage": {
                "create": _route(
                    "POST", "/v1.0/me/contacts", body_arguments=["fields"], resource_id_field="id"
                ),
                "update": _route(
                    "PATCH",
                    "/v1.0/me/contacts/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "contacts.delete": {"delete": _route("DELETE", "/v1.0/me/contacts/{resource_id}")},
            "personal_tasks.read": {
                "lists": _route("GET", "/v1.0/me/todo/lists"),
                "tasks": _route("GET", "/v1.0/me/todo/lists/{parent_id}/tasks"),
                "task": _route("GET", "/v1.0/me/todo/lists/{parent_id}/tasks/{resource_id}"),
            },
            "personal_tasks.manage": {
                "create": _route(
                    "POST",
                    "/v1.0/me/todo/lists/{parent_id}/tasks",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "update": _route(
                    "PATCH",
                    "/v1.0/me/todo/lists/{parent_id}/tasks/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "complete": _route(
                    "PATCH",
                    "/v1.0/me/todo/lists/{parent_id}/tasks/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "personal_tasks.delete": {
                "delete": _route("DELETE", "/v1.0/me/todo/lists/{parent_id}/tasks/{resource_id}")
            },
        },
    ),
    _preset(
        "slack",
        "Slack",
        "slack",
        "Search conversations and post approved messages through a scoped Slack bot token.",
        base_url="https://slack.com",
        allowed_hosts=["slack.com"],
        secret_names=["BOT_TOKEN"],
        authorities=["read", "write", "delete"],
        capabilities=[
            "communications.read",
            "communications.manage",
            "communications.delete",
            "notification.send",
        ],
        auth={"kind": "bearer", "secret": "BOT_TOKEN"},
        routes={
            "communications.read": {
                "channels": _route(
                    "GET",
                    "/api/conversations.list",
                    query_map={"limit": "limit", "cursor": "cursor"},
                ),
                "search": _route(
                    "GET", "/api/search.messages", query_map={"query": "query", "limit": "count"}
                ),
                "messages": _route(
                    "GET",
                    "/api/conversations.history",
                    query_map={"parent_id": "channel", "limit": "limit", "cursor": "cursor"},
                ),
                "thread": _route(
                    "GET",
                    "/api/conversations.replies",
                    query_map={
                        "parent_id": "channel",
                        "resource_id": "ts",
                        "limit": "limit",
                        "cursor": "cursor",
                    },
                ),
            },
            "communications.manage": {
                "post": _route(
                    "POST",
                    "/api/chat.postMessage",
                    body_arguments=["fields"],
                    resource_id_field="ts",
                ),
                "reply": _route(
                    "POST",
                    "/api/chat.postMessage",
                    body_arguments=["fields"],
                    resource_id_field="ts",
                ),
                "react": _route("POST", "/api/reactions.add", body_arguments=["fields"]),
                "schedule": _route(
                    "POST",
                    "/api/chat.scheduleMessage",
                    body_arguments=["fields"],
                    resource_id_field="scheduled_message_id",
                ),
            },
            "communications.delete": {
                "delete": _route(
                    "POST", "/api/chat.delete", body_arguments=["fields"], destructive_post=True
                )
            },
            "notification.send": {
                "send": _route(
                    "POST",
                    "/api/chat.postMessage",
                    body_arguments=["fields"],
                    resource_id_field="ts",
                )
            },
        },
    ),
    _preset(
        "notion",
        "Notion",
        "notion",
        "Search and manage approved pages and databases using a Notion integration token.",
        base_url="https://api.notion.com",
        allowed_hosts=["api.notion.com"],
        secret_names=["INTEGRATION_TOKEN"],
        authorities=["read", "write", "delete"],
        capabilities=[
            "knowledge.read",
            "knowledge.manage",
            "knowledge.delete",
            "notes.read",
            "notes.manage",
            "notes.delete",
        ],
        auth={"kind": "bearer", "secret": "INTEGRATION_TOKEN"},
        config={"headers": {"Notion-Version": "2022-06-28"}},
        routes={
            "knowledge.read": {
                "search": _route(
                    "POST", "/v1/search", body_map={"query": "query"}, read_only_post=True
                ),
                "page": _route("GET", "/v1/pages/{resource_id}"),
                "database": _route(
                    "POST",
                    "/v1/databases/{resource_id}/query",
                    body_arguments=["filters"],
                    read_only_post=True,
                ),
            },
            "knowledge.manage": {
                "create": _route(
                    "POST", "/v1/pages", body_arguments=["fields"], resource_id_field="id"
                ),
                "update": _route(
                    "PATCH",
                    "/v1/pages/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "properties": _route(
                    "PATCH",
                    "/v1/pages/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "knowledge.delete": {
                "archive": _route(
                    "PATCH",
                    "/v1/pages/{resource_id}",
                    body_arguments=["fields"],
                    destructive_write=True,
                ),
                "delete": _route(
                    "PATCH",
                    "/v1/pages/{resource_id}",
                    body_arguments=["fields"],
                    destructive_write=True,
                ),
            },
            "notes.read": {
                "search": _route(
                    "POST", "/v1/search", body_map={"query": "query"}, read_only_post=True
                ),
                "note": _route("GET", "/v1/pages/{resource_id}"),
            },
            "notes.manage": {
                "create": _route(
                    "POST", "/v1/pages", body_arguments=["fields"], resource_id_field="id"
                ),
                "update": _route(
                    "PATCH",
                    "/v1/pages/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "archive": _route("PATCH", "/v1/pages/{resource_id}", body_arguments=["fields"]),
            },
        },
    ),
    _preset(
        "github",
        "GitHub",
        "github",
        "Repositories, issues, pull requests, reviews, releases, workflows and deployment state.",
        base_url="https://api.github.com",
        allowed_hosts=["api.github.com"],
        secret_names=["ACCESS_TOKEN"],
        authorities=["read", "write"],
        capabilities=[
            "repo.read",
            "repo.manage",
            "project_tracker.read",
            "project_tracker.manage",
            "deploy.inspect",
            "deploy.plan",
            "deploy.apply",
            "workflow.trigger",
            "webhook.manage",
        ],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
        config={
            "headers": {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            }
        },
        routes={
            "repo.read": {
                "repositories": _route(
                    "GET", "/user/repos", query_map={"limit": "per_page", "cursor": "page"}
                ),
                "issues": _route(
                    "GET",
                    "/repos/{fields.owner}/{fields.repo}/issues",
                    query_map={"query": "state", "limit": "per_page", "cursor": "page"},
                ),
                "pull_requests": _route(
                    "GET",
                    "/repos/{fields.owner}/{fields.repo}/pulls",
                    query_map={"query": "state", "limit": "per_page", "cursor": "page"},
                ),
                "reviews": _route(
                    "GET", "/repos/{fields.owner}/{fields.repo}/pulls/{resource_id}/reviews"
                ),
                "releases": _route(
                    "GET",
                    "/repos/{fields.owner}/{fields.repo}/releases",
                    query_map={"limit": "per_page", "cursor": "page"},
                ),
                "workflows": _route(
                    "GET",
                    "/repos/{fields.owner}/{fields.repo}/actions/runs",
                    query_map={"limit": "per_page", "cursor": "page"},
                ),
            },
            "repo.manage": {
                "issue": _route(
                    "POST",
                    "/repos/{fields.owner}/{fields.repo}/issues",
                    body_map={
                        "fields.title": "title",
                        "fields.body": "body",
                        "fields.labels": "labels",
                    },
                    resource_id_field="id",
                ),
                "comment": _route(
                    "POST",
                    "/repos/{fields.owner}/{fields.repo}/issues/{resource_id}/comments",
                    body_map={"content": "body"},
                    resource_id_field="id",
                ),
                "review": _route(
                    "POST",
                    "/repos/{fields.owner}/{fields.repo}/pulls/{resource_id}/reviews",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "pull_request": _route(
                    "POST",
                    "/repos/{fields.owner}/{fields.repo}/pulls",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "release_draft": _route(
                    "POST",
                    "/repos/{fields.owner}/{fields.repo}/releases",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "project_tracker.read": {
                "search": _route(
                    "GET",
                    "/search/issues",
                    query_map={"query": "q", "limit": "per_page", "cursor": "page"},
                ),
                "issue": _route("GET", "/repos/{fields.owner}/{fields.repo}/issues/{resource_id}"),
                "comments": _route(
                    "GET", "/repos/{fields.owner}/{fields.repo}/issues/{resource_id}/comments"
                ),
                "milestones": _route("GET", "/repos/{fields.owner}/{fields.repo}/milestones"),
            },
            "project_tracker.manage": {
                "create": _route(
                    "POST",
                    "/repos/{fields.owner}/{fields.repo}/issues",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "update": _route(
                    "PATCH",
                    "/repos/{fields.owner}/{fields.repo}/issues/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "comment": _route(
                    "POST",
                    "/repos/{fields.owner}/{fields.repo}/issues/{resource_id}/comments",
                    body_map={"content": "body"},
                    resource_id_field="id",
                ),
            },
            "workflow.trigger": {
                "trigger": _route(
                    "POST",
                    "/repos/{fields.owner}/{fields.repo}/actions/workflows/{resource_id}/dispatches",
                    body_arguments=["fields"],
                )
            },
        },
    ),
    _preset(
        "linear",
        "Linear",
        "linear",
        "Read and manage Linear projects and issues through reviewed GraphQL documents.",
        base_url="https://api.linear.app",
        allowed_hosts=["api.linear.app"],
        secret_names=["API_KEY"],
        authorities=["read", "write"],
        capabilities=["project_tracker.read", "project_tracker.manage", "webhook.manage"],
        auth={"kind": "bearer", "secret": "API_KEY"},
        routes={},
    ),
    _preset(
        "hubspot",
        "HubSpot CRM",
        "hubspot",
        "Contacts, companies, deals, activities and pipelines with scoped private-app access.",
        base_url="https://api.hubapi.com",
        allowed_hosts=["api.hubapi.com"],
        secret_names=["ACCESS_TOKEN"],
        authorities=["read", "write", "delete"],
        capabilities=["crm.read", "crm.manage", "crm.delete", "webhook.manage"],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
        routes={
            "crm.read": {
                "search": _route(
                    "POST",
                    "/crm/v3/objects/{fields.object_type}/search",
                    body_arguments=["fields"],
                    read_only_post=True,
                ),
                "contact": _route("GET", "/crm/v3/objects/contacts/{resource_id}"),
                "company": _route("GET", "/crm/v3/objects/companies/{resource_id}"),
                "deal": _route("GET", "/crm/v3/objects/deals/{resource_id}"),
                "pipeline": _route("GET", "/crm/v3/pipelines/{fields.object_type}"),
            },
            "crm.manage": {
                "create": _route(
                    "POST",
                    "/crm/v3/objects/{fields.object_type}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "update": _route(
                    "PATCH",
                    "/crm/v3/objects/{fields.object_type}/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "upsert": _route(
                    "POST",
                    "/crm/v3/objects/{fields.object_type}/batch/upsert",
                    body_arguments=["fields"],
                ),
            },
            "crm.delete": {
                "delete": _route("DELETE", "/crm/v3/objects/{fields.object_type}/{resource_id}")
            },
        },
    ),
    _preset(
        "jira-cloud",
        "Jira Cloud",
        "jira",
        "Search, create, update, comment on and transition Jira issues.",
        base_url="https://your-domain.atlassian.net",
        allowed_hosts=["your-domain.atlassian.net"],
        secret_names=["API_TOKEN"],
        authorities=["read", "write", "delete"],
        capabilities=["project_tracker.read", "project_tracker.manage", "project_tracker.delete"],
        auth={"kind": "basic", "secret": "API_TOKEN", "username": "operator@example.com"},
        routes={
            "project_tracker.read": {
                "search": _route(
                    "GET",
                    "/rest/api/3/search/jql",
                    query_map={"query": "jql", "limit": "maxResults", "cursor": "nextPageToken"},
                ),
                "issue": _route("GET", "/rest/api/3/issue/{resource_id}"),
                "comments": _route("GET", "/rest/api/3/issue/{resource_id}/comment"),
                "projects": _route(
                    "GET", "/rest/api/3/project/search", query_map={"limit": "maxResults"}
                ),
            },
            "project_tracker.manage": {
                "create": _route(
                    "POST", "/rest/api/3/issue", body_arguments=["fields"], resource_id_field="id"
                ),
                "update": _route(
                    "PUT", "/rest/api/3/issue/{resource_id}", body_arguments=["fields"]
                ),
                "comment": _route(
                    "POST",
                    "/rest/api/3/issue/{resource_id}/comment",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "transition": _route(
                    "POST", "/rest/api/3/issue/{resource_id}/transitions", body_arguments=["fields"]
                ),
            },
            "project_tracker.delete": {
                "delete": _route("DELETE", "/rest/api/3/issue/{resource_id}")
            },
        },
    ),
    _preset(
        "postgresql",
        "PostgreSQL",
        "postgresql",
        "A scoped database role used for bounded schema inspection and parameterized SQL.",
        transport="native",
        base_url=None,
        allowed_hosts=["127.0.0.1"],
        allowed_ports=[5432],
        allow_private_network=True,
        secret_names=["DATABASE_URL"],
        authorities=["read", "write", "delete"],
        capabilities=["database.inspect", "database.query", "database.mutate", "database.delete"],
        config={"dsn_secret": "DATABASE_URL"},
    ),
    _preset(
        "prometheus",
        "Prometheus",
        "prometheus",
        "Read health and bounded instant/range metrics from a selected Prometheus server.",
        base_url="https://prometheus.example.com",
        allowed_hosts=["prometheus.example.com"],
        secret_names=["ACCESS_TOKEN"],
        capabilities=["service.health", "metrics.query"],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
        routes={
            "service.health": {
                "health": _route("GET", "/-/healthy"),
                "version": _route("GET", "/api/v1/status/buildinfo"),
            },
            "metrics.query": {
                "instant": _route(
                    "GET", "/api/v1/query", query_map={"query": "query", "fields.time": "time"}
                ),
                "range": _route(
                    "GET",
                    "/api/v1/query_range",
                    query_map={
                        "query": "query",
                        "fields.start": "start",
                        "fields.end": "end",
                        "fields.step": "step",
                    },
                ),
            },
        },
    ),
    _preset(
        "grafana-loki",
        "Grafana Loki",
        "loki",
        "Search bounded service logs through a selected Loki endpoint.",
        base_url="https://loki.example.com",
        allowed_hosts=["loki.example.com"],
        secret_names=["ACCESS_TOKEN"],
        capabilities=["service.health", "logs.search"],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
        routes={
            "service.health": {"health": _route("GET", "/ready")},
            "logs.search": {
                "search": _route(
                    "GET",
                    "/loki/api/v1/query_range",
                    query_map={
                        "query": "query",
                        "fields.start": "start",
                        "fields.end": "end",
                        "limit": "limit",
                    },
                ),
                "tail": _route(
                    "GET",
                    "/loki/api/v1/query_range",
                    query_map={"query": "query", "limit": "limit"},
                ),
            },
        },
    ),
    _preset(
        "grafana-tempo",
        "Grafana Tempo",
        "tempo",
        "Search and inspect distributed traces through a selected Tempo endpoint.",
        base_url="https://tempo.example.com",
        allowed_hosts=["tempo.example.com"],
        secret_names=["ACCESS_TOKEN"],
        capabilities=["service.health", "trace.search"],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
        routes={
            "service.health": {"health": _route("GET", "/ready")},
            "trace.search": {
                "search": _route("GET", "/api/search", query_map={"query": "q", "limit": "limit"}),
                "trace": _route("GET", "/api/traces/{resource_id}"),
            },
        },
    ),
    _preset(
        "n8n",
        "n8n workflows",
        "n8n",
        "Trigger only explicitly configured n8n webhook/workflow routes.",
        base_url="https://automation.example.com",
        allowed_hosts=["automation.example.com"],
        secret_names=["API_TOKEN"],
        authorities=["read", "write"],
        capabilities=["workflow.trigger", "service.health"],
        auth={"kind": "api_key", "secret": "API_TOKEN", "header": "X-N8N-API-KEY"},
    ),
    _preset(
        "shopify",
        "Shopify Admin API",
        "shopify",
        "Read and manage products, inventory, orders and fulfillment for one selected shop.",
        base_url="https://your-shop.myshopify.com",
        allowed_hosts=["your-shop.myshopify.com"],
        secret_names=["ACCESS_TOKEN"],
        authorities=["read", "write", "delete"],
        capabilities=["commerce.read", "commerce.manage", "commerce.delete"],
        auth={"kind": "api_key", "secret": "ACCESS_TOKEN", "header": "X-Shopify-Access-Token"},
    ),
    _preset(
        "stripe",
        "Stripe",
        "stripe",
        "Read commerce records and prepare/issue invoices. Provider-specific routes must be reviewed before use.",
        base_url="https://api.stripe.com",
        allowed_hosts=["api.stripe.com"],
        secret_names=["SECRET_KEY"],
        authorities=["read", "write", "delete"],
        capabilities=[
            "commerce.read",
            "commerce.manage",
            "commerce.delete",
            "invoice.prepare",
            "invoice.send",
            "invoice.void",
        ],
        auth={"kind": "bearer", "secret": "SECRET_KEY"},
    ),
    _preset(
        "wordpress",
        "WordPress",
        "wordpress",
        "Read, draft and publish content on one selected WordPress site.",
        base_url="https://site.example.com",
        allowed_hosts=["site.example.com"],
        secret_names=["APPLICATION_PASSWORD"],
        authorities=["read", "write"],
        capabilities=["cms.read", "cms.draft", "cms.publish"],
        auth={"kind": "basic", "secret": "APPLICATION_PASSWORD", "username": "operator"},
        routes={
            "cms.read": {
                "search": _route(
                    "GET",
                    "/wp-json/wp/v2/search",
                    query_map={"query": "search", "limit": "per_page", "cursor": "page"},
                ),
                "entry": _route("GET", "/wp-json/wp/v2/posts/{resource_id}"),
                "media": _route(
                    "GET",
                    "/wp-json/wp/v2/media",
                    query_map={"query": "search", "limit": "per_page", "cursor": "page"},
                ),
            },
            "cms.draft": {
                "create": _route(
                    "POST",
                    "/wp-json/wp/v2/posts",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "update": _route(
                    "POST",
                    "/wp-json/wp/v2/posts/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "schedule": _route(
                    "POST",
                    "/wp-json/wp/v2/posts/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
            "cms.publish": {
                "publish": _route(
                    "POST",
                    "/wp-json/wp/v2/posts/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
                "unpublish": _route(
                    "POST",
                    "/wp-json/wp/v2/posts/{resource_id}",
                    body_arguments=["fields"],
                    resource_id_field="id",
                ),
            },
        },
    ),
    _preset(
        "docusign",
        "DocuSign",
        "docusign",
        "Read envelope status and prepare/send approved signature packets.",
        base_url="https://www.docusign.net",
        allowed_hosts=["www.docusign.net"],
        secret_names=["ACCESS_TOKEN"],
        authorities=["read", "write"],
        capabilities=["esign.status", "esign.prepare", "esign.send"],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
    ),
    _preset(
        "openai-media",
        "OpenAI media APIs",
        "openai",
        "Transcription, image generation/editing and speech synthesis with a scoped API key.",
        base_url="https://api.openai.com",
        allowed_hosts=["api.openai.com"],
        secret_names=["API_KEY"],
        authorities=["read", "write"],
        capabilities=["media.transcribe", "image.create_edit", "speech.synthesize"],
        auth={"kind": "bearer", "secret": "API_KEY"},
    ),
    _preset(
        "amadeus",
        "Amadeus travel search",
        "amadeus",
        "Read-only flight and lodging searches using an operator-managed OAuth access token.",
        base_url="https://test.api.amadeus.com",
        allowed_hosts=["test.api.amadeus.com"],
        secret_names=["ACCESS_TOKEN"],
        capabilities=["travel.search"],
        auth={"kind": "bearer", "secret": "ACCESS_TOKEN"},
    ),
]


def connection_presets() -> list[dict[str, Any]]:
    """Return isolated copies so API consumers cannot mutate process-global defaults."""

    return deepcopy(_PRESETS)


__all__ = ["connection_presets"]
