-- ============================================================
-- 021 — Transferencias de BBVA y cuotas en UVA
--
-- 1. BBVA avisa por mail cada transferencia que sale de la cuenta, y nadie leía
--    esos mails: la cochera se cargaba a mano y el resto no quedaba en ningún
--    lado. Ahora cada una es una fila, y una regla por CUIL dice qué es.
-- 2. La cuota de la hipoteca es una cantidad fija de UVA. Con esa cantidad y el
--    valor que publica el BCRA, el bot la registra solo.
--
-- Solo crea tablas nuevas; no modifica ninguna existente. Las reglas no van acá
-- porque llevan CUIL de terceros: se cargan aparte, directo en la base.
--
-- Rollback: 021_transferencias_y_uva.down.sql
-- ============================================================

CREATE TABLE IF NOT EXISTS reglas_transferencia (
  cuil           TEXT PRIMARY KEY CHECK (cuil ~ '^[0-9]{11}$'),
  nombre         TEXT NOT NULL,
  -- recurrente: registra el gasto del fijo   | documento: lo registra el comprobante
  -- inversion / propia / ignorar: se guarda la transferencia, sin crear un gasto
  accion         TEXT NOT NULL
                 CHECK (accion IN ('recurrente', 'documento', 'inversion', 'propia', 'ignorar')),
  recurrente_id  UUID REFERENCES gastos_recurrentes(id),
  created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CHECK (accion <> 'recurrente' OR recurrente_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS transferencias (
  id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  email_message_id  TEXT NOT NULL UNIQUE,
  fecha             DATE NOT NULL,
  hora              TIME,
  destinatario      TEXT NOT NULL,
  cuil              TEXT NOT NULL,
  monto             NUMERIC(14, 2) NOT NULL CHECK (monto > 0),
  referencia        TEXT,
  motivo            TEXT,
  concepto          TEXT,
  -- pendiente: espera que el usuario conteste por Telegram
  -- gasto: tiene un gasto (creado por el bot o que ya existía)
  estado            TEXT NOT NULL
                    CHECK (estado IN ('pendiente', 'gasto', 'no_gasto',
                                      'documento', 'inversion', 'propia', 'ignorar')),
  gasto_id          UUID REFERENCES gastos(id),
  -- Cuándo salió la pregunta. NULL en una pendiente = todavía no se preguntó.
  preguntada_at     TIMESTAMPTZ,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_transferencias_cuil ON transferencias (cuil, fecha DESC);

CREATE TABLE IF NOT EXISTS planes_uva (
  plan_id     UUID PRIMARY KEY REFERENCES planes_cuota(id) ON DELETE CASCADE,
  cuota_uva   NUMERIC(14, 6) NOT NULL CHECK (cuota_uva > 0),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Mismo criterio que la 010, 014, 015 y 017: RLS activo y sin policies, solo
-- service_role (el bot y el servidor de la web) puede leer y escribir.
ALTER TABLE reglas_transferencia ENABLE ROW LEVEL SECURITY;
ALTER TABLE transferencias       ENABLE ROW LEVEL SECURITY;
ALTER TABLE planes_uva           ENABLE ROW LEVEL SECURITY;
