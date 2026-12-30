-- Rollback de la 024. Sin el trigger el pedido se atiende igual, pero recién en
-- el barrido del bot (hasta 15 minutos).
DROP TRIGGER IF EXISTS avisar_inversiones_pedido ON bot_estado;
DROP FUNCTION IF EXISTS avisar_inversiones();
