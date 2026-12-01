"""Provider-neutral manifests for governed external integrations.

The model-facing vocabulary is stable even when an operator changes providers.  A
``mail.search`` call can be served by Google Workspace or Microsoft Graph, for
example, while the connection selected for the call determines the concrete adapter.

Read, write, send/publish and destructive capabilities intentionally remain separate
manifests.  That separation is required because grants and approval policy apply to a
whole manifest, not to an arbitrary action hidden inside one broad tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from punty.tools.models import (
    ToolAuthority,
    ToolConsentProjection,
    ToolManifest,
)

JsonSchema = dict[str, Any]
Kind = Literal["read", "write", "delete"]
SideEffect = Literal[
    "read_only",
    "workspace_write",
    "external_read",
    "external_write",
    "host_control",
    "credentialed_action",
    "destructive",
]


CONNECTION_ID: JsonSchema = {
    "type": "string",
    "minLength": 1,
    "maxLength": 200,
    "description": "Operator-configured connection reference; never a credential value.",
}
RESOURCE_ID: JsonSchema = {"type": "string", "minLength": 1, "maxLength": 4096}
QUERY: JsonSchema = {"type": "string", "minLength": 1, "maxLength": 20_000}
LIMIT: JsonSchema = {"type": "integer", "minimum": 1, "maximum": 500, "default": 50}
FIELDS: JsonSchema = {
    "type": "object",
    "maxProperties": 500,
    "additionalProperties": True,
    "description": "Provider-neutral fields validated again by the selected provider adapter.",
}
RESULT: JsonSchema = {
    "type": "object",
    "required": ["result"],
    "properties": {
        "result": {},
        "provider": {"type": "string"},
        "resource_ids": {
            "type": "array",
            "maxItems": 1_000,
            "items": {"type": "string"},
        },
        "next_cursor": {"type": ["string", "null"]},
    },
    "additionalProperties": False,
}


def _schema(
    operations: tuple[str, ...],
    *,
    kind: Kind,
    connection_required: bool,
    extra: dict[str, JsonSchema] | None = None,
    required_fields: tuple[str, ...] = (),
) -> JsonSchema:
    properties: dict[str, JsonSchema] = {
        "connection_id": CONNECTION_ID,
        "operation": {"enum": list(operations)},
        "resource_id": RESOURCE_ID,
        "parent_id": RESOURCE_ID,
        "query": QUERY,
        "filters": FIELDS,
        "fields": FIELDS,
        "content": {"type": "string", "maxLength": 2_000_000},
        "cursor": {"type": "string", "maxLength": 4096},
        "limit": LIMIT,
    }
    required = ["operation"]
    if connection_required:
        required.append("connection_id")
    required.extend(required_fields)
    if kind == "write":
        properties.update(
            {
                "idempotency_key": {
                    "type": "string",
                    "minLength": 8,
                    "maxLength": 200,
                },
                "preview_only": {"type": "boolean", "default": False},
            }
        )
        required.append("idempotency_key")
    if kind == "delete":
        properties["reason"] = {"type": "string", "minLength": 1, "maxLength": 4_000}
        properties["confirm_resource_id"] = RESOURCE_ID
        required.extend(["resource_id", "confirm_resource_id", "reason"])
    properties.update(extra or {})
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


@dataclass(frozen=True, slots=True)
class ExternalToolSpec:
    name: str
    title: str
    description: str
    adapter: str
    pack: str
    category: str
    providers: tuple[str, ...]
    operations: tuple[str, ...]
    kind: Kind = "read"
    connection_required: bool = True
    side_effect: SideEffect | None = None
    timeout_seconds: int = 30
    extra_schema: dict[str, JsonSchema] | None = None
    capability_health: str | None = None
    required_fields: tuple[str, ...] = ()


def _side_effect(spec: ExternalToolSpec) -> SideEffect:
    if spec.side_effect:
        return spec.side_effect
    effects: dict[Kind, SideEffect] = {
        "read": "external_read",
        "write": "external_write",
        "delete": "destructive",
    }
    return effects[spec.kind]


def provider_operation_scope(provider: str, tool_name: str, operation: str) -> str:
    """Return the stable Harness-side scope for one provider operation.

    These identifiers are deliberately separate from opaque OAuth scope strings.  The
    connection records the exact operations its credential is intended to serve, while
    the provider still enforces the credential's native scopes independently.
    """

    return f"{provider}:{tool_name}:{operation}"


def provider_scope_map(spec: ExternalToolSpec) -> dict[str, list[str]]:
    return {
        provider: [
            provider_operation_scope(provider, spec.name, operation)
            for operation in spec.operations
        ]
        for provider in spec.providers
    }


def _manifest(spec: ExternalToolSpec) -> ToolManifest:
    side_effect = _side_effect(spec)
    extra_fields = set((spec.extra_schema or {}).keys())
    if "url" in extra_fields:
        selector_paths = ("url",)
        target_type = "external_destination"
    elif spec.kind == "delete":
        selector_paths = ("resource_id",)
        target_type = "external_entity"
    elif spec.connection_required:
        selector_paths = ("connection_id",)
        target_type = "external_account"
    else:
        selector_paths = ("operation",)
        target_type = "ref"
    return ToolManifest(
        name=spec.name,
        version="1.0.0",
        title=spec.title,
        description=spec.description,
        source="builtin-connector",
        input_schema=_schema(
            spec.operations,
            kind=spec.kind,
            connection_required=spec.connection_required,
            extra=spec.extra_schema,
            required_fields=spec.required_fields,
        ),
        output_schema=RESULT,
        execution_backend="connector",
        side_effect=side_effect,
        # A request key is forwarded when present, but a provider-neutral manifest
        # cannot prove that every concrete provider honors it. Writes/deletes are
        # therefore never automatically retryable across an indeterminate boundary.
        idempotency=("idempotent" if spec.kind == "read" else "unknown"),
        retry_safe=spec.kind == "read",
        timeout_seconds=spec.timeout_seconds,
        filesystem_scope={"read": [], "write": []},
        network_scope={"profile": "allowlisted"},
        trust="untrusted",
        adapter=spec.adapter,
        transport_config={
            "providers": list(spec.providers),
            "provider_scopes": provider_scope_map(spec),
        },
        # Public tools may run without a connection on their fixed-host adapter.
        # If the caller selects an operator connection, it must still carry the
        # matching independent read/write/delete authority.
        required_authority=ToolAuthority(spec.kind),
        consent_projection=ToolConsentProjection(
            target_type=target_type,  # type: ignore[arg-type]
            selector_paths=selector_paths,
            operation_path="operation",
            fingerprint_paths=("connection_id", "resource_id", "parent_id"),
            target_label=f"Affected {spec.title.lower()} target",
            review_summary=(
                "Review the selected external target/account and provider authority "
                "before authorizing this exact request."
            ),
        ),
        metadata={
            "pack": spec.pack,
            "category": spec.category,
            "providers": list(spec.providers),
            "connection_required": spec.connection_required,
            "approval_preview_required": spec.kind != "read",
            "capability_health": spec.capability_health
            or ("requires_connection" if spec.connection_required else "available"),
        },
    )


_PUBLIC = (
    ExternalToolSpec(
        "web.search",
        "Search the public web",
        "Search approved public indexes with bounded domains, dates, language and result count.",
        "public.research",
        "B1",
        "research",
        ("brave", "bing", "google-cse", "searxng"),
        ("search",),
        connection_required=True,
        extra_schema={
            "domains": {
                "type": "array",
                "maxItems": 50,
                "items": {"type": "string", "maxLength": 253},
            },
            "exclude_domains": {
                "type": "array",
                "maxItems": 50,
                "items": {"type": "string", "maxLength": 253},
            },
            "date_from": {"type": "string", "format": "date"},
            "date_to": {"type": "string", "format": "date"},
            "language": {"type": "string", "maxLength": 20},
        },
    ),
    ExternalToolSpec(
        "web.fetch",
        "Fetch public web page",
        "Fetch one allowlisted URL with redirect, DNS, content-type and byte limits; return normalized content.",
        "public.research",
        "B1",
        "research",
        ("public-http", "chromium"),
        ("fetch",),
        connection_required=True,
        extra_schema={
            "url": {"type": "string", "format": "uri", "maxLength": 4096},
            "max_bytes": {"type": "integer", "minimum": 1, "maximum": 10_000_000},
        },
    ),
    ExternalToolSpec(
        "evidence.capture",
        "Capture research evidence",
        "Capture a timestamped, content-hashed source snapshot with citation metadata.",
        "public.research",
        "B1",
        "research",
        ("public-http", "chromium"),
        ("capture",),
        kind="write",
        connection_required=True,
        side_effect="external_read",
        extra_schema={
            "url": {"type": "string", "format": "uri", "maxLength": 4096},
            "target_path": RESOURCE_ID,
        },
    ),
    ExternalToolSpec(
        "browser.inspect",
        "Inspect rendered web page",
        "Open a page in an isolated browser and return accessibility, screenshot, console and network evidence.",
        "public.browser",
        "B2",
        "research",
        ("chromium",),
        ("open", "snapshot", "screenshot", "console", "network"),
        connection_required=True,
        timeout_seconds=60,
        extra_schema={"url": {"type": "string", "format": "uri", "maxLength": 4096}},
    ),
    ExternalToolSpec(
        "browser.act",
        "Interact with web page",
        "Perform bounded clicks, field edits, selections or form submissions in an isolated browser session.",
        "public.browser",
        "B2",
        "research",
        ("chromium",),
        ("click", "fill", "select", "upload", "submit"),
        kind="write",
        connection_required=True,
        timeout_seconds=90,
        extra_schema={
            "session_id": RESOURCE_ID,
            "selector": {"type": "string", "minLength": 1, "maxLength": 4096},
            "value": {"type": "string", "maxLength": 200_000},
        },
    ),
    ExternalToolSpec(
        "browser.download",
        "Download browser resource",
        "Download one browser resource into the workspace with content and size validation.",
        "public.browser",
        "B2",
        "research",
        ("chromium",),
        ("download",),
        kind="write",
        connection_required=True,
        side_effect="external_read",
        timeout_seconds=120,
        extra_schema={
            "session_id": RESOURCE_ID,
            "url": {"type": "string", "format": "uri", "maxLength": 4096},
            "target_path": RESOURCE_ID,
        },
    ),
    ExternalToolSpec(
        "scholar.search",
        "Search scholarly literature",
        "Search scholarly works, authors, institutions and topics through authoritative metadata APIs.",
        "public.research",
        "B3",
        "research",
        ("openalex", "crossref", "arxiv", "pubmed", "semantic-scholar"),
        ("works", "authors", "institutions", "topics"),
        connection_required=False,
    ),
    ExternalToolSpec(
        "scholar.get",
        "Read scholarly record",
        "Resolve a DOI or provider identifier and return normalized metadata and source links.",
        "public.research",
        "B3",
        "research",
        ("openalex", "crossref", "arxiv", "pubmed", "semantic-scholar"),
        ("work", "author", "references", "cited_by"),
        connection_required=False,
    ),
    ExternalToolSpec(
        "citation.resolve",
        "Resolve citation",
        "Resolve partial citation metadata to a DOI or stable scholarly identifier.",
        "public.research",
        "B3",
        "research",
        ("crossref", "openalex", "pubmed"),
        ("resolve",),
        connection_required=False,
    ),
    ExternalToolSpec(
        "scholar.references",
        "Read scholarly references",
        "Resolve a scholarly work and return its bounded cited-reference metadata.",
        "public.research",
        "B3",
        "research",
        ("crossref", "openalex", "semantic-scholar"),
        ("references",),
        connection_required=False,
    ),
    ExternalToolSpec(
        "scholar.cited_by",
        "Read citing works",
        "Read bounded works that cite a scholarly record through a configured scholarly index.",
        "public.research",
        "B3",
        "research",
        ("openalex", "semantic-scholar"),
        ("cited_by",),
        connection_required=True,
    ),
    ExternalToolSpec(
        "sec.filings",
        "Read SEC filings",
        "Read the SEC submissions index for an exact CIK using the official fixed-host API.",
        "public.research",
        "B5",
        "research",
        ("sec-edgar",),
        ("submissions",),
        connection_required=False,
        extra_schema={"cik": {"type": "string", "pattern": "^[0-9]{1,10}$"}},
        capability_health="degraded",
        required_fields=("cik",),
    ),
    ExternalToolSpec(
        "sec.facts",
        "Read SEC company facts",
        "Read normalized XBRL company facts for an exact CIK from the official SEC API.",
        "public.research",
        "B5",
        "research",
        ("sec-edgar",),
        ("company_facts",),
        connection_required=False,
        extra_schema={"cik": {"type": "string", "pattern": "^[0-9]{1,10}$"}},
        capability_health="degraded",
        required_fields=("cik",),
    ),
    ExternalToolSpec(
        "economic.series",
        "Read economic series",
        "Read a bounded World Bank economic indicator series by country and indicator code.",
        "public.research",
        "B5",
        "research",
        ("world-bank", "fred", "bls"),
        ("series",),
        connection_required=False,
        extra_schema={
            "indicator": {"type": "string", "minLength": 1, "maxLength": 200},
            "country": {"type": "string", "minLength": 1, "maxLength": 100},
        },
        required_fields=("indicator",),
    ),
    ExternalToolSpec(
        "market_data.quote",
        "Read market quote",
        "Read a current market reference quote through an operator-configured data provider.",
        "public.research",
        "B5",
        "research",
        ("polygon", "alphavantage", "finnhub", "market-data"),
        ("quote",),
        connection_required=True,
        extra_schema={"symbol": {"type": "string", "minLength": 1, "maxLength": 100}},
        required_fields=("symbol",),
    ),
    ExternalToolSpec(
        "market_data.history",
        "Read market history",
        "Read bounded historical market reference data through a configured provider.",
        "public.research",
        "B5",
        "research",
        ("polygon", "alphavantage", "finnhub", "market-data"),
        ("history",),
        connection_required=True,
        extra_schema={
            "symbol": {"type": "string", "minLength": 1, "maxLength": 100},
            "date_from": {"type": "string", "format": "date"},
            "date_to": {"type": "string", "format": "date"},
            "interval": {"type": "string", "minLength": 1, "maxLength": 50},
        },
        required_fields=("symbol",),
    ),
    ExternalToolSpec(
        "public_data.search",
        "Search public datasets",
        "Search the fixed-host Data.gov catalog and return bounded dataset metadata.",
        "public.research",
        "B5",
        "research",
        ("data-gov", "operator-api"),
        ("search",),
        connection_required=False,
        required_fields=("query",),
    ),
    ExternalToolSpec(
        "public_data.query",
        "Query public datasets",
        "Query normalized SEC filings, economic series, government datasets and market reference data.",
        "public.research",
        "B5",
        "research",
        ("sec-edgar", "fred", "world-bank", "bls", "data-gov", "market-data"),
        (
            "sec_filings",
            "sec_facts",
            "economic_series",
            "dataset",
            "market_quote",
            "market_history",
        ),
        connection_required=False,
    ),
    ExternalToolSpec(
        "weather.get",
        "Get weather",
        "Retrieve current conditions and bounded forecasts; the built-in Open-Meteo path is for personal/non-commercial use, while commercial use selects a licensed connection.",
        "public.location",
        "E8",
        "personal",
        ("open-meteo", "weather-gov"),
        ("current", "forecast", "alerts"),
        connection_required=False,
        capability_health="degraded",
        extra_schema={
            "location": {"type": "string", "minLength": 1, "maxLength": 500},
            "latitude": {"type": "number", "minimum": -90, "maximum": 90},
            "longitude": {"type": "number", "minimum": -180, "maximum": 180},
            "days": {"type": "integer", "minimum": 1, "maximum": 16},
        },
    ),
    ExternalToolSpec(
        "maps.search",
        "Search places",
        "Geocode and search places through an operator-selected mapping provider.",
        "public.location",
        "E8",
        "personal",
        ("self-hosted-nominatim", "google-maps", "mapbox", "operator-api"),
        ("geocode", "reverse", "places"),
        connection_required=True,
        extra_schema={
            "location": {"type": "string", "minLength": 1, "maxLength": 500},
            "latitude": {"type": "number", "minimum": -90, "maximum": 90},
            "longitude": {"type": "number", "minimum": -180, "maximum": 180},
        },
    ),
    ExternalToolSpec(
        "maps.route",
        "Plan route",
        "Calculate a read-only route between approved locations.",
        "public.location",
        "E8",
        "personal",
        ("self-hosted-osrm", "google-maps", "mapbox", "operator-api"),
        ("driving", "walking", "cycling", "transit"),
        connection_required=True,
        extra_schema={
            "origin": {"type": "string", "minLength": 1, "maxLength": 500},
            "destination": {"type": "string", "minLength": 1, "maxLength": 500},
        },
    ),
    ExternalToolSpec(
        "travel.search",
        "Search travel options",
        "Search read-only flight, lodging or rail availability; booking is deliberately excluded.",
        "public.location",
        "E8",
        "personal",
        ("amadeus", "operator-api"),
        ("flights", "lodging", "rail"),
        connection_required=True,
        extra_schema={
            "origin": {"type": "string", "maxLength": 500},
            "destination": {"type": "string", "maxLength": 500},
            "depart_on": {"type": "string", "format": "date"},
            "return_on": {"type": "string", "format": "date"},
            "travelers": {"type": "integer", "minimum": 1, "maximum": 20},
        },
    ),
)


def _credentialed_specs() -> tuple[ExternalToolSpec, ...]:
    specs: list[ExternalToolSpec] = []

    def add(
        namespace: str,
        title: str,
        adapter: str,
        pack: str,
        category: str,
        providers: tuple[str, ...],
        read_ops: tuple[str, ...],
        write_ops: tuple[str, ...] = (),
        delete_ops: tuple[str, ...] = (),
    ) -> None:
        specs.append(
            ExternalToolSpec(
                f"{namespace}.read",
                f"Read {title}",
                f"Search and read authorized {title} through the selected scoped connection.",
                adapter,
                pack,
                category,
                providers,
                read_ops,
            )
        )
        if write_ops:
            specs.append(
                ExternalToolSpec(
                    f"{namespace}.manage",
                    f"Manage {title}",
                    f"Create or update authorized {title}; the exact diff is approved before execution.",
                    adapter,
                    pack,
                    category,
                    providers,
                    write_ops,
                    kind="write",
                )
            )
        if delete_ops:
            specs.append(
                ExternalToolSpec(
                    f"{namespace}.delete",
                    f"Remove {title}",
                    f"Remove explicitly identified {title} using a fresh destructive approval.",
                    adapter,
                    pack,
                    category,
                    providers,
                    delete_ops,
                    kind="delete",
                )
            )

    add(
        "cloud_files",
        "cloud files",
        "productivity.files",
        "E1",
        "productivity",
        ("google-workspace", "microsoft-graph", "dropbox", "box", "s3"),
        ("search", "metadata", "download", "versions"),
        ("upload", "copy", "move", "rename", "share"),
        ("delete", "unshare"),
    )
    add(
        "knowledge",
        "knowledge pages",
        "productivity.knowledge",
        "E1",
        "productivity",
        ("notion", "confluence", "sharepoint"),
        ("search", "page", "database", "attachments"),
        ("create", "update", "properties", "attach", "link"),
        ("archive", "delete"),
    )
    add(
        "mail",
        "mail",
        "productivity.mail",
        "E2",
        "productivity",
        ("google-workspace", "microsoft-graph"),
        ("search", "thread", "message", "attachments", "labels"),
        ("draft", "reply_draft", "forward_draft", "send"),
        ("trash", "delete_draft"),
    )
    add(
        "calendar",
        "calendar events",
        "productivity.calendar",
        "E3",
        "productivity",
        ("google-workspace", "microsoft-graph", "caldav"),
        ("calendars", "events", "freebusy", "working_hours"),
        ("create", "update", "reschedule", "respond"),
        ("cancel", "delete"),
    )
    add(
        "contacts",
        "contacts",
        "productivity.contacts",
        "E3",
        "productivity",
        ("google-workspace", "microsoft-graph", "carddav"),
        ("search", "get", "groups", "duplicates"),
        ("create", "update", "merge", "group"),
        ("delete",),
    )
    add(
        "communications",
        "team conversations",
        "productivity.communications",
        "E4",
        "productivity",
        ("slack", "microsoft-graph", "discord", "mattermost"),
        ("channels", "search", "thread", "messages", "files"),
        ("post", "reply", "react", "schedule", "upload"),
        ("delete",),
    )
    add(
        "notes",
        "notes",
        "productivity.notes",
        "E5",
        "productivity",
        ("notion", "microsoft-graph", "evernote", "obsidian-sync"),
        ("search", "note", "tags", "links"),
        ("create", "update", "tag", "move", "archive"),
        ("delete",),
    )
    add(
        "personal_tasks",
        "personal tasks and reminders",
        "productivity.tasks",
        "E5",
        "personal",
        ("google-workspace", "microsoft-graph", "todoist", "asana"),
        ("lists", "tasks", "task"),
        ("create", "update", "complete", "snooze", "reorder"),
        ("delete",),
    )
    add(
        "project_tracker",
        "project issues",
        "productivity.projects",
        "E6",
        "business",
        ("jira", "linear", "asana", "trello", "github"),
        ("projects", "search", "issue", "comments", "cycles", "milestones"),
        ("create", "update", "comment", "assign", "transition", "link"),
        ("delete",),
    )
    add(
        "crm",
        "CRM records",
        "business.crm",
        "E6",
        "business",
        ("hubspot", "salesforce"),
        ("search", "contact", "company", "deal", "activity", "pipeline"),
        ("create", "update", "associate", "activity", "upsert"),
        ("delete", "unassociate"),
    )
    add(
        "forms",
        "forms and responses",
        "productivity.forms",
        "E7",
        "business",
        ("google-workspace", "microsoft-graph", "typeform"),
        ("forms", "form", "responses"),
        ("create", "update", "publish", "close", "reopen"),
        ("delete", "delete_response"),
    )
    add(
        "repo",
        "hosted repositories",
        "development.repo",
        "C4",
        "development",
        ("github", "gitlab"),
        ("repositories", "issues", "pull_requests", "reviews", "releases", "workflows", "ci_logs"),
        ("issue", "comment", "review", "pull_request", "release_draft"),
        (),
    )
    add(
        "accounting",
        "accounting records",
        "business.accounting",
        "F1",
        "business",
        ("quickbooks", "xero"),
        ("accounts", "transactions", "expenses", "invoices", "balances", "reports"),
        ("reconciliation_draft", "journal_draft"),
        (),
    )
    add(
        "commerce",
        "commerce records",
        "business.commerce",
        "F4",
        "business",
        ("shopify", "stripe"),
        ("products", "inventory", "orders", "fulfillment", "customers"),
        ("product", "inventory", "fulfillment", "catalog"),
        ("cancel", "refund"),
    )

    specs.extend(
        [
            ExternalToolSpec(
                "meeting.read",
                "Read meeting records",
                "Read authorized recordings, transcripts and attendance.",
                "productivity.meetings",
                "E7",
                "productivity",
                ("zoom", "microsoft-graph", "google-workspace"),
                ("meetings", "recordings", "transcript", "attendance"),
            ),
            ExternalToolSpec(
                "meeting.capture",
                "Capture meeting",
                "Join or record an explicitly consented meeting and persist its transcript.",
                "productivity.meetings",
                "E7",
                "productivity",
                ("zoom", "microsoft-graph", "google-workspace"),
                ("record", "transcribe", "minutes"),
                kind="write",
                side_effect="credentialed_action",
                timeout_seconds=3600,
            ),
            ExternalToolSpec(
                "invoice.prepare",
                "Prepare invoice",
                "Create or revise a non-issued invoice or quote draft.",
                "business.invoices",
                "F2",
                "business",
                ("quickbooks", "xero", "stripe"),
                ("quote", "invoice_draft", "update_draft"),
                kind="write",
            ),
            ExternalToolSpec(
                "invoice.send",
                "Issue or send invoice",
                "Issue and send an approved invoice to the exact customer.",
                "business.invoices",
                "F2",
                "business",
                ("quickbooks", "xero", "stripe"),
                ("issue", "send"),
                kind="write",
                side_effect="credentialed_action",
            ),
            ExternalToolSpec(
                "invoice.void",
                "Void invoice",
                "Void one explicitly identified invoice with a reason.",
                "business.invoices",
                "F2",
                "business",
                ("quickbooks", "xero", "stripe"),
                ("void",),
                kind="delete",
                side_effect="destructive",
            ),
            ExternalToolSpec(
                "cms.read",
                "Read publishing content",
                "Read authorized CMS entries, media and publication state.",
                "business.publishing",
                "F3",
                "business",
                ("wordpress", "contentful", "webflow"),
                ("search", "entry", "media", "status"),
            ),
            ExternalToolSpec(
                "cms.draft",
                "Manage publishing draft",
                "Create or update a non-public CMS draft with a preview.",
                "business.publishing",
                "F3",
                "business",
                ("wordpress", "contentful", "webflow"),
                ("create", "update", "schedule"),
                kind="write",
            ),
            ExternalToolSpec(
                "cms.publish",
                "Publish content",
                "Publish or unpublish exact reviewed content.",
                "business.publishing",
                "F3",
                "business",
                ("wordpress", "contentful", "webflow"),
                ("publish", "unpublish"),
                kind="write",
                side_effect="credentialed_action",
            ),
            ExternalToolSpec(
                "social.read",
                "Read social accounts",
                "Read mentions, posts and scheduled content from approved accounts.",
                "business.social",
                "F3",
                "business",
                ("mastodon", "bluesky", "linkedin", "meta"),
                ("mentions", "posts", "scheduled"),
            ),
            ExternalToolSpec(
                "social.publish",
                "Publish social content",
                "Schedule or publish exact reviewed content to approved accounts.",
                "business.social",
                "F3",
                "business",
                ("mastodon", "bluesky", "linkedin", "meta"),
                ("schedule", "publish"),
                kind="write",
                side_effect="credentialed_action",
            ),
            ExternalToolSpec(
                "esign.status",
                "Read signature status",
                "Read envelope, signer and audit status.",
                "business.esign",
                "F5",
                "business",
                ("docusign", "adobe-sign"),
                ("envelopes", "status", "audit"),
            ),
            ExternalToolSpec(
                "esign.prepare",
                "Prepare signature packet",
                "Prepare fields and recipients for an immutable document hash without sending it.",
                "business.esign",
                "F5",
                "business",
                ("docusign", "adobe-sign"),
                ("prepare", "fields", "recipients"),
                kind="write",
                side_effect="credentialed_action",
            ),
            ExternalToolSpec(
                "esign.send",
                "Send signature packet",
                "Send an approved immutable signature packet to exact named parties.",
                "business.esign",
                "F5",
                "business",
                ("docusign", "adobe-sign"),
                ("send", "remind", "void"),
                kind="write",
                side_effect="credentialed_action",
            ),
            ExternalToolSpec(
                "media.transcribe",
                "Transcribe media",
                "Transcribe authorized audio or video with timestamps and optional diarization.",
                "external.media",
                "D6",
                "media",
                ("openai", "deepgram", "assemblyai"),
                ("transcribe",),
                kind="write",
                side_effect="external_read",
                timeout_seconds=3600,
            ),
            ExternalToolSpec(
                "image.create_edit",
                "Create or edit image",
                "Generate or edit a workspace image with provider provenance and budget controls.",
                "external.media",
                "D6",
                "media",
                ("openai", "stability", "replicate"),
                ("create", "edit", "variation"),
                kind="write",
                side_effect="credentialed_action",
                timeout_seconds=600,
            ),
            ExternalToolSpec(
                "speech.synthesize",
                "Synthesize speech",
                "Create narration or accessibility audio; voice cloning is not supported by default.",
                "external.media",
                "D6",
                "media",
                ("openai", "elevenlabs", "azure"),
                ("synthesize",),
                kind="write",
                side_effect="credentialed_action",
                timeout_seconds=600,
            ),
            ExternalToolSpec(
                "api.read",
                "Read configured API",
                "Invoke allowlisted GET or HEAD operations on an operator-configured API connection.",
                "development.api",
                "C6",
                "development",
                ("generic-http",),
                ("get", "head"),
            ),
            ExternalToolSpec(
                "api.write",
                "Write configured API",
                "Invoke allowlisted POST, PUT or PATCH operations with redaction and an operator-reviewed request key.",
                "development.api",
                "C6",
                "development",
                ("generic-http",),
                ("post", "put", "patch"),
                kind="write",
            ),
            ExternalToolSpec(
                "database.inspect",
                "Inspect configured database",
                "Inspect schemas, tables, columns and query plans using a read-only connection.",
                "development.database",
                "C6",
                "data",
                ("postgresql", "sqlite", "mysql"),
                ("schemas", "tables", "columns", "indexes", "explain"),
            ),
            ExternalToolSpec(
                "database.query",
                "Query configured database",
                "Execute one bounded parameterized read-only query.",
                "development.database",
                "C6",
                "data",
                ("postgresql", "sqlite", "mysql"),
                ("select",),
            ),
            ExternalToolSpec(
                "database.mutate",
                "Mutate configured database",
                "Preview and execute one bounded parameterized transaction without DDL.",
                "development.database",
                "C6",
                "data",
                ("postgresql", "sqlite", "mysql"),
                ("insert", "update"),
                kind="write",
            ),
            ExternalToolSpec(
                "database.delete",
                "Delete configured database rows",
                "Delete explicitly previewed rows in one bounded transaction; DDL is excluded.",
                "development.database",
                "C6",
                "data",
                ("postgresql", "sqlite", "mysql"),
                ("delete",),
                kind="delete",
            ),
            ExternalToolSpec(
                "service.health",
                "Check service health",
                "Read bounded health and version endpoints for configured services.",
                "operations.observe",
                "G1",
                "operations",
                (
                    "generic-http",
                    "kubernetes",
                    "docker",
                    "systemd",
                    "prometheus",
                    "loki",
                    "tempo",
                    "n8n",
                ),
                ("health", "version"),
            ),
            ExternalToolSpec(
                "logs.search",
                "Search service logs",
                "Search bounded logs with time, service and severity filters.",
                "operations.observe",
                "G1",
                "operations",
                ("loki", "elasticsearch", "cloudwatch", "journald"),
                ("search", "tail"),
            ),
            ExternalToolSpec(
                "metrics.query",
                "Query metrics",
                "Run bounded PromQL or provider metrics queries.",
                "operations.observe",
                "G1",
                "operations",
                ("prometheus", "cloudwatch", "datadog"),
                ("instant", "range"),
            ),
            ExternalToolSpec(
                "trace.search",
                "Search traces",
                "Search and read bounded distributed traces.",
                "operations.observe",
                "G1",
                "operations",
                ("tempo", "jaeger", "datadog"),
                ("search", "trace"),
            ),
            ExternalToolSpec(
                "deploy.inspect",
                "Inspect deployments",
                "Read deployment, rollout and environment state.",
                "operations.deploy",
                "G2",
                "operations",
                ("kubernetes", "github", "gitlab", "vercel", "cloudflare"),
                ("environments", "deployments", "rollouts", "diff"),
            ),
            ExternalToolSpec(
                "deploy.plan",
                "Plan deployment",
                "Create a non-executing deployment plan and exact change preview.",
                "operations.deploy",
                "G2",
                "operations",
                ("kubernetes", "github", "gitlab", "vercel", "cloudflare"),
                ("plan",),
                kind="write",
                side_effect="external_read",
            ),
            ExternalToolSpec(
                "deploy.apply",
                "Apply deployment",
                "Apply one approved deployment plan.",
                "operations.deploy",
                "G2",
                "operations",
                ("kubernetes", "github", "gitlab", "vercel", "cloudflare"),
                ("apply",),
                kind="write",
                side_effect="credentialed_action",
            ),
            ExternalToolSpec(
                "deploy.rollback",
                "Rollback deployment",
                "Rollback an exact deployment to a verified prior version.",
                "operations.deploy",
                "G2",
                "operations",
                ("kubernetes", "github", "gitlab", "vercel", "cloudflare"),
                ("rollback",),
                kind="delete",
                side_effect="destructive",
            ),
            ExternalToolSpec(
                "notification.send",
                "Send notification",
                "Send an exact approved notification through a configured destination.",
                "operations.automation",
                "G3",
                "operations",
                ("email", "slack", "teams", "twilio", "webhook", "generic-http"),
                ("send",),
                kind="write",
            ),
            ExternalToolSpec(
                "webhook.manage",
                "Manage webhook",
                "Create, rotate, pause or remove an authenticated webhook subscription.",
                "operations.automation",
                "G3",
                "operations",
                ("generic-http", "github", "linear", "hubspot"),
                ("create", "rotate", "pause", "resume"),
                kind="write",
                side_effect="credentialed_action",
            ),
            ExternalToolSpec(
                "workflow.trigger",
                "Trigger workflow",
                "Trigger an allowlisted automation workflow with a bounded payload.",
                "operations.automation",
                "G3",
                "operations",
                ("n8n", "zapier", "generic-webhook", "generic-http", "github"),
                ("trigger",),
                kind="write",
                side_effect="credentialed_action",
            ),
        ]
    )
    return tuple(specs)


def external_tools() -> list[ToolManifest]:
    """Return the complete built-in external tool catalog.

    Registration does not imply readiness.  Tool health is ``requires_connection``
    until a compatible, scoped connection exists and its adapter health check passes.
    """

    return [_manifest(spec) for spec in (*_PUBLIC, *_credentialed_specs())]


def connection_scope_defaults(
    provider: str,
    capabilities: list[str],
    routes: dict[str, Any] | None = None,
) -> list[str]:
    """Build least-surprise Harness operation scopes for a connection preset."""

    specs = {spec.name: spec for spec in (*_PUBLIC, *_credentialed_specs())}
    values: set[str] = set()
    for capability in capabilities:
        spec = specs.get(capability)
        if spec is None or provider not in spec.providers:
            continue
        configured = (routes or {}).get(capability)
        operations = (
            tuple(str(item) for item in configured)
            if isinstance(configured, dict) and configured
            else spec.operations
        )
        values.update(
            provider_operation_scope(provider, capability, operation)
            for operation in operations
            if operation in spec.operations
        )
    return sorted(values)


__all__ = [
    "connection_scope_defaults",
    "external_tools",
    "provider_operation_scope",
]
