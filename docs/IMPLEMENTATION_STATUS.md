# Implementation status

| Area | Verified scope |
|---|---|
| Property assistant | Streamlit and FastAPI serve structured search and details. LangGraph calls read-only tools and accepts recent conversation context. |
| Document Q&A | Bundled synthetic PDFs, BGE-M3 embeddings, PostgreSQL/pgvector retrieval, property-level filtering, and filename/page citations. |
| Admin ingestion | Sandbox-only demo with interactive account provisioning, bearer sessions, validated property creation, CSV preview and confirmation, and audit records. |
| Lead automation | Explicit customer consent, idempotent confirmation, transactional Outbox, separate worker, authenticated n8n webhook, and durable internal follow-up task. |
| Local deployment | Docker Compose manages Streamlit, API, migrations, PostgreSQL, n8n, the opt-in Outbox Worker, and the opt-in Email Worker and Mailpit. Ollama runs on the host. |
| Employee operations | Role-gated lead inspection with derived follow-up status, task management, and read-only Outbox and email monitoring. See the [staff dashboard guide](STAFF.md). |
| Provider selection | Administrator control stored in PostgreSQL. Qwen is the default. Real provider switching and fresh requests were verified in Sandbox. |
| Staff email | One notification per eligible event/type after a matching task commits. Mailpit is the default. A controlled Gmail test recorded SMTP acceptance and one confirmed inbox receipt. |
| Evaluation | Three complete Qwen runs and one checkpoint-resumed Gemini evaluation, each covering 44 cases. See the [comparison](../evaluation/MODEL_COMPARISON.md). |
| Acceptance | 300 automated tests passed with PostgreSQL, Compose and real n8n enabled. The owner separately confirmed manual browser acceptance using synthetic data and Mailpit. See the [email evidence](EMAIL_DEMO.md). |

Remaining work includes broader independently reviewed evaluation data, production deployment controls and a controlled ingestion path for administrator-uploaded PDFs. The current system is a local prototype. No commercial outcomes have been measured.
