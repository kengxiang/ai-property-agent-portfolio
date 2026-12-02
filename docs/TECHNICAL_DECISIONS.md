# Technical decisions

| Decision | Rationale and trade-off |
|---|---|
| Single LangGraph agent | One graph is sufficient for the three related read tools and keeps retries and tool traces in one place. The model still chooses tools, so the same request can produce different calls or wording. |
| Structured calls and backend validation | Pydantic schemas constrain inputs. Server-side availability checks prevent the model from widening a search on its own. An invalid call may be repaired once. Recognition of explicit availability and property-type language is limited to supported patterns. |
| Property-isolated RAG | Apply the property filter before ranking chunks. This reduces cross-property evidence leakage and preserves a useful source trail. A correct citation does not guarantee that every claim follows from the cited page. |
| Local Qwen and BGE-M3 | Running generation and embeddings through Ollama makes the demo usable without cloud credentials. Speed and output quality depend on the local model, available memory, and hardware. Gemini is optional. The 44-case comparison documents its checkpoint-resumed result. |
| PostgreSQL and pgvector | Catalog, leads, audit records, workflow state, and vectors share a database with transactional guarantees. PostgreSQL requires migrations and operational care. The evaluation uses a small corpus and does not establish vector search performance at scale. |
| Transactional Outbox | Commit the lead and its event together, then make the network request asynchronously. The lead survives workflow downtime. Delivery is eventual and can repeat after a timeout or worker interruption. |
| Idempotency at both boundaries | The confirmation key lets a client retry the same request without creating another lead. A unique event ID lets n8n safely handle repeated delivery. The two keys protect different operations. |
| Docker Compose isolation | A separate project, named volumes, loopback ports, and local credentials isolate the demo. The worker is opt-in, so queued events can wait until webhook setup. Compose provides local orchestration. Multi-host operations, transport security, and production access control remain separate work. |

## P4 source-of-truth decisions

The P4 scope extends the existing single-agent design with employee operations and explicit administrator model selection. The customer agent retains the same read-only tool boundary.

Task management reuses the n8n follow-up row and its timestamp column. One additive migration records the latest employee. A conditional PostgreSQL update rejects stale or invalid transitions. The dashboard exposes operational summaries from an explicit field list, including a controlled mapping for error codes.

The global provider preference is one PostgreSQL row, with Qwen as the default when the row is absent. Gemini activation verifies the configured model with a synthetic tool call. The customer portal does not control the setting. Conversation consent and contact-pattern checks gate cloud chat, and provider failures are reported to the caller.

## P6 staff email trigger

The independent Email Worker waits for the matching committed follow-up task. It checks the original LeadCreated timestamp against the activation cutoff and matches the task by event, lead, property and task type. The original webhook status is not an eligibility requirement. The task can be committed even when acknowledgement recording has not completed. SMTP runs outside the n8n transaction and cannot change its acknowledgement. See the [local email demo](EMAIL_DEMO.md).

## P6 transaction and SMTP recovery boundaries

The confirmed lead, idempotency record and LeadCreated event share one transaction. The Outbox Worker commits its claim before HTTP and validates the authenticated n8n acknowledgement before finalizing the current claim. n8n commits or verifies an event-unique task through its narrowly granted function. The Email Worker may proceed once that commit is visible, including while the ACK is still in flight.

The Email Worker uses a dedicated database role, event/type uniqueness, row-lock claims, leases and claim-token fencing. It commits `SENDING` before DATA and accepts only a valid final SMTP 250. Bounded backoff applies to definite temporary failures. After an ambiguous final response or expired `SENDING` lease, `UNKNOWN` requires manual verification. A stable Message-ID supports correlation. PostgreSQL and SMTP cannot share an atomic commit or guarantee exactly-once delivery.

An injected malformed reply exposed permissive SMTP parsing. The worker validates complete CRLF-terminated replies, consistent multiline codes and bounded reply size. Tests cover a malformed 250 prefix and an oversized final line. A malformed final response stays `UNKNOWN`, including when a test SMTP server captured the message.

Mailpit is the default transport when notifications are enabled. The one-shot Gmail overlay uses an isolated database, a fixed activation cutoff, one event, an allowlisted mailbox and a file-backed secret. STARTTLS verifies the certificate chain and hostname before authentication. After the Avast interception incident, a credential-free preflight verified Google's chain and TLS 1.3 in the Worker image before the separately authorized fresh live test. [Recovery and Gmail evidence](EMAIL_DEMO.md)
