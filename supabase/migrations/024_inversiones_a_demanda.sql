-- ============================================================
-- 024 — Actualizar las inversiones a pedido
--
-- El bot revisaba Balanz cada 15 minutos aunque nadie mirara la sección. Ahora
-- la web deja un pedido en `bot_estado` y la base despierta al bot por el mismo
-- canal que los resúmenes (019), para no abrir otra conexión permanente.
--
-- Claves:
--   inversiones_pedido      {"id"}                       la escribe la web
--   inversiones_resultado   {"id", "ok", "sin_leer"}     la escribe el bot
--
-- Si el bot no está escuchando, el pedido lo levanta el barrido periódico.
-- Rollback: ver 024_inversiones_a_demanda.down.sql.
-- ============================================================

CREATE OR REPLACE FUNCTION avisar_inversiones() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  PERFORM pg_notify('resumenes', 'inversiones');
  RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS avisar_inversiones_pedido ON bot_estado;
CREATE TRIGGER avisar_inversiones_pedido
  AFTER INSERT OR UPDATE ON bot_estado
  FOR EACH ROW WHEN (NEW.clave = 'inversiones_pedido')
  EXECUTE FUNCTION avisar_inversiones();

-- En producción ya es NOT NULL y esto no hace nada; está para que el esquema
-- reconstruido desde una copia de seguridad quede igual.
ALTER TABLE gastos_recurrentes ALTER COLUMN no_materializar SET NOT NULL;
