-- ============================================================
-- 023 — Retiros de Balanz
--
-- La lista de aportes sumaba lo transferido a Balanz sin descontar lo que
-- volvió. BBVA avisa por mail cada transferencia recibida: las que manda
-- Balanz son retiros, y van acá.
--
-- Tabla aparte de `transferencias`, que son las que salen de la cuenta.
-- Solo crea una tabla nueva. Rollback: 023_retiros_inversion.down.sql
-- ============================================================

CREATE TABLE IF NOT EXISTS retiros_inversion (
  email_message_id  TEXT PRIMARY KEY,
  fecha             DATE NOT NULL,
  monto             NUMERIC(14, 2) NOT NULL CHECK (monto > 0),
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE retiros_inversion ENABLE ROW LEVEL SECURITY;
