CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    full_name TEXT NOT NULL,
    is_test BOOLEAN NOT NULL DEFAULT FALSE,
    bonus_balance INTEGER NOT NULL DEFAULT 0 CHECK (bonus_balance >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS orders (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    amount NUMERIC(10,2) NOT NULL,
    status TEXT NOT NULL DEFAULT 'paid',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO users (email, full_name, is_test, bonus_balance) VALUES
    ('anna.ivanova@example.com', 'Анна Иванова', FALSE, 150),
    ('boris.petrov@example.com', 'Борис Петров', FALSE, 320),
    ('vera.sidorova@example.com', 'Вера Сидорова', FALSE, 0),
    ('grigory.orlov@example.com', 'Григорий Орлов', FALSE, 75),
    ('daria.volkova@example.com', 'Дарья Волкова', FALSE, 500),
    ('qa.one@example.test', 'QA Test One', TRUE, 0),
    ('qa.two@example.test', 'QA Test Two', TRUE, 0),
    ('demo.user@example.test', 'Demo Test User', TRUE, 0)
ON CONFLICT (email) DO NOTHING;

INSERT INTO orders (user_id, amount, status)
SELECT u.id, v.amount, 'paid'
FROM (VALUES
    ('anna.ivanova@example.com', 1200.00),
    ('anna.ivanova@example.com', 800.50),
    ('boris.petrov@example.com', 5400.00),
    ('vera.sidorova@example.com', 299.90),
    ('grigory.orlov@example.com', 7500.00)
) AS v(email, amount)
JOIN users u ON u.email = v.email
WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id = u.id AND o.amount = v.amount);
