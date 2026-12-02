-- 台架参考按编号撤回：撤回台账、判分参考溯源、配案停签与已借标注、重算任务去重。

-- 撤回台账：一个参考编号最多撤回一次，撤回操作本身幂等。
CREATE TABLE reference_withdrawals (
    ref text PRIMARY KEY REFERENCES pressure_references(ref),
    profile text NOT NULL,
    load_state text NOT NULL CHECK (load_state IN ('empty','loaded')),
    reason text,
    withdrawn_by text NOT NULL REFERENCES users(username),
    withdrawn_at timestamptz NOT NULL DEFAULT now()
);

-- 每次判分实际使用的参考编号（与 pressure_fits 同主键，重算时整体覆盖）。
ALTER TABLE pressure_fits ADD COLUMN used_refs text[] NOT NULL DEFAULT '{}';

-- 未借配案的停签记录：存在 cleared_at IS NULL 的行即停签；重算通过后清除。
CREATE TABLE fitting_sign_holds (
    fitting text PRIMARY KEY REFERENCES seat_fittings(code),
    reason text NOT NULL CHECK (reason IN ('reference_withdrawn','reference_usage_unknown')),
    withdrawn_refs text[] NOT NULL DEFAULT '{}',
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    opened_at timestamptz NOT NULL DEFAULT now(),
    opened_by text REFERENCES users(username),
    cleared_at timestamptz,
    cleared_by text
);
CREATE INDEX fitting_sign_holds_open ON fitting_sign_holds(fitting) WHERE cleared_at IS NULL;

-- 受影响的已借配案：保留原判 pressure_fits 与借单 pad_loans，仅注明被撤回的参考。
CREATE TABLE fitting_reference_notes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fitting text NOT NULL REFERENCES seat_fittings(code),
    ref text NOT NULL REFERENCES pressure_references(ref),
    kind text NOT NULL CHECK (kind IN ('withdrawn_reference_used','withdrawn_reference_unverified')),
    note text NOT NULL,
    created_by text REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (fitting, ref)
);
CREATE INDEX fitting_reference_notes_fitting ON fitting_reference_notes(fitting);

-- 重算任务去重键：同一配案同时只允许一个排队中的撤回重算任务。
ALTER TABLE jobs ADD COLUMN dedup_key text;
CREATE UNIQUE INDEX jobs_dedup_queued ON jobs(dedup_key)
    WHERE dedup_key IS NOT NULL AND status = 'queued';
