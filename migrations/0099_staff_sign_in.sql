-- Staff access, sealed TOTP secrets and two-factor sign-in (docs/design-sign-in.md §6).

CREATE TYPE public.staff_access_state AS ENUM ('given', 'ended');

-- Append-only: the highest number holds.
CREATE TABLE public.staff_access (
    person_id uuid NOT NULL REFERENCES public.person (id),
    number integer NOT NULL CHECK (number >= 1),
    state public.staff_access_state NOT NULL,
    changed_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (person_id, number)
);

CREATE TRIGGER staff_access_append_only
    BEFORE DELETE OR UPDATE ON public.staff_access
    FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Sealed RFC 6238 TOTP secret per staff person; `last_used_step` prevents replay
-- within the acceptance window.
CREATE TABLE public.staff_totp (
    person_id uuid PRIMARY KEY REFERENCES public.person (id),
    secret_sealed bytea NOT NULL,
    sealed_with integer NOT NULL CHECK (sealed_with >= 1),
    enrolled_at timestamp with time zone NOT NULL,
    last_used_step bigint
);

-- Counts for the day's limit; older ones go as the person asks for another.
CREATE TABLE public.staff_sign_in_code (
    id uuid PRIMARY KEY,
    person_id uuid NOT NULL REFERENCES public.person (id),
    code text NOT NULL CHECK (code ~ '^[0-9]{6}$'),
    wrong_answers integer NOT NULL CHECK (wrong_answers BETWEEN 0 AND 3),
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL CHECK (expires_at > created_at),
    used_at timestamp with time zone
);

CREATE INDEX staff_sign_in_code_person ON public.staff_sign_in_code (person_id);

-- Separate from merchant `sign_in_session`: a staff session requires both email code
-- and TOTP, so a 1-factor merchant session can never open staff pages.
CREATE TABLE public.staff_session (
    token_sha256 bytea PRIMARY KEY CHECK (length(token_sha256) = 32),
    person_id uuid NOT NULL REFERENCES public.person (id),
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL CHECK (expires_at > created_at)
);

CREATE INDEX staff_session_person ON public.staff_session (person_id);
