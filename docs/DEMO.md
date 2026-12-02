# Local demo

The demo uses the dedicated Compose project `ai-property-portfolio`, separate named volumes and loopback ports. Run from the repository root with Bash, Docker Engine with Compose v2 and host Ollama. On first use, check that the project name and its volumes are unused. If they already belong to another installation, use a separate Docker context or host.

## Start and seed the Sandbox

From the repository root:

```bash
ollama pull qwen3.5:4b
ollama pull bge-m3
(umask 077; cp -n .env.example .env.compose)
chmod 600 .env.compose
docker ps -a --filter label=com.docker.compose.project=ai-property-portfolio
docker volume ls --filter label=com.docker.compose.project=ai-property-portfolio
```

Edit `.env.compose` locally. Set a demo-only `POSTGRES_PASSWORD` and a distinct `N8N_WEBHOOK_SECRET`. Set `COMPOSE_API_PORT=38000`, `COMPOSE_FRONTEND_PORT=38501`, `COMPOSE_N8N_PORT=35678`, `COMPOSE_MAILPIT_PORT=38025`, and `ADMIN_INGESTION_ENABLED=1`. Confirm the ports are free. Use `COMPOSE_OLLAMA_BASE_URL` if the default `http://host.docker.internal:11434` is unreachable from Docker. The backend maps this name to the Docker host gateway on Linux. Configure Ollama to listen on an interface reachable from Docker while restricting access to the local host and Docker network. Confirm the connection with the check below before importing embeddings.

```bash
dc() { docker compose --env-file .env.compose -p ai-property-portfolio "$@"; }
dc config --quiet
dc build backend
dc up -d --wait postgres backend frontend n8n
curl -fsS http://127.0.0.1:38000/health
curl -fsS http://127.0.0.1:38501/_stcore/health
curl -fsS http://127.0.0.1:35678/healthz/readiness
dc exec -T backend python -c 'import os; from urllib.request import urlopen; print(urlopen(os.environ["OLLAMA_BASE_URL"].rstrip("/") + "/api/tags", timeout=5).status)'
```

The one-shot migration service creates the schema on startup. Verify the head with `dc run --rm --no-deps migrate python -m alembic current`. The P6 revision is `e14d98d92b61`. The image includes the fixture CSV and PDFs. Run the existing importer against the Sandbox named volume to load the catalog and build the document embeddings:

```bash
(
  set -euo pipefail
  id=$(dc ps -q postgres)
  test -n "$id"
  test "$(docker inspect "$id" --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}')" = ai-property-portfolio_postgres_data
  dc exec -T backend python -m scripts.import_postgres --only all --rebuild-document-index
)
```

### Prepare the Mailpit configuration

Before confirming an enquiry, set the following in the private `.env.compose`. Use a fixed UTC activation timestamp from `date -u +%Y-%m-%dT%H:%M:%SZ` and keep it across restarts. Generate a separate URL-safe demo password for the Email Worker and use the same password in the PostgreSQL role setup below.

```dotenv
EMAIL_NOTIFICATIONS_ENABLED=1
EMAIL_ACTIVATION_UTC=
EMAIL_SENDER=agent@example.test
EMAIL_RECIPIENT=staff@example.test
EMAIL_DATABASE_URL=postgresql+psycopg://property_email_worker:REPLACE_WITH_DEMO_PASSWORD@postgres/property_agent
EMAIL_GMAIL_LIVE_TEST=0
```

Fill the blank cutoff, replace the password placeholder and match the database name to `POSTGRES_DB`. Keep all private values out of Git. Apply the flag to the backend and start the loopback Mailpit UI, leaving both workers stopped.

```bash
dc up -d --wait backend frontend
dc --profile email up -d --wait mailpit
```

Open Mailpit at `http://127.0.0.1:38025`. A fresh inbox is empty. The default demonstration uses the base Compose file and sends only to Mailpit.

## 1. Search properties

Open Streamlit at `http://127.0.0.1:38501`. A fresh demo uses local Qwen by default. The provider is an administrator setting. The customer-facing Gemini toggle grants consent to cloud processing when Gemini is active. Leave it off for the local demo. Ask “List available Selangor property IDs costing RM350000 or less.” The bundled catalog returns P014. P018 is reserved and stays outside this search. The catalog API is also available at `http://127.0.0.1:38000/docs`.

## 2. Ask a document-grounded question

Ask “Are pets allowed at P001? Cite the filename and page.” The supporting rule allows pets with written management approval and is on page 1 of `P001_house_rules.pdf`. Ask the same question for P002 and verify that the answer follows P002's rule prohibiting pets. P022 has no supporting pet policy.

