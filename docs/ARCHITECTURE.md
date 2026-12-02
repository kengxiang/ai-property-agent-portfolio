# Architecture

## Request and evidence flow

```mermaid
flowchart LR
    Browser["Customer or admin browser"] --> UI["Streamlit"]
    UI -->|"HTTP on the Compose network"| API["FastAPI and Pydantic"]
    API -->|"message and recent successful turns"| Graph["LangGraph"]
    Graph <-->|"messages and tool calls"| Chat["Host Ollama / Qwen3.5:4B default"]
    Graph <-->|"configured cloud path"| Gemini["Gemini Flash Lite"]
    Graph --> Search["Search and detail tools"]
    Graph --> Retrieve["Property-scoped document tool"]
    Search --> Catalog["PostgreSQL catalog"]
    Retrieve -->|"query embedding"| Embed["Host Ollama / BGE-M3"]
    Retrieve -->|"property filter and vector ranking"| Vector["PostgreSQL / pgvector chunks"]
    Fixtures["Synthetic PDF manifest and files"] --> Import["Offline extraction and import"]
    Import -->|"chunk embeddings"| Embed
    Import -->|"documents, pages and vectors"| Vector
    API -->|"authorized create or CSV confirmation"| Catalog
    API -->|"global provider selection"| Settings["PostgreSQL model settings"]
```

Streamlit calls `http://backend:8000` from its container. FastAPI and the worker use `postgres:5432`. Host access to the UI, API, and n8n is bound to loopback. Alembic runs as a one-shot Compose service before backend startup. PostgreSQL and n8n each use a named volume. Ollama runs on the host.

For `POST /agent/chat`, FastAPI forwards the supplied recent conversation to LangGraph. The graph binds `search_properties`, `get_property_details`, and `search_documents`. The backend constrains availability from the current user request and validates tool arguments before querying. A malformed call can be repaired once. Tool errors and missing evidence have distinct responses. The chat tools have no write operation. Qwen remains the default primary provider. A configured Gemini provider uses the existing consent and rate-limit controls. Provider administration is reserved for ADMIN.

The offline import extracts text from the bundled PDFs and keeps document IDs, property IDs, filenames, and page numbers with the chunks. BGE-M3 produces 1,024-dimensional vectors. The PostgreSQL retriever scopes by property before similarity ranking. FastAPI validates citation metadata and returns structured sources alongside the answer.

## Confirmed enquiry, follow-up and email

```mermaid
sequenceDiagram
    participant UI as Streamlit customer
    participant API as FastAPI
    participant DB as PostgreSQL
    participant W as Outbox Worker
    participant N as n8n
    participant E as Email Worker
    participant S as Mailpit or controlled Gmail
    UI->>API: Prepare enquiry
    API-->>UI: Return draft without persisting lead
    UI->>API: Confirm with consent and idempotency key
    API->>DB: One transaction commits lead, idempotency record and LeadCreated event
    API-->>UI: Return confirmed lead ID
    W->>DB: Claim event and commit lease and token
    W->>N: Send authenticated LeadCreated webhook
    N->>DB: Dedicated function commits or verifies matching follow-up task
    par Outbox delivery
        N-->>W: Return ACK after task transaction
        W->>DB: Validate ACK and finalize current claim, or schedule retry
    and Independent email polling
        E->>DB: Discover eligible event with committed matching task and claim notification
        E->>S: Open SMTP session and validate envelope replies
        E->>DB: Commit SENDING with current lease and token
        E->>S: Submit message using SMTP DATA
        S-->>E: Return final SMTP reply if available
        E->>DB: Persist ACCEPTED, RETRY, FAILED or UNKNOWN with claim fencing
    end
```

Outbox HTTP calls and SMTP submission run outside database transactions. Both workers claim rows with `SKIP LOCKED` and use leases and claim tokens to reject stale updates. The n8n task has a unique event reference. An authenticated redelivery can verify an already committed task and return its ACK without creating another task.

Email eligibility requires a matching committed task and an event at or after the fixed activation cutoff. It does not wait for the Outbox Worker to record the ACK. The database enforces one notification per event and notification type. Definitive temporary SMTP failures have bounded retries and backoff. An uncertain submission or an expired `SENDING` lease becomes `UNKNOWN` and is held for manual verification. The [email guide](EMAIL_DEMO.md) documents protocol checks and recovery limits.

## Employee operations

```mermaid
flowchart LR
    Staff["Staff Dashboard"] -->|"authenticated STAFF or ADMIN session"| API["FastAPI"]
    API -->|"read leads, tasks, Outbox and sanitized email outcomes"| DB["PostgreSQL"]
    Staff -->|"manual Start or Complete task action"| API
    API -->|"conditional status update with actor and timestamp"| DB
```

A task update succeeds only when the row still has the expected starting status. Outbox delivery, task status and SMTP outcome remain separate. Staff email monitoring exposes sanitized status and correlation IDs. Property ingestion and primary-provider selection remain ADMIN-only.

## Database records and access

| Records | Responsibility |
|---|---|
| `properties` | Validated, synthetic listing catalog. Availability is part of the stored record. |
| `documents`, `document_chunks` | PDF metadata, property association, source pages and vector embeddings. |
| `leads`, `lead_requests` | The confirmed enquiry and its idempotency record. A repeated confirmation resolves to the original lead. |
| `outbox_events` | Durable delivery state, attempt count, retry schedule and worker lease. |
| `follow_up_tasks` | One internal task per matching LeadCreated event, with staff status and latest actor. |
| `email_notifications` | An independent notification per eligible event/type, with SMTP state, attempts and claim fencing. |
| `admin_accounts`, `admin_sessions`, `admin_audit` | Role identities, revocable sessions and administrative audit records. |
| `model_settings` | The global provider preference. Qwen is the default. Gemini activation requires a successful synthetic tool probe. |

The customer agent uses read-only property tools. Staff and administrators use role-checked sessions for employee operations. Only administrators can add catalog records and change the global provider. The cloud path requires customer consent before sending conversation context. RAG limits results to the requested property before ranking.

Local development uses Docker Compose with a dedicated portfolio project. Backend, migration, frontend, PostgreSQL, n8n and the optional workers and Mailpit use the Compose network. Application ports bind to loopback and the database and n8n use separate project-owned volumes. The host supplies Ollama. [Setup and verification](DEMO.md)
