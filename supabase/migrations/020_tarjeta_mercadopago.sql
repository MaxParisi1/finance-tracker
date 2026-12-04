-- ============================================================
-- 020 — Tarjeta de crédito de Mercado Pago
--
-- Sus consumos no llegan por mail: la única fuente es el resumen mensual, que
-- se concilia igual que los de BBVA (bot/tools/resumen_mercadopago.py).
--
-- El resumen no imprime número de cuenta ni los últimos dígitos de la
-- tarjeta, así que `cuenta` es el emisor ('mercadopago', la constante CUENTA
-- del parser) y el sufijo 'MP' es solo la marca con la que los gastos quedan
-- atados a esta tarjeta ("Mercado Pago MP").
--
-- Solo datos: se puede aplicar por psql o por el SQL Editor.
-- ============================================================

INSERT INTO tarjetas (sufijo, nombre, tipo, red, pendiente_clasificacion, cuenta)
VALUES ('MP', 'Mercado Pago', 'credito', 'mastercard', FALSE, 'mercadopago')
ON CONFLICT (sufijo) DO UPDATE SET cuenta = EXCLUDED.cuenta
  WHERE tarjetas.cuenta IS NULL;
