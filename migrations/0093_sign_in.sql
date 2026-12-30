-- Who signs in to us, and to which merchants' pages (docs/design-sign-in.md).

CREATE TYPE public.merchant_access_state AS ENUM ('given', 'ended');

CREATE TABLE public.person (
    id uuid PRIMARY KEY,
    email text NOT NULL UNIQUE CHECK (email <> '' AND email = lower(email)),
    created_at timestamp with time zone NOT NULL
);

-- The highest number holds.
CREATE TABLE public.merchant_access (
    merchant_id uuid NOT NULL REFERENCES public.merchant (id),
    person_id uuid NOT NULL REFERENCES public.person (id),
    number integer NOT NULL CHECK (number >= 1),
    state public.merchant_access_state NOT NULL,
    changed_at timestamp with time zone NOT NULL,
    actor_kind public.actor_kind NOT NULL,
    actor_id text NOT NULL,
    PRIMARY KEY (merchant_id, person_id, number)
);

CREATE INDEX merchant_access_person ON public.merchant_access (person_id);

CREATE TRIGGER merchant_access_append_only BEFORE DELETE OR UPDATE ON public.merchant_access FOR EACH ROW EXECUTE FUNCTION public.refuse_change();

-- Counts for the day's limit; older ones go as the person asks for another.
CREATE TABLE public.sign_in_code (
    id uuid PRIMARY KEY,
    person_id uuid NOT NULL REFERENCES public.person (id),
    code text NOT NULL CHECK (code ~ '^[0-9]{6}$'),
    wrong_answers integer NOT NULL CHECK (wrong_answers BETWEEN 0 AND 3),
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL CHECK (expires_at > created_at),
    used_at timestamp with time zone
);

CREATE INDEX sign_in_code_person ON public.sign_in_code (person_id);

CREATE TABLE public.sign_in_session (
    token_sha256 bytea PRIMARY KEY CHECK (length(token_sha256) = 32),
    person_id uuid NOT NULL REFERENCES public.person (id),
    created_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL CHECK (expires_at > created_at)
);
