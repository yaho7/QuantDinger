CREATE TABLE IF NOT EXISTS qd_schwab_reminders (
    user_id BIGINT PRIMARY KEY REFERENCES qd_users(id) ON DELETE CASCADE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    hours TEXT NOT NULL DEFAULT '[24,2]'
);
CREATE TABLE IF NOT EXISTS qd_schwab_deliveries (
    user_id BIGINT REFERENCES qd_users(id) ON DELETE CASCADE,
    deadline BIGINT NOT NULL,
    hours INTEGER NOT NULL,
    channel VARCHAR(32) NOT NULL,
    PRIMARY KEY (user_id, deadline, hours, channel)
);
