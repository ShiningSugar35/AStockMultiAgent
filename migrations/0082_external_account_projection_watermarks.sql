CREATE TABLE external_account_commit (
    account_id TEXT NOT NULL REFERENCES external_account(account_id),
    commit_seq INTEGER NOT NULL CHECK (commit_seq > 0),
    event_id TEXT NOT NULL UNIQUE REFERENCES external_account_event(event_id),
    PRIMARY KEY (account_id, commit_seq)
);

INSERT INTO external_account_commit(account_id,commit_seq,event_id)
SELECT account_id,ROW_NUMBER() OVER (PARTITION BY account_id ORDER BY rowid),event_id
FROM external_account_event;

CREATE TRIGGER external_account_event_commit AFTER INSERT ON external_account_event
BEGIN
    INSERT INTO external_account_commit(account_id,commit_seq,event_id)
    SELECT NEW.account_id,COALESCE(MAX(commit_seq),0)+1,NEW.event_id
    FROM external_account_commit WHERE account_id=NEW.account_id;
END;

CREATE TABLE external_account_projection_watermark (
    account_id TEXT NOT NULL REFERENCES external_account(account_id),
    projection TEXT NOT NULL,
    applied_seq INTEGER NOT NULL CHECK (applied_seq >= 0),
    as_of TEXT NOT NULL,
    PRIMARY KEY (account_id, projection)
);

-- Expected deposits are plans only. A confirmed payment has its own economic event.
CREATE TABLE external_account_inflow_plan (
    account_id TEXT NOT NULL REFERENCES external_account(account_id),
    plan_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    payload_json TEXT NOT NULL,
    PRIMARY KEY (account_id,plan_id,revision)
);
