# AI Property Agent

Property teams need to answer listing questions and turn confirmed enquiries into follow-up work. This local demo uses synthetic Malaysian listings and PDFs to show the full flow, from an AI answer with page-level evidence to a customer-confirmed lead and a follow-up task, a staff notification in Mailpit, and task completion in the dashboard.

[Run the local demo](docs/DEMO.md) · [Architecture](docs/ARCHITECTURE.md) · [Evaluation](evaluation/MODEL_COMPARISON.md) · [Email reliability evidence](docs/EMAIL_DEMO.md)

**Benchmark highlight** — Qwen3.5:4B passed **43 of 44 tasks under the strict rubric** in each of three complete runs on the fixed synthetic dataset.

![Property assistant answering a synthetic house-rules question with the source PDF and page](assets/rag-citations.webp)

*The local demo cites page 1 of the P001 house rules PDF.*

## What I built

I implemented the LangGraph tool workflow, property-scoped retrieval, FastAPI enquiry flow, PostgreSQL outbox and n8n follow-up integration. I also built the independent email worker, staff notification monitoring and evaluation runner, and documented the local demo. [Tool workflow](agent/graph.py) · [Lead service](backend/services/lead_service.py) · [Evaluation runner](evaluation/run.py)

### Search and answer

LangGraph binds structured, read-only tools for property search, listing details and PDF retrieval. The backend validates tool arguments, and searches default to available listings. For PDF questions, BGE-M3 embeds the query and pgvector ranks chunks within the selected property. FastAPI returns structured source details, including the filename and page number, for Streamlit to display. [Agent tools](agent/tools.py) · [Property-scoped retrieval](rag/postgres_retrieval.py) · [Chat API](backend/routers/agent_chat.py)

### Confirm and follow up

The customer reviews a draft, gives consent and explicitly confirms. FastAPI validates the request and writes the **lead, idempotency record and outbox event in one PostgreSQL transaction**. Repeating a confirmation with the same key and payload returns the original lead. The agent's tools have no write path for enquiries.

A background worker claims eligible events with a lease, retries failed deliveries within a configured attempt limit, and validates the acknowledgement from an authenticated n8n webhook. The workflow calls a PostgreSQL function that creates or verifies a follow-up task using the event ID. Staff can review delivery status and update the task through the dashboard.