## 3. Prepare and confirm an enquiry

Select P022 in **Property Enquiry**. Use a made-up name such as `Demo Customer`, the fictitious demo number `0000000000`, and **Synthetic viewing enquiry** as the message. Select **Review Enquiry**, check the draft, grant consent, and select **Confirm & Submit**. Record the displayed lead ID. Keep both workers stopped until the webhook and database roles are configured. Mailpit remains empty during review and while the event waits for processing.

## 4. Verify the lead and event

Open PostgreSQL in the Sandbox service. Replace `PASTE_DEMO_LEAD_ID_HERE` with the displayed ID. The queries show only identifiers and workflow status.

```bash
dc exec postgres sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

```sql
SELECT lead_id, property_id FROM leads WHERE lead_id = 'PASTE_DEMO_LEAD_ID_HERE';
SELECT event_id, delivery_status, attempts FROM outbox_events
WHERE aggregate_id = 'PASTE_DEMO_LEAD_ID_HERE';
```

Before enabling the worker, expect one lead and a PENDING event. Exit with `\q`.

## 5. Deliver the event and verify the n8n task

Provision the two dedicated logins from the Sandbox PostgreSQL session, using a private demo password at the prompt:

```sql
CREATE ROLE property_follow_up_n8n LOGIN;
\password property_follow_up_n8n
GRANT USAGE ON SCHEMA public TO property_follow_up_n8n;
GRANT EXECUTE ON FUNCTION public.process_lead_follow_up(text, text, text, text)
TO property_follow_up_n8n;
CREATE ROLE property_email_worker LOGIN;
\password property_email_worker
```

Use the password from the private email database URL at the Email Worker password prompt. Exit with `\q`. Apply the worker's restricted grants from the repo root.

```bash
dc exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < docker/postgres/email-worker-grants.sql
```

Open n8n at `http://127.0.0.1:35678`, create the local owner, and import [the workflow](../automation/n8n_workflows/lead_created_follow_up.json). In **LeadCreated Webhook**, select a Header Auth credential named as desired, with header `X-Webhook-Secret` and the same value as `N8N_WEBHOOK_SECRET`. In **Persist or Verify Follow-up**, select a PostgreSQL credential with host `property-db`, port `5432`, the configured database name, and the dedicated login. The isolated local setup uses SSL disabled for this connection. Publish the workflow before starting the worker.

```bash
dc --profile automation up -d --wait worker
dc --profile email up -d --wait email-worker
dc --profile automation --profile email ps
```

Check the same event again in PostgreSQL. Expect DELIVERED and exactly one task:

```sql
SELECT o.event_id, o.delivery_status, o.attempts, t.task_id, t.status AS task_status
FROM outbox_events AS o
LEFT JOIN follow_up_tasks AS t ON t.event_id = o.event_id
WHERE o.aggregate_id = 'PASTE_DEMO_LEAD_ID_HERE';
```

In Mailpit, open **Follow-up task ready for a confirmed property enquiry** and match the synthetic lead and property in the body and the event ID in the Message-ID header. The inbox should contain one message for the lead. The email is eligible once the task is committed, independently of when the Outbox Worker stores the ACK. For protocol and Gmail evidence, see the [email guide](EMAIL_DEMO.md).

## 6. Demonstrate admin ingestion

```bash
dc exec backend python -m backend.create_sandbox_admin
```

Enter a local account name and a password of at least 14 characters. Open **Administration** from the Streamlit sidebar and sign in. Add a synthetic property using an ID absent from the catalog. For CSV, copy the header and one row from [the synthetic fixture](../data/synthetic_properties.csv), change the ID to another unused value, and upload the UTF-8 file. Select **Preview CSV**, then **Confirm Import**. Check the created count in the UI and verify the new ID via `GET /properties/{property_id}`. Log out when finished.

## 7. Complete the follow-up as staff

Create a separate employee account using `dc exec backend python -m backend.create_sandbox_admin --role staff`. In the Streamlit sidebar open **Staff Dashboard** and sign in. Find the synthetic lead in **Leads**, then locate its task in **Follow-up tasks**. Select **Start task**, refresh, select **Complete task**, and refresh again. Verify COMPLETED, the employee username, and the update timestamp. **Automation** should show Delivered and link the event to the task. In **Email Notifications**, filter for **SMTP accepted** and inspect the associated event, lead and task. Task completion does not change the stored SMTP outcome. See the [metric definitions](STAFF.md).

An administrator can inspect the configured provider under **Administration → Model settings**. See [model setup](MODEL_SETTINGS.md) for a controlled cloud evaluation.

Stop the Sandbox while preserving its named volumes:

