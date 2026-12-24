-- Run after schema.sql. Configure meeting_worker_url and meeting_worker_secret in Vault.
CREATE EXTENSION IF NOT EXISTS pg_cron;
CREATE EXTENSION IF NOT EXISTS pg_net;

ALTER TABLE public.app_lock ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.meetings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.media_cleanup ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.login_attempts ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.app_lock, public.meetings, public.attempts,
    public.media_cleanup, public.login_attempts FROM anon, authenticated;

INSERT INTO storage.buckets (id, name, public, file_size_limit)
VALUES ('meeting-media', 'meeting-media', false, 50000000)
ON CONFLICT (id) DO UPDATE SET public = false, file_size_limit = 50000000;

CREATE OR REPLACE FUNCTION public.wake_meeting_worker()
RETURNS void
LANGUAGE plpgsql
SET search_path = ''
AS $$
DECLARE
    worker_url text;
    worker_secret text;
BEGIN
    SELECT decrypted_secret INTO worker_url
        FROM vault.decrypted_secrets WHERE name = 'meeting_worker_url';
    SELECT decrypted_secret INTO worker_secret
        FROM vault.decrypted_secrets WHERE name = 'meeting_worker_secret';
    IF worker_url IS NOT NULL AND worker_secret IS NOT NULL THEN
        PERFORM net.http_post(
            url := worker_url,
            headers := jsonb_build_object('Authorization', 'Bearer ' || worker_secret),
            body := '{}'::jsonb,
            timeout_milliseconds := 305000
        );
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION public.wake_meeting_worker() FROM PUBLIC, anon, authenticated;

CREATE OR REPLACE FUNCTION public.wake_on_meeting_stage()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = ''
AS $$
BEGIN
    IF NEW.status = 'processing' AND NEW.lease_until = 0
        AND (NEW.stage <> OLD.stage OR NEW.status <> OLD.status)
    THEN
        PERFORM public.wake_meeting_worker();
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION public.wake_on_meeting_stage() FROM PUBLIC, anon, authenticated;

DROP TRIGGER IF EXISTS wake_on_meeting_stage ON public.meetings;
CREATE TRIGGER wake_on_meeting_stage AFTER UPDATE ON public.meetings
FOR EACH ROW EXECUTE FUNCTION public.wake_on_meeting_stage();

-- PostgreSQL keeps the durable state. An unsuccessful notification is retried by Cron.
SELECT cron.schedule('meeting-worker-recovery', '* * * * *', $cron$
    SELECT public.wake_meeting_worker()
    WHERE EXISTS (
        SELECT 1 FROM public.meetings
        WHERE (status = 'processing' AND lease_until <= extract(epoch FROM now()))
           OR created <= extract(epoch FROM now()) - 2592000
           OR (status = 'uploading' AND created <= extract(epoch FROM now()) - 7500)
           OR (status = 'error' AND updated <= extract(epoch FROM now()) - 86400
               AND (source_bytes > 0 OR audio_status = 'temporary'))
    ) OR EXISTS (
        SELECT 1 FROM public.media_cleanup WHERE due <= extract(epoch FROM now())
    );
$cron$);

SELECT cron.schedule('meeting-ledger-cleanup', '10 22 * * *', $cron$
    DELETE FROM public.login_attempts WHERE reset_at < extract(epoch FROM now()) - 3600;
    DELETE FROM public.attempts WHERE meeting_id IS NULL AND state = 'settled'
        AND day < to_char(timezone('Europe/Moscow', now()), 'YYYY-MM-DD');
$cron$);
