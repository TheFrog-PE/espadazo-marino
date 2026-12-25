-- ============================================================================
-- ESPADAZO MARINO - ESQUEMA DE BASE DE DATOS HIBRIDA EN SUPABASE (POSTGRESQL)
-- Compatible con ejecucion repetida (idempotente) en Supabase SQL Editor o pg8000
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS public.sequences (
    name TEXT PRIMARY KEY,
    val BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS public.dishes (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    price NUMERIC NOT NULL,
    img TEXT DEFAULT '',
    images JSONB NOT NULL DEFAULT '[]'::jsonb,
    badge TEXT DEFAULT '',
    "desc" TEXT DEFAULT '',
    options JSONB NOT NULL DEFAULT '[]'::jsonb,
    published BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS public.tables (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    capacity INTEGER NOT NULL DEFAULT 4,
    status TEXT NOT NULL DEFAULT 'libre',
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS public.orders (
    id TEXT PRIMARY KEY,
    seq BIGINT,
    table_id TEXT NOT NULL,
    table_name TEXT NOT NULL,
    service_mode TEXT NOT NULL,
    time TEXT NOT NULL,
    timestamp DOUBLE PRECISION NOT NULL,
    items JSONB NOT NULL DEFAULT '[]'::jsonb,
    total NUMERIC NOT NULL,
    notes TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pedido',
    paid BOOLEAN NOT NULL DEFAULT FALSE,
    paid_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS public.receipts (
    id TEXT PRIMARY KEY,
    seq BIGINT UNIQUE NOT NULL,
    number TEXT UNIQUE NOT NULL,
    issued_at TEXT NOT NULL,
    table_id TEXT DEFAULT '',
    table_name TEXT DEFAULT '',
    mode TEXT DEFAULT '',
    customer_name TEXT DEFAULT 'CLIENTES VARIOS',
    customer_doc TEXT DEFAULT '00000000',
    customer_phone TEXT DEFAULT '',
    payment_method TEXT DEFAULT 'YAPE / PLIN',
    op_number TEXT DEFAULT '',
    hash TEXT DEFAULT '',
    items JSONB NOT NULL DEFAULT '[]'::jsonb,
    op_gravada NUMERIC NOT NULL DEFAULT 0,
    igv NUMERIC NOT NULL DEFAULT 0,
    total NUMERIC NOT NULL DEFAULT 0
);

ALTER TABLE public.dishes ADD COLUMN IF NOT EXISTS barcode TEXT DEFAULT '';
ALTER TABLE public.dishes ADD COLUMN IF NOT EXISTS stock NUMERIC DEFAULT NULL;
ALTER TABLE public.dishes ADD COLUMN IF NOT EXISTS min_stock NUMERIC DEFAULT 0;
ALTER TABLE public.dishes ADD COLUMN IF NOT EXISTS unit_type TEXT DEFAULT 'unidad';

-- Seguimiento de pedidos (delivery / para llevar): etapa no sensible, visible para Realtime
ALTER TABLE public.orders ADD COLUMN IF NOT EXISTS stage TEXT NOT NULL DEFAULT '';

-- DATOS PERSONALES (protegidos: sin acceso anon, solo el servidor con service_role)
CREATE TABLE IF NOT EXISTS public.order_contacts (
    order_id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    phone TEXT DEFAULT '',
    address TEXT DEFAULT '',
    reference TEXT DEFAULT '',
    doc TEXT DEFAULT '',
    track_token TEXT UNIQUE NOT NULL,
    courier_url TEXT DEFAULT '',
    created_at DOUBLE PRECISION DEFAULT 0
);
ALTER TABLE public.order_contacts ADD COLUMN IF NOT EXISTS courier_url TEXT DEFAULT '';

CREATE TABLE IF NOT EXISTS public.customers (
    doc TEXT PRIMARY KEY,
    doc_type TEXT NOT NULL DEFAULT 'DNI',
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    visits BIGINT NOT NULL DEFAULT 0,
    total_spent NUMERIC NOT NULL DEFAULT 0,
    last_visit TEXT DEFAULT '',
    created_at TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS public.staff_users (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'worker',
    pin_hash TEXT NOT NULL,
    pin_plain TEXT DEFAULT '',
    perms JSONB NOT NULL DEFAULT '[]'::jsonb,
    notes TEXT DEFAULT '',
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS public.customer_ledger (
    id TEXT PRIMARY KEY,
    customer_doc TEXT NOT NULL,
    entry_type TEXT NOT NULL,
    amount NUMERIC NOT NULL DEFAULT 0,
    payment_method TEXT DEFAULT '',
    note TEXT DEFAULT '',
    receipt_id TEXT DEFAULT '',
    created_at TEXT DEFAULT '',
    timestamp DOUBLE PRECISION NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ledger_doc_ts ON public.customer_ledger(customer_doc, timestamp);

ALTER TABLE public.staff_users ADD COLUMN IF NOT EXISTS pin_plain TEXT DEFAULT '';
NOTIFY pgrst, 'reload schema';

-- Indices para rendimiento de consultas KDS y mesas
CREATE INDEX IF NOT EXISTS idx_orders_table_paid ON public.orders(table_id, paid);
CREATE INDEX IF NOT EXISTS idx_orders_status_paid ON public.orders(status, paid);
CREATE INDEX IF NOT EXISTS idx_orders_timestamp ON public.orders(timestamp);

-- SEGURIDAD RLS (BLINDADA)
-- Todas las tablas con RLS. El servidor usa service_role (ignora RLS).
-- anon / authenticated solo pueden LEER orders, tables y dishes (necesario para Realtime del panel).
-- settings, sequences, receipts, order_contacts, customers y staff_users quedan SIN acceso publico.
ALTER TABLE public.settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.sequences ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.dishes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tables ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.order_contacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.staff_users ENABLE ROW LEVEL SECURITY;

DO $$
DECLARE
    tbl TEXT;
BEGIN
    -- 1. Eliminar la politica permisiva anterior (permitia escribir con la clave anon)
    FOREACH tbl IN ARRAY ARRAY['settings', 'sequences', 'dishes', 'tables', 'orders', 'receipts', 'order_contacts', 'customers', 'staff_users']
    LOOP
        EXECUTE format('DROP POLICY IF EXISTS espadazo_full_access ON public.%I;', tbl);
    END LOOP;

    -- 2. Solo lectura publica para lo estrictamente necesario (Realtime)
    FOREACH tbl IN ARRAY ARRAY['orders', 'tables', 'dishes']
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM pg_policies
            WHERE schemaname = 'public' AND tablename = tbl AND policyname = 'espadazo_anon_read'
        ) THEN
            EXECUTE format(
                'CREATE POLICY espadazo_anon_read ON public.%I FOR SELECT TO anon, authenticated USING (true);',
                tbl
            );
        END IF;
    END LOOP;
END $$;

-- 3. Quitar privilegios de escritura a anon/authenticated y todo acceso a tablas sensibles
REVOKE INSERT, UPDATE, DELETE ON public.orders, public.tables, public.dishes FROM anon, authenticated;
REVOKE ALL ON public.settings, public.sequences, public.receipts, public.order_contacts, public.customers, public.staff_users FROM anon, authenticated;

-- Bucket de almacenamiento para fotografias de platillos (dishes-media): lectura publica, escritura solo servidor
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'storage' AND table_name = 'buckets') THEN
        INSERT INTO storage.buckets (id, name, public)
        VALUES ('dishes-media', 'dishes-media', TRUE)
        ON CONFLICT (id) DO UPDATE SET public = TRUE;
    END IF;

    IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = 'storage' AND table_name = 'objects') THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_policies
            WHERE schemaname = 'storage' AND tablename = 'objects' AND policyname = 'dishes_media_public_read'
        ) THEN
            CREATE POLICY dishes_media_public_read ON storage.objects
                FOR SELECT TO anon, authenticated USING (bucket_id = 'dishes-media');
        END IF;

        DROP POLICY IF EXISTS dishes_media_public_write ON storage.objects;
        DROP POLICY IF EXISTS dishes_media_public_update ON storage.objects;
    END IF;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'Omitiendo configuracion de storage: %', SQLERRM;
END $$;

-- Habilitar Supabase Realtime para sincronizacion instantanea
DO $$
DECLARE
    tbl TEXT;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime') THEN
        FOREACH tbl IN ARRAY ARRAY['orders', 'tables', 'dishes']
        LOOP
            IF NOT EXISTS (
                SELECT 1
                FROM pg_publication_tables
                WHERE pubname = 'supabase_realtime' AND schemaname = 'public' AND tablename = tbl
            ) THEN
                EXECUTE format('ALTER PUBLICATION supabase_realtime ADD TABLE public.%I;', tbl);
            END IF;
        END LOOP;
    END IF;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'Omitiendo configuracion realtime: %', SQLERRM;
END $$;