```bash
dc --profile automation --profile email stop
```

## Verification

The development milestone was tested with PostgreSQL, real n8n and Compose enabled. The 300-test result, prior manual browser acceptance and one controlled external Gmail test are separate from the public-candidate run below.

The public candidate passed **300 tests with zero failures and zero skips** with PostgreSQL, Compose and the pinned n8n image enabled. A separate fresh Compose run used unique project identifiers and loopback ports to preserve existing installations. The public image applied Alembic `e14d98d92b61` and its container-based importer wrote 24 synthetic listings, six PDFs and six BGE-M3 chunks. Real Qwen answered P022's price and cited `P001_house_rules.pdf`, page 1, using real retrieval.

In Chromium, the confirm button stayed disabled until consent, and Mailpit was empty at preview. Confirmation produced one Lead and one PENDING event, with no task or notification while the workers were stopped. Starting the workers produced one committed task, one DELIVERED event and one SMTP-accepted Mailpit message. The staff interface showed the linked notification and let the synthetic employee complete the task. The task update persisted with the actor and timestamp. Repeating the same confirmation and authenticated webhook and restarting the Email Worker retained one lead, event, task, notification and message. Gmail was disabled throughout this public validation.

To repeat the full public suite, install `requirements.txt` in a Python 3.12 environment with Docker, Compose and OpenSSL available. Build the public branch image and point `DATABASE_URL` to a disposable PostgreSQL/pgvector server using a role that can create test databases and test roles. Publish that disposable server only on loopback and set `N8N_TEST_PG_CONTAINER` to its Docker container name. Never use a database containing business records.

```bash
docker build -t ai-property-portfolio-app:p6-test .
RUN_POSTGRES_TESTS=1 RUN_COMPOSE_TESTS=1 RUN_N8N_TESTS=1 \
PRESERVE_TEST_VOLUMES=1 COMPOSE_TEST_APP_IMAGE=ai-property-portfolio-app:p6-test \
N8N_TEST_PG_CONTAINER="$TEST_PG_CONTAINER" N8N_TEST_IMAGE="$(awk '/image: docker.n8n.io/{print $2; exit}' compose.yaml)" \
python -m pytest -q -rs
```

## P6 recording script

Allow about three minutes. Use a fresh synthetic Compose project with a published n8n workflow, an authorized staff account and [Mailpit enabled](EMAIL_DEMO.md#enable-in-a-fresh-synthetic-compose-project). Start the Outbox and Email Workers before recording, and leave the Gmail overlay off. Use an empty Mailpit inbox and record only the application windows.

| Step | Action and expected result | Recommended capture |
| --- | --- | --- |
| 1. Search | Ask “List available Selangor property IDs costing RM350000 or less.” Show P014 in the result. | Customer chat and structured results |
| 2. Ground the answer | Ask “Are pets allowed at P001? Cite the filename and page.” Show the written-approval condition and the page-one citation. | Answer and source card together |
| 3. Confirm a synthetic enquiry | Choose P001, use `Demo Alex` and `0000000000`, then select **Review Enquiry**. Show the consent control. Tick it and click **Confirm & Submit**. | Preview before consent, then the success screen with the synthetic lead reference |
| 4. Verify automation | In a separate staff session, find the lead and matching PENDING task. Locate the DELIVERED event in **Automation**. | Staff event linked to its task |
| 5. Show the email | Open Mailpit and show one message for this lead. Show the lead and property references in the body. The Message-ID header carries the event ID. | Mailpit message using the synthetic `example.test` recipient |
| 6. Monitor outcomes | In **Email Notifications**, select **SMTP accepted** and open the matching notification. Explain that this is SMTP acceptance. | Notification detail associated with the event, lead and task |
| 7. Complete the task | In **Follow-up tasks**, start and complete the task. Refresh to show COMPLETED, the actor and timestamp. | Task detail after completion |

For the failure-handling segment, use the existing [notification overview](assets/p605-email-overview.png) and [UNKNOWN detail](assets/p605-email-unknown.png). Label both as browser captures from seeded synthetic dashboard states. The recording shots in the table are capture recommendations. Keep the password manager, configuration files, private mailbox, and n8n credential editor out of the recording.

**Short Gmail evidence narration.** “Mailpit keeps the demo local. In a separate authorized Gmail test, the Worker verified STARTTLS, Gmail returned 250, and the mailbox owner confirmed exactly one synthetic email arrived. The original Avast interception failure remains recorded. An ambiguous SMTP outcome requires manual verification.” Show the [sanitized test record](EMAIL_DEMO.md#recorded-gmail-acceptance) for this segment.
