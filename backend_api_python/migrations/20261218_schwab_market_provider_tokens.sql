-- Encrypted deployment-wide OAuth token store for market data providers (e.g. Charles Schwab).
CREATE TABLE IF NOT EXISTS qd_market_provider_tokens (
    provider VARCHAR(64) PRIMARY KEY,
    encrypted_blob TEXT NOT NULL,
    access_expires_at TIMESTAMPTZ,
    refresh_expires_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
