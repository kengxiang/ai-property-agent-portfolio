# Staff enquiry email demo and evidence

The optional Email Worker reads committed follow-up tasks that match eligible `LeadCreated` events by event, lead, property and task type. The original event must be at or after the fixed UTC cutoff, even if a historical task is created later. The email path can run once the task commits, including when the outbox has yet to record the webhook acknowledgement. Lead persistence and the n8n transaction and ACK retain their existing rules. Mailpit is the default when notifications are enabled. The Staff Dashboard shows sanitized email status. A separate controlled Gmail overlay remains disabled by default.

## Enable in a fresh synthetic Compose project

1. Use the isolated Compose setup in [public demo setup](DEMO.md#start-and-seed-the-sandbox). Choose a new project name, a new private environment file and free loopback ports. Initialize PostgreSQL and seed synthetic properties. Avoid the existing Sandbox or Live project and their volumes.
2. Build the application image from this branch and start `backend` so that Alembic applies the migration. In a PostgreSQL session in that isolated project, create the dedicated role as the migration owner.

   ```sql
   CREATE ROLE property_email_worker LOGIN;
   \password property_email_worker
   ```

   Apply the limited grants to the same database with the project's Compose command (`dc`).

   ```bash
   dc exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < docker/postgres/email-worker-grants.sql
   ```

3. Set `EMAIL_NOTIFICATIONS_ENABLED=1`. Set `EMAIL_ACTIVATION_UTC` to a fixed UTC instant in `YYYY-MM-DDTHH:MM:SSZ` format, before confirming the test enquiry. Keep this value across restarts. Events older than it are ignored. Configure `EMAIL_DATABASE_URL` with the dedicated role, the Compose host `postgres`, and the isolated database. Percent-encode any special characters in the private password. Set `EMAIL_SENDER=agent@example.test` and `EMAIL_RECIPIENT=staff@example.test`. Only a single synthetic address under `example.test` is accepted for each setting.
4. Run `dc --profile email up -d email-worker`. It starts Mailpit with container-only SMTP and a loopback web interface. Open `http://127.0.0.1:38025` or the configured `COMPOSE_MAILPIT_PORT`. Mailpit has no external relay or forwarding configuration.
5. Keep the existing Outbox Worker stopped at first. Prepare and explicitly confirm one synthetic enquiry, then verify the lead and event exist while the notification table and Mailpit remain empty. Configure n8n and start the existing Outbox Worker. Once the matching follow-up task commits, check Mailpit for **Follow-up task ready for a confirmed property enquiry**. Replay the same synthetic confirmation and restart the Email Worker to check there is still one notification and one message.

For a read-only database check in the synthetic project:

```sql
SELECT event_id, status, attempts, accepted_at, last_error
FROM email_notifications ORDER BY created_at DESC LIMIT 10;
```

## States and recovery

`PENDING` and due `RETRY` are eligible for a claim. The worker records `CLAIMED` in a short transaction and prepares the SMTP envelope. It commits `SENDING` with a current lease and token before issuing SMTP DATA. A final SMTP 250 permits the fenced `ACCEPTED` update. Acceptance means the SMTP server accepted responsibility. It does not establish inbox delivery.

Definite temporary failures use bounded retries. Permanent failures or exhausted retries become `FAILED`. An expired pre-DATA claim can be reclaimed within its remaining attempt budget. A missing or malformed reply after SMTP DATA begins, or an expired `SENDING` lease, is recorded as `UNKNOWN`. A valid final 250 followed by a failed database write leaves `SENDING` in PostgreSQL until lease recovery can record `UNKNOWN`. The worker does not resend `UNKNOWN`. The stable Message-ID helps reconcile Mailpit with PostgreSQL and does not guarantee SMTP deduplication. Compare the message store with the notification before any manual decision. Keep the record unchanged if delivery cannot be established.

PostgreSQL and SMTP do not share a transaction. The worker checks the current claim and lease before entering `SENDING` and applies a local monotonic deadline to socket operations. Expiration can still overlap an in-flight socket write or a server-side accept. A peer that sends bytes slowly can prolong a buffered read beyond a single timeout interval. The database fence still rejects late state updates. A process exit between the durable state change and the first SMTP byte can also make an unsent notification look uncertain. Recovery fences database updates and holds expired submissions as `UNKNOWN`.

To roll back, stop the email worker with `dc --profile email stop email-worker` and set `EMAIL_NOTIFICATIONS_ENABLED=0`. Mailpit may also be stopped. Keep the migration and notification records for investigation. Resume only with the original activation cutoff. The original Outbox Worker and n8n workflow can remain active in the isolated project.

## Tests

Build the branch image with a unique test tag. Set `COMPOSE_TEST_APP_IMAGE` to that tag and use `RUN_COMPOSE_TESTS=1` to run `tests/test_compose_integration.py`. The suite creates isolated projects and checks that Mailpit stays empty before the follow-up task exists. It invokes the n8n webhook without recording the ACK in the outbox, then verifies SMTP acceptance. It also stops the test Mailpit service for one real SMTP connection failure, checks that the webhook still acknowledges the task, and restores Mailpit. The original Outbox Worker can then record the ACK. Duplicate callbacks and worker restarts leave one task and one message. With `RUN_POSTGRES_TESTS=1` and a disposable PostgreSQL database, `tests/test_email_worker.py` covers discovery, configuration, fencing, concurrency and notification state transitions.


## P6-04 failure verification

Run the following from the feature worktree against a disposable PostgreSQL database:

```bash
RUN_POSTGRES_TESTS=1 python -m pytest -q -s tests/test_email_smtp_recovery.py
```

The tests run a small SMTP service bound to an ephemeral loopback port. They count socket sessions, DATA submissions and messages stored by the test server separately from the worker's persisted attempt count. They cover refusal before connection, explicit temporary and permanent replies, exhausted retries, and a server that stores the message before dropping or corrupting its final response. A PostgreSQL trigger rejects the acceptance update after a real SMTP 250. Separate child processes exit after `CLAIMED` or `SENDING` and the tests recover expired records with two competing workers. Isolated tests advance persisted retry or lease clocks to avoid waiting for wall-clock expiry. All cases check business records, and a restart test leaves both `ACCEPTED` and `UNKNOWN` terminal.

**Permanent regression guardrail.** Python's SMTP reply parser can accept a numeric prefix on an invalid line or surface a client-generated 500 for an oversized reply. Either shortcut can misclassify the outcome after DATA. The Worker validates complete reply syntax, consistent multiline reply codes and size limits. The loopback tests include ordinary malformed replies, a malformed positive 250 prefix and an oversized final line. Each case retains `UNKNOWN` after the test server captures the message.

The Compose and n8n integration tests exercise the actual existing n8n webhook and normal Mailpit acceptance. The fault-injection SMTP service is only a test fixture and is never deployed.

## P6-05 staff monitoring

Open **Staff Dashboard → Email Notifications** as STAFF or ADMIN. The list is read-only. Use the status filter and page control, then select a record to inspect its stable Message-ID and related event, Lead and follow-up task IDs. In **Automation**, select an event and choose **Check related email** to distinguish an existing queued or processing notification from a missing record. If the configured email flag is off and no row exists, the dashboard reports that email automation is disabled. Historical notifications remain visible. The flag describes configuration and does not probe worker liveness or Mailpit.

All metrics use the entire persisted notification table. There is no rolling time window, and list filters do not change the totals.

| Metric | Definition |
|---|---|
| Total | All persisted notification rows |
| Accepted, pending, retrying, failed and unknown | Count each matching status |
| Processing | Count CLAIMED and SENDING |
| SMTP acceptance rate | ACCEPTED / (ACCEPTED + FAILED), shown as N/A for a zero denominator. UNKNOWN and unresolved states are excluded. |
| Average notification latency | Mean `accepted_at - created_at` in seconds for ACCEPTED rows, including retry wait. N/A without accepted rows. This begins at notification creation and excludes the time from lead confirmation to task creation and discovery. |

SMTP acceptance indicates an acknowledgement from the SMTP service. UNKNOWN requires manual verification of the Message-ID against the test or provider mailbox. The UI provides no resend action.

### Read-only API

All routes require the existing STAFF or ADMIN bearer session and return `Cache-Control: no-store`.

- `GET /staff/email-notifications/overview` returns the configured email flag, total, seven persisted status counts, acceptance rate as a ratio from 0 to 1, and mean latency in seconds. Unavailable ratios or means are JSON null.
- `GET /staff/email-notifications?status=UNKNOWN&limit=25&offset=0` returns rows sorted by latest creation timestamp, then notification ID. Status is optional. Limit is 1–100 and offset is 0–100000. Each row contains the notification, event, lead and nullable matching task ID, type, status, attempts, creation, acceptance and retry timestamps, allowlisted error summary, and validated Message-ID.
- `GET /staff/events/{event_id}/email-notification` returns the configured flag and the staff enquiry notification, or null for a known LeadCreated event without a notification. An unknown event returns 404.

The API omits customer data, sender and recipient snapshots, raw errors, SMTP settings, payloads and claim tokens.

The browser captures below use seeded synthetic records in a separate Compose project. They show 9 notifications, 2 accepted, 2 pending, 2 processing, 1 retrying, 1 failed and 1 unknown. The accepted rows have synthetic latencies of 10 and 20 seconds.

- [Email notification overview](assets/p605-email-overview.png)
- [UNKNOWN filter and notification detail](assets/p605-email-unknown.png)

## P6-07 controlled Gmail test

Mailpit remains the default. The Gmail overlay uses the same Email Worker with a one-shot command and enables only authenticated STARTTLS at `smtp.gmail.com:587`. Gmail mode requires the explicit live-test flag, the dedicated `property_agent_gmail_test` database, one exact event ID, and a single configured recipient present in the test mailbox allowlist. The original activation cutoff still applies. A stored Mailpit notification cannot be claimed or converted by Gmail mode. The Gmail template adds a test label and includes only synthetic references.

### Prepare credentials locally

Use a dedicated personal Gmail test account for the sender and a Gmail inbox you control for the recipient. Enable 2-Step Verification and create a dedicated [Google app password](https://myaccount.google.com/apppasswords) if the account permits it. Policies such as Advanced Protection can make app passwords unavailable. [Google app-password guidance](https://support.google.com/accounts/answer/185833) · [Gmail SMTP settings](https://developers.google.com/workspace/gmail/imap/imap-smtp)

Run the following in Bash from the public repository root. The private directory and base `compose.env` belong to the separate local test project. The command reads only the new app password you enter and writes it to a private file. Keep the value outside Git, this conversation, screenshots, Compose environment variables, and shell command arguments.

```bash
test_dir="$HOME/projects/ai-property-agent-p607-local"
test -d "$test_dir"
(
  umask 077
  read -r -s -p 'Dedicated Gmail app password: ' smtp_secret
  printf '\n'
  printf '%s\n' "$smtp_secret" > "$test_dir/gmail-app-password"
  unset smtp_secret
)
chmod 600 "$test_dir/gmail-app-password"
```

Edit the private `$test_dir/gmail.env` template with the keys below. Replace the mailbox placeholders with the dedicated mailboxes. Set the fixed UTC cutoff to a time **before** the one new synthetic confirmation, and keep that cutoff for the whole test. Leave the flag off and the event ID blank until the live test is explicitly authorized. The live overlay definition uses a mounted secret file, so the Gmail app password itself does not appear in the worker's environment or Compose rendering.

```dotenv
EMAIL_GMAIL_LIVE_TEST=0
EMAIL_SENDER=
EMAIL_RECIPIENT=
EMAIL_GMAIL_TEST_ALLOWLIST=
EMAIL_ACTIVATION_UTC=
EMAIL_GMAIL_TEST_EVENT_ID=
```

### After separate authorization

Use only the prepared `ai-property-gmail-test` project. Check that the Lead, LeadCreated, task and email counts are zero before confirming the synthetic enquiry. The backend URL is stored in the private directory. Confirm exactly one newly prepared synthetic P001 enquiry with a fresh idempotency key, then check that the existing Outbox Worker and n8n committed one task. Set `EMAIL_GMAIL_TEST_EVENT_ID` to that exact LeadCreated ID and `EMAIL_GMAIL_LIVE_TEST=1` in the private `gmail.env`.

Run the worker once. Pass only the secret's path to Compose. The local UID/GID lets the container read the 0600 file without running as root. `--no-deps` uses the already running isolated database and leaves Mailpit off.

```bash
GMAIL_APP_PASSWORD_HOST_FILE="$test_dir/gmail-app-password" \
GMAIL_LOCAL_UID="$(id -u)" GMAIL_LOCAL_GID="$(id -g)" \
EMAIL_NOTIFICATIONS_ENABLED=1 \
docker compose --env-file "$test_dir/compose.env" --env-file "$test_dir/gmail.env" \
  -p ai-property-gmail-test -f compose.yaml -f compose.gmail-test.yaml \
  --profile gmail-test run --rm --no-deps email-worker
```

Inspect the isolated database for one Lead, one LeadCreated, one task and one email notification. Verify the notification's SMTP status. If it is `UNKNOWN`, check the recipient inbox using its Message-ID and do not resend. After `ACCEPTED`, the test inbox owner must independently confirm exactly one receipt. SMTP acceptance alone cannot establish receipt.

### Recorded Gmail acceptance

The first isolated test stopped before authentication or message submission. Windows and the Docker image received a certificate issued by Avast Mail Shield. The Docker trust store rejected the self-signed Avast root with OpenSSL verification error 19. The notification remains FAILED with one attempt.

WSL directly received Google's chain. Windows and Docker received the same Avast root fingerprint. Windows' trust store included that root and the Worker trust store excluded it. After the operator temporarily disabled outbound SMTP scanning and a subsequent Docker probe confirmed it was no longer intercepting this path, a credential-free check in the same Docker image and network verified Google's certificate chain, the `smtp.gmail.com` hostname and TLS 1.3. Post-STARTTLS EHLO returned 250. A separately authorized fresh P001 enquiry produced one lead, one DELIVERED LeadCreated event, one committed PENDING follow-up task and one ACCEPTED notification on its first attempt. Gmail returned 250 after message submission. The test mailbox owner confirmed receipt of exactly one message. The earlier FAILED row was preserved and its full-row checksum matched after the test. Certificate and hostname verification stayed enabled, and no CA was added to the Worker trust store.

The project owner separately completed manual browser acceptance in the isolated Mailpit environment. The dashboard screenshots above use seeded synthetic states. The single external Gmail receipt is separate from the browser test, dashboard fixtures and loopback SMTP failure cases.

### Disable and revoke

Return `EMAIL_GMAIL_LIVE_TEST` to `0`. The Gmail service runs once and is not automatically restarted. Keep the test notification rows for verification. Stop the isolated project with `docker compose --env-file "$test_dir/compose.env" -p ai-property-gmail-test down` to preserve its volumes. Revoke the dedicated app password on [Google App Passwords](https://myaccount.google.com/apppasswords), then remove the local private password file. Docker host administrators and users with file access can read mounted secrets. Treat the dedicated account and secret as local test material.
