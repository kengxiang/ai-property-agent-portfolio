-- Run as the migration owner after creating the dedicated LOGIN role.
GRANT USAGE ON SCHEMA public TO property_email_worker;
GRANT SELECT (event_id, event_type, aggregate_id, payload, created_at)
    ON public.outbox_events TO property_email_worker;
GRANT SELECT (event_id, lead_id, property_id, task_type)
    ON public.follow_up_tasks TO property_email_worker;
GRANT SELECT, INSERT ON public.email_notifications TO property_email_worker;
GRANT UPDATE (status, attempts, next_attempt_at, lease_expires_at, claim_token, accepted_at, last_error)
    ON public.email_notifications TO property_email_worker;
