const pool = require('./db');

async function initDatabase() {
  const instanceId = process.env.INSTANCE_ID || 'unknown';
  const client = await pool.connect();

  try {
    await client.query('BEGIN');

    // Serialize init across instances (all start at once against the same DB).
    // Transaction-scoped advisory lock: released automatically on COMMIT/ROLLBACK.
    await client.query(`SELECT pg_advisory_xact_lock(424242);`);

    // ── users ─────────────────────────────────────────────────────────────────
    await client.query(`
      CREATE TABLE IF NOT EXISTS users (
        id         SERIAL       PRIMARY KEY,
        name       VARCHAR(120) NOT NULL,
        email      VARCHAR(255) NOT NULL UNIQUE,
        created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
      );
    `);

    // ── orders ────────────────────────────────────────────────────────────────
    await client.query(`
      CREATE TABLE IF NOT EXISTS orders (
        id         SERIAL         PRIMARY KEY,
        user_id    INTEGER        NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        amount     NUMERIC(12, 2) NOT NULL CHECK (amount >= 0),
        status     VARCHAR(20)    NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','processing','completed','cancelled')),
        created_at TIMESTAMPTZ    NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ    NOT NULL DEFAULT NOW()
      );
    `);

    // ── indexes ───────────────────────────────────────────────────────────────
    await client.query(`CREATE INDEX IF NOT EXISTS idx_orders_user_id    ON orders(user_id);`);
    await client.query(`CREATE INDEX IF NOT EXISTS idx_orders_status     ON orders(status);`);
    await client.query(`CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at DESC);`);

    // ── updated_at trigger ────────────────────────────────────────────────────
    await client.query(`
      CREATE OR REPLACE FUNCTION set_updated_at()
      RETURNS TRIGGER AS $$
      BEGIN NEW.updated_at = NOW(); RETURN NEW; END;
      $$ LANGUAGE plpgsql;
    `);

    for (const [tbl, trg] of [
      ['users', 'trg_users_updated_at'],
      ['orders', 'trg_orders_updated_at'],
    ]) {
      await client.query(`
        DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = '${trg}') THEN
            CREATE TRIGGER ${trg}
              BEFORE UPDATE ON ${tbl}
              FOR EACH ROW EXECUTE FUNCTION set_updated_at();
          END IF;
        END $$;
      `);
    }

    // ── seed (idempotent) ─────────────────────────────────────────────────────
    const { rows } = await client.query(`
      SELECT
        (SELECT COUNT(*) FROM users) AS users_count,
        (SELECT COUNT(*) FROM orders) AS orders_count
    `);

    const usersCount = parseInt(rows[0].users_count, 10);
    const ordersCount = parseInt(rows[0].orders_count, 10);

    if (usersCount === 0 && ordersCount === 0) {
      await client.query(`
        INSERT INTO users (name, email) VALUES
          ('Alice Martin',   'alice@example.com'),
          ('Bob Chen',       'bob@example.com'),
          ('Carol White',    'carol@example.com'),
          ('David Kim',      'david@example.com'),
          ('Eve Johnson',    'eve@example.com'),
          ('Frank Brown',    'frank@example.com'),
          ('Grace Lee',      'grace@example.com'),
          ('Henry Wilson',   'henry@example.com'),
          ('Iris Davis',     'iris@example.com'),
          ('James Taylor',   'james@example.com'),
          ('Karen Anderson', 'karen@example.com'),
          ('Leo Thomas',     'leo@example.com'),
          ('Mia Jackson',    'mia@example.com'),
          ('Noah White',     'noah@example.com'),
          ('Olivia Harris',  'olivia@example.com'),
          ('Paul Martinez',  'paul@example.com'),
          ('Quinn Robinson', 'quinn@example.com'),
          ('Rachel Clark',   'rachel@example.com'),
          ('Sam Rodriguez',  'sam@example.com'),
          ('Tina Lewis',     'tina@example.com')
        ON CONFLICT (email) DO NOTHING;
      `);

      // Fixed seed => identical dataset on every fresh database (reproducible runs).
      await client.query(`SELECT setseed(0.42);`);

      await client.query(`
        INSERT INTO orders (user_id, amount, status, created_at)
        SELECT
          (random() * 19 + 1)::int,
          ROUND((random() * 990 + 10)::numeric, 2),
          CASE WHEN g <= 200 THEN 'processing'
              ELSE (ARRAY['pending','processing','completed','cancelled'])[floor(random()*4+1)::int] END,
          NOW() - (random() * INTERVAL '29 days')
        FROM generate_series(1, 10000) g;
      `);

      console.log(`[${instanceId}] Seed: 20 users, 10000 orders`);
    } else if (usersCount === 20) {

      // Existing database is valid.
      // Orders can increase during normal application operation.

      console.log(
        `[${instanceId}] Existing database accepted: Users=${usersCount}, Orders=${ordersCount}`
      );

    } else {

      throw new Error(
        `Invalid database state: Users=${usersCount}, Orders=${ordersCount}`
      );
    }

    await client.query('COMMIT');
    await client.query('ANALYZE users, orders');
    console.log(`[${instanceId}] Database ready`);

  } catch (err) {
    await client.query('ROLLBACK');
    console.error(`[${instanceId}] Init failed:`, err.message);
    process.exit(1);
  } finally {
    client.release();
  }
}

module.exports = initDatabase;
