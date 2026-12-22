BEGIN;
CREATE TABLE IF NOT EXISTS roles (id serial PRIMARY KEY, name text UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS role_permissions (
    role_id integer REFERENCES roles(id),
    permission text NOT NULL,
    PRIMARY KEY(role_id, permission)
);
INSERT INTO roles(name) VALUES ('client'), ('admin') ON CONFLICT DO NOTHING;
INSERT INTO role_permissions
SELECT id, unnest(ARRAY['orders.create','orders.pay','servers.read','servers.control','servers.reset'])
FROM roles WHERE name='client' ON CONFLICT DO NOTHING;
INSERT INTO role_permissions SELECT id,'rbac.manage' FROM roles WHERE name='admin' ON CONFLICT DO NOTHING;
ALTER TABLE users ADD COLUMN IF NOT EXISTS role_id integer REFERENCES roles(id);
UPDATE users SET role_id=(SELECT id FROM roles WHERE name='client') WHERE role_id IS NULL;
ALTER TABLE users ALTER COLUMN role_id SET NOT NULL;
COMMIT;
