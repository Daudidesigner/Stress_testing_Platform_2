"""Versioned, additive schema migrations for the account system.

The platform predates a migration tool. Rather than introduce one, every
schema change is a named list of idempotent statements recorded in the
``schema_migrations`` table: a statement that has already run is skipped, so
starting the app against either an old database or a fresh one is safe.

Rules for future work:

* append a new ``(version, description, statements)`` tuple, never edit one
  that may already have been applied;
* use ``IF NOT EXISTS`` for tables, columns and indexes;
* keep the SQL in this file, so ``schema_migrations`` and the actual schema
  cannot drift apart in separate directories.

``auth.ensure_schema`` calls :func:`apply` inside its transaction and only
then seeds the first administrator, which means a half-applied migration is
rolled back rather than leaving a database that reports a version it does not
have.
"""

MIGRATIONS = [
    (
        "001_accounts",
        "Opaque sessions and the account table",
        [
            """
            CREATE TABLE IF NOT EXISTS platform_users (
                id            SERIAL PRIMARY KEY,
                username      VARCHAR(64) NOT NULL UNIQUE,
                full_name     VARCHAR(120) NOT NULL,
                role          VARCHAR(16) NOT NULL
                              CHECK (role IN ('admin', 'analyst')),
                password_hash TEXT NOT NULL,
                is_active     BOOLEAN NOT NULL DEFAULT TRUE,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
                last_login_at TIMESTAMPTZ
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash CHAR(64) PRIMARY KEY,
                user_id    INTEGER NOT NULL
                           REFERENCES platform_users (id) ON DELETE CASCADE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                expires_at TIMESTAMPTZ NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_auth_sessions_user "
            "ON auth_sessions (user_id)",
            "CREATE INDEX IF NOT EXISTS ix_auth_sessions_expiry "
            "ON auth_sessions (expires_at)",
        ],
    ),
    (
        "002_identity_and_registration",
        "Official identity, registration review and profile fields",
        [
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS email VARCHAR(255)",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS phone VARCHAR(40)",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS institution VARCHAR(160)",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS department VARCHAR(120)",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS designation VARCHAR(120)",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS staff_id VARCHAR(64)",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS access_reason TEXT",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS approval_status VARCHAR(24) "
            "NOT NULL DEFAULT 'approved'",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS origin VARCHAR(16) "
            "NOT NULL DEFAULT 'admin'",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMPTZ",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS approved_by INTEGER "
            "REFERENCES platform_users (id) ON DELETE SET NULL",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS rejection_reason TEXT",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS avatar_path VARCHAR(255)",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS password_changed_at TIMESTAMPTZ",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ "
            "NOT NULL DEFAULT now()",
            # One official address per account, case-insensitively. The
            # partial predicate keeps the many admin-created accounts without
            # an email address legal.
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_platform_users_email "
            "ON platform_users (lower(email)) WHERE email IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS ix_platform_users_approval "
            "ON platform_users (approval_status)",
            "CREATE INDEX IF NOT EXISTS ix_platform_users_origin "
            "ON platform_users (origin)",
            # A remembered session lasts longer; these two columns explain
            # and support that without changing the token mechanism.
            "ALTER TABLE auth_sessions "
            "ADD COLUMN IF NOT EXISTS remember BOOLEAN NOT NULL DEFAULT FALSE",
            "ALTER TABLE auth_sessions "
            "ADD COLUMN IF NOT EXISTS ip VARCHAR(64)",
            "ALTER TABLE auth_sessions "
            "ADD COLUMN IF NOT EXISTS user_agent VARCHAR(255)",
        ],
    ),
    (
        "003_security_and_administration",
        "One-time tokens, recovery review, audit trail and notifications",
        [
            """
            CREATE TABLE IF NOT EXISTS auth_tokens (
                id         SERIAL PRIMARY KEY,
                user_id    INTEGER NOT NULL
                           REFERENCES platform_users (id) ON DELETE CASCADE,
                purpose    VARCHAR(32) NOT NULL
                           CHECK (purpose IN ('email_verify',
                                              'password_reset')),
                token_hash CHAR(64) NOT NULL UNIQUE,
                expires_at TIMESTAMPTZ NOT NULL,
                used_at    TIMESTAMPTZ,
                revoked_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_auth_tokens_user "
            "ON auth_tokens (user_id, purpose)",
            "CREATE INDEX IF NOT EXISTS ix_auth_tokens_expiry "
            "ON auth_tokens (expires_at)",
            """
            CREATE TABLE IF NOT EXISTS password_reset_requests (
                id               SERIAL PRIMARY KEY,
                user_id          INTEGER NOT NULL
                                 REFERENCES platform_users (id)
                                 ON DELETE CASCADE,
                email            VARCHAR(255) NOT NULL,
                note             TEXT,
                status           VARCHAR(16) NOT NULL DEFAULT 'pending'
                                 CHECK (status IN ('pending', 'approved',
                                                   'rejected', 'revoked',
                                                   'used', 'expired')),
                admin_note       TEXT,
                requested_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
                reviewed_by      INTEGER
                                 REFERENCES platform_users (id)
                                 ON DELETE SET NULL,
                reviewed_at      TIMESTAMPTZ,
                token_id         INTEGER
                                 REFERENCES auth_tokens (id)
                                 ON DELETE SET NULL,
                token_expires_at TIMESTAMPTZ,
                used_at          TIMESTAMPTZ,
                email_sent_at    TIMESTAMPTZ,
                email_error      TEXT,
                ip               VARCHAR(64),
                user_agent       VARCHAR(255)
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_password_resets_status "
            "ON password_reset_requests (status, requested_at)",
            "CREATE INDEX IF NOT EXISTS ix_password_resets_user "
            "ON password_reset_requests (user_id)",
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id            BIGSERIAL PRIMARY KEY,
                actor_user_id INTEGER
                              REFERENCES platform_users (id)
                              ON DELETE SET NULL,
                actor_label   VARCHAR(255),
                action        VARCHAR(64) NOT NULL,
                target_user_id INTEGER
                              REFERENCES platform_users (id)
                              ON DELETE SET NULL,
                target_label  VARCHAR(255),
                details       JSONB NOT NULL DEFAULT '{}'::jsonb,
                ip            VARCHAR(64),
                user_agent    VARCHAR(255),
                created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_audit_log_created "
            "ON audit_log (created_at DESC)",
            "CREATE INDEX IF NOT EXISTS ix_audit_log_action "
            "ON audit_log (action)",
            "CREATE INDEX IF NOT EXISTS ix_audit_log_target "
            "ON audit_log (target_user_id)",
            """
            CREATE TABLE IF NOT EXISTS admin_notifications (
                id              SERIAL PRIMARY KEY,
                kind            VARCHAR(48) NOT NULL,
                title           VARCHAR(180) NOT NULL,
                body            TEXT,
                link            VARCHAR(255),
                related_user_id INTEGER
                                REFERENCES platform_users (id)
                                ON DELETE SET NULL,
                created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
                read_at         TIMESTAMPTZ
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_admin_notifications_unread "
            "ON admin_notifications (created_at DESC) WHERE read_at IS NULL",
            """
            CREATE TABLE IF NOT EXISTS platform_settings (
                key        VARCHAR(64) PRIMARY KEY,
                value      TEXT NOT NULL,
                updated_by INTEGER
                           REFERENCES platform_users (id) ON DELETE SET NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS email_outbox (
                id         SERIAL PRIMARY KEY,
                to_email   VARCHAR(255) NOT NULL,
                subject    VARCHAR(255) NOT NULL,
                template   VARCHAR(64) NOT NULL,
                status     VARCHAR(16) NOT NULL DEFAULT 'queued',
                error      TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                sent_at    TIMESTAMPTZ
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_email_outbox_created "
            "ON email_outbox (created_at DESC)",
            """
            CREATE TABLE IF NOT EXISTS auth_rate_limits (
                bucket       VARCHAR(160) PRIMARY KEY,
                count        INTEGER NOT NULL DEFAULT 0,
                window_start TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
        ],
    ),
    (
        "004_admin_console",
        "Administration roles, institutions, security monitoring and MFA",
        [
            # The effective administration role sits beside the legacy
            # admin/analyst access class. Existing administrators become Super
            # Administrators; analysts remain Standard Users.
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS admin_role VARCHAR(32)",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS account_status VARCHAR(16) "
            "NOT NULL DEFAULT 'active'",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS status_reason TEXT",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS status_changed_at TIMESTAMPTZ",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS failed_login_count INTEGER "
            "NOT NULL DEFAULT 0",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS locked_until TIMESTAMPTZ",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS mfa_enabled BOOLEAN "
            "NOT NULL DEFAULT FALSE",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS mfa_version INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS mfa_pending_version INTEGER",
            "ALTER TABLE platform_users "
            "ADD COLUMN IF NOT EXISTS mfa_enabled_at TIMESTAMPTZ",
            "UPDATE platform_users SET admin_role = 'super_admin' "
            "WHERE role = 'admin' AND admin_role IS NULL",
            "UPDATE platform_users SET admin_role = NULL "
            "WHERE role = 'analyst' AND admin_role IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS ix_platform_users_admin_role "
            "ON platform_users (admin_role)",
            "CREATE INDEX IF NOT EXISTS ix_platform_users_status "
            "ON platform_users (account_status)",
            """
            CREATE TABLE IF NOT EXISTS institution_categories (
                id          SERIAL PRIMARY KEY,
                name        VARCHAR(80) NOT NULL UNIQUE,
                description VARCHAR(255),
                is_active   BOOLEAN NOT NULL DEFAULT TRUE,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS institutions (
                id            SERIAL PRIMARY KEY,
                name          VARCHAR(160) NOT NULL UNIQUE,
                code          VARCHAR(32) UNIQUE,
                category_id   INTEGER
                              REFERENCES institution_categories (id)
                              ON DELETE SET NULL,
                contact_name  VARCHAR(120),
                contact_email VARCHAR(255),
                contact_phone VARCHAR(40),
                is_active     BOOLEAN NOT NULL DEFAULT TRUE,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_institutions_active "
            "ON institutions (is_active)",
            "CREATE INDEX IF NOT EXISTS ix_institutions_category "
            "ON institutions (category_id)",
            # A starting taxonomy, fully editable on the institution screen.
            "INSERT INTO institution_categories (name, description) VALUES "
            "('Commercial Bank', 'Licensed commercial bank'), "
            "('Community Bank', 'Community bank'), "
            "('Development Bank', 'Development finance institution'), "
            "('Microfinance Bank', 'Microfinance bank'), "
            "('Foreign Bank', 'Foreign-owned or foreign branch'), "
            "('Other', 'Other authorised institution') "
            "ON CONFLICT (name) DO NOTHING",
            """
            CREATE TABLE IF NOT EXISTS security_alerts (
                id          BIGSERIAL PRIMARY KEY,
                kind        VARCHAR(48) NOT NULL,
                severity    VARCHAR(16) NOT NULL DEFAULT 'medium'
                            CHECK (severity IN ('low', 'medium', 'high',
                                                'critical')),
                title       VARCHAR(180) NOT NULL,
                detail      TEXT,
                user_id     INTEGER
                            REFERENCES platform_users (id)
                            ON DELETE SET NULL,
                ip          VARCHAR(64),
                status      VARCHAR(16) NOT NULL DEFAULT 'open'
                            CHECK (status IN ('open', 'resolved')),
                created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                resolved_by INTEGER
                            REFERENCES platform_users (id)
                            ON DELETE SET NULL,
                resolved_at TIMESTAMPTZ
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_security_alerts_status "
            "ON security_alerts (status, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS ix_security_alerts_user "
            "ON security_alerts (user_id)",
            """
            CREATE TABLE IF NOT EXISTS mfa_challenges (
                token_hash CHAR(64) PRIMARY KEY,
                user_id    INTEGER NOT NULL
                           REFERENCES platform_users (id) ON DELETE CASCADE,
                expires_at TIMESTAMPTZ NOT NULL,
                attempts   INTEGER NOT NULL DEFAULT 0,
                remember   BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """,
            "CREATE INDEX IF NOT EXISTS ix_mfa_challenges_expiry "
            "ON mfa_challenges (expires_at)",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS "
            "outcome VARCHAR(16) NOT NULL DEFAULT 'success'",
            "ALTER TABLE audit_log ADD COLUMN IF NOT EXISTS "
            "metadata JSONB NOT NULL DEFAULT '{}'::jsonb",
            # The audit trail is append-only at the database level, not just by
            # convention in the API.
            """
            CREATE OR REPLACE FUNCTION prevent_audit_log_change()
            RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'audit_log is append-only';
            END;
            $$ LANGUAGE plpgsql
            """,
            "DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log",
            "CREATE TRIGGER audit_log_append_only "
            "BEFORE UPDATE OR DELETE ON audit_log "
            "FOR EACH ROW EXECUTE FUNCTION prevent_audit_log_change()",
        ],
    ),
]


def apply(conn):
    """Apply every migration the database has not recorded yet.

    ``conn`` is a SQLAlchemy connection already inside a transaction. The
    caller's transaction makes the whole batch atomic.
    """
    conn.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    VARCHAR(64) PRIMARY KEY,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    applied = {
        row[0]
        for row in conn.exec_driver_sql(
            "SELECT version FROM schema_migrations"
        )
    }
    for version, _description, statements in MIGRATIONS:
        if version in applied:
            continue
        for statement in statements:
            conn.exec_driver_sql(statement)
        conn.exec_driver_sql(
            "INSERT INTO schema_migrations (version) VALUES (%s)",
            (version,),
        )
