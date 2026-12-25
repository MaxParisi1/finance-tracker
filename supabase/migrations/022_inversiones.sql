-- ============================================================
-- 022 — Inversiones en Balanz
--
-- Balanz no tiene API para clientes, pero manda un mail por cada día con
-- operaciones. Con esos boletos se reconstruye qué hay en cartera y cuánto
-- costó; los precios salen de data912 (gratis, sin credenciales).
--
-- Solo crea tablas nuevas; no modifica ninguna existente.
--
-- Rollback: 022_inversiones.down.sql
-- ============================================================

-- Un boleto por fila, tal como lo informa Balanz.
CREATE TABLE IF NOT EXISTS operaciones_inversion (
  -- Balanz reinicia la numeración todos los años: el número solo no alcanza.
  fecha             DATE NOT NULL,
  boleto            BIGINT NOT NULL,
  email_message_id  TEXT NOT NULL,
  tipo              TEXT NOT NULL CHECK (tipo IN ('compra', 'venta')),
  ticker            TEXT NOT NULL,
  descripcion       TEXT NOT NULL,
  cantidad          NUMERIC(18, 6) NOT NULL CHECK (cantidad > 0),
  precio            NUMERIC(20, 10) NOT NULL CHECK (precio > 0),
  moneda            TEXT NOT NULL CHECK (moneda IN ('ARS', 'USD')),
  -- Lo que salió o entró de la cuenta, con comisiones e impuestos.
  neto              NUMERIC(16, 2) NOT NULL CHECK (neto > 0),
  liquidacion       DATE NOT NULL,
  vencimiento       DATE,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (fecha, boleto)
);

CREATE INDEX IF NOT EXISTS idx_operaciones_inversion_email
  ON operaciones_inversion (email_message_id);

-- Foto de la cartera, una por día: la última es la actual y el resto, la historia.
CREATE TABLE IF NOT EXISTS tenencias_diarias (
  fecha         DATE NOT NULL,
  ticker        TEXT NOT NULL,
  descripcion   TEXT NOT NULL,
  cantidad      NUMERIC(18, 6) NOT NULL CHECK (cantidad > 0),
  -- NULL si se compró en dólares: mezclarlo con pesos daría una ganancia falsa.
  costo_ars     NUMERIC(16, 2),
  -- Por unidad. NULL si nunca se consiguió un precio.
  precio        NUMERIC(20, 10),
  precio_al     DATE,
  valor_ars     NUMERIC(16, 2),
  vencimiento   DATE,
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (fecha, ticker)
);

-- Mismo criterio que la 021: RLS activo y sin policies, solo service_role.
ALTER TABLE operaciones_inversion ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenencias_diarias     ENABLE ROW LEVEL SECURITY;