The independent Email Worker discovers a notification after the matching task commits. Its processing can begin while the Outbox acknowledgement is still in flight. The local demo sends only to Mailpit. A separate, disabled-by-default Gmail mode was verified with one controlled test email and independent inbox confirmation. [Email Worker](automation/email_worker.py) · [SMTP evidence](docs/EMAIL_DEMO.md#recorded-gmail-acceptance) [Confirmation and rollback tests](tests/test_leads_confirm_postgres.py) · [Worker](automation/outbox_worker.py) · [Follow-up migration](migrations/versions/c31e24b905af_add_follow_up_tasks.py)

![Staff dashboard showing a completed follow-up task for a synthetic enquiry](assets/follow-up-tasks.webp)

*The task created by the local workflow shows COMPLETED after the staff update.*

[Automation monitoring screenshot](assets/automation-monitoring.webp) · [Demo screenshot gallery](assets/README.md)

## Architecture and reliability

```mermaid
flowchart LR
    Customer["Customer portal"] --> UI["Streamlit"]
    UI -->|"Chat request"| Chat["FastAPI chat endpoint"]
    Chat --> Graph["LangGraph"]
    Graph <-->|"Tool calls and answers"| Models["Qwen via Ollama or Gemini API"]
    Graph -->|"Validate arguments"| Tools["Read-only search and PDF tools"]
    Tools -->|"Listing lookup or property-filtered retrieval"| DB["PostgreSQL and pgvector"]

    UI -->|"Explicit customer confirmation"| Confirm["FastAPI confirmation endpoint"]
    Confirm -->|"One transaction: lead, idempotency record and event"| DB
    DB -->|"Claim eligible event with a lease"| Worker["Outbox worker"]
    Worker -->|"Authenticated webhook with bounded retries"| N8N["n8n"]
    N8N -->|"Commit or verify task by event ID"| DB
    N8N -->|"ACK after task commit"| Worker
    DB -->|"Eligible event with committed matching task"| Email["Independent Email Worker"]
    Email -->|"Submit through SMTP"| SMTP["Mailpit or controlled Gmail test"]
    Email -->|"Record SMTP outcome"| DB
    Staff["Staff dashboard"] -->|"Role-checked API requests"| StaffAPI["FastAPI staff endpoints"]
    StaffAPI -->|"Monitor events and email, update tasks"| DB
```

Both workers use `SKIP LOCKED`, leases and claim-token fencing. The email path commits `SENDING` before SMTP DATA and validates the final reply. Bounded retries handle definite temporary errors. A lost, malformed or ambiguous final response can produce `UNKNOWN`, which requires manual verification. Staff and admin access are role-checked. Administrators can manage the model provider and create listings through a validated form or a CSV preview and confirmation flow. [Worker tests](tests/test_outbox_postgres.py) · [Architecture and access controls](docs/ARCHITECTURE.md) · [Technical decisions](docs/TECHNICAL_DECISIONS.md)

## Evaluation and testing

The benchmark uses **44 fixed synthetic cases** covering property search, tool calls, document retrieval and citation behavior.

| Metric | Qwen3.5:4B, each of three complete runs | Gemini 3.5 Flash-Lite, checkpoint-resumed |
|---|---:|---:|
| Answer accuracy | 44/44 | 44/44 |
| Strict task success | 43/44 | 41/44 |
| Property precision / recall | 28/28 / 28/28 | 28/28 / 28/28 |
| Valid returned citations | 12/12 | 12/12 |
| HTTP success for final recorded outcomes | 44/44 | 44/44 |

Gemini resumed from a checkpoint after earlier HTTP 429 and 503 failures. Its HTTP count reflects the final outcome selected for each case. The results describe this benchmark. The runs were not a fully controlled head-to-head comparison. The [evaluation report](evaluation/REPORT.md) explains the scoring rubric, and the [model comparison](evaluation/MODEL_COMPARISON.md) records the API failure history and links to the [published aggregates](evaluation/evidence/final-metrics.json).

The development P6 milestone recorded **300 passed, 0 failed, 0 skipped**. The public candidate separately recorded **300 passed, 0 failed, 0 skipped** with PostgreSQL, Compose and real n8n enabled. A fresh Chromium run verified explicit confirmation, one Mailpit message, staff monitoring and task completion. [Demo verification](docs/DEMO.md#verification)

## Run locally

Use Docker Engine with Compose v2, Bash and a host Ollama instance reachable from Docker. Pull the models and create the private Compose configuration from the repository root.

```bash
ollama pull qwen3.5:4b
ollama pull bge-m3
(umask 077; cp -n .env.example .env.compose)
```

1. Set a private demo-only PostgreSQL password. Check the loopback ports, isolated project and Ollama access in [Start and seed the Sandbox](docs/DEMO.md#start-and-seed-the-sandbox).
2. Build the backend image and start Compose using the demo guide. Alembic initializes PostgreSQL, and the documented importer loads the synthetic catalog and creates PDF embeddings. Open Streamlit at `http://127.0.0.1:38501` with the example ports.
3. Qwen is the default, so the local chat demo needs no Gemini credentials. For Gemini, configure the optional credentials and change the provider as an administrator. The customer toggle only grants consent to cloud processing. [Model settings](docs/MODEL_SETTINGS.md)
4. To demonstrate follow-up automation, set up the n8n webhook and database credentials, publish the workflow and then start the Outbox and Email Workers. The demo uses local Mailpit and needs no Gmail credentials. [Automation setup](docs/DEMO.md#5-deliver-the-event-and-verify-the-n8n-task)

## Limitations

- The stack is a local portfolio demo with synthetic Malaysian listings and PDFs. Production deployment, automatic customer messages and arbitrary PDF uploads are outside its scope.
- SMTP acceptance records a server response. Inbox receipt is a separate observation. Exactly-once SMTP delivery cannot be guaranteed, and no commercial impact has been measured.
- Gemini requires separate credentials and Google project quota. Qwen is the default.
- The fixed benchmark measures behavior on this dataset. Semantic scores were not independently reviewed.

[Implementation status](docs/IMPLEMENTATION_STATUS.md)

## License

This repository is publicly available for portfolio demonstration. The project has no open-source license. Third-party components retain their respective terms. [Licensing details](docs/LICENSE_REVIEW.md)
