-- Public demo of the monitoring section: two sign-in accounts in the demo tenant, and its nightly reset.
-- Run as the project owner (Supabase SQL) after migration 20270102_aml_demo_tenant.sql and after
-- scripts/aml_onboard.py created the tenant "Demo bank" and scripts/aml_replay_demo.py filled it. Safe to re-run.
-- The password is public by design: it is the value of VITE_AML_DEMO_PASSWORD in the web build.
-- Replace :demo_password before running (psql -v demo_password=...).

INSERT INTO auth.users (instance_id, id, aud, role, email, encrypted_password, email_confirmed_at, raw_app_meta_data,
                        raw_user_meta_data, created_at, updated_at, confirmation_token, recovery_token,
                        email_change_token_new, email_change)
SELECT '00000000-0000-0000-0000-000000000000', gen_random_uuid(), 'authenticated', 'authenticated', u.email,
       extensions.crypt(:'demo_password', extensions.gen_salt('bf')), now(),
       '{"provider": "email", "providers": ["email"]}', '{}', now(), now(), '', '', '', ''
FROM (VALUES ('demo.analyst@aml-cycle.example'), ('demo.reviewer@aml-cycle.example')) AS u(email)
WHERE NOT EXISTS (SELECT 1 FROM auth.users x WHERE x.email = u.email);

INSERT INTO auth.identities (id, user_id, provider_id, provider, identity_data, last_sign_in_at, created_at, updated_at)
SELECT gen_random_uuid(), u.id, u.id::text, 'email',
       jsonb_build_object('sub', u.id::text, 'email', u.email, 'email_verified', true), now(), now(), now()
FROM auth.users u
WHERE u.email LIKE 'demo.%@aml-cycle.example'
  AND NOT EXISTS (SELECT 1 FROM auth.identities i WHERE i.user_id = u.id AND i.provider = 'email');

UPDATE public.tenants SET is_demo = true WHERE name = 'Demo bank';
SELECT public.aml_add_member(t.id, u.id, split_part(split_part(u.email, '@', 1), '.', 2))
FROM public.tenants t, auth.users u
WHERE t.name = 'Demo bank' AND u.email LIKE 'demo.%@aml-cycle.example';

-- A signed-in user may change their own password and email in Supabase Auth. On a shared account that would lock
-- every other visitor out, so both stay as they are.
CREATE SCHEMA IF NOT EXISTS ops;
REVOKE ALL ON SCHEMA ops FROM PUBLIC;
CREATE OR REPLACE FUNCTION ops.keep_demo_sign_in()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $fn$
BEGIN
    NEW.email := OLD.email;
    NEW.encrypted_password := OLD.encrypted_password;
    NEW.email_change := OLD.email_change;
    NEW.email_change_token_new := OLD.email_change_token_new;
    NEW.raw_user_meta_data := OLD.raw_user_meta_data;
    RETURN NEW;
END
$fn$;
DROP TRIGGER IF EXISTS trg_keep_demo_sign_in ON auth.users;
CREATE TRIGGER trg_keep_demo_sign_in BEFORE UPDATE ON auth.users
    FOR EACH ROW WHEN (OLD.email LIKE 'demo.%@aml-cycle.example') EXECUTE FUNCTION ops.keep_demo_sign_in();

SELECT public.aml_reset_demo();
SELECT cron.schedule('aml-demo-reset', '17 17 * * *', 'SELECT public.aml_reset_demo()'); -- 00:17 ICT
