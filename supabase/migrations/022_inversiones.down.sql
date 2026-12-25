-- Rollback de la 022. Las operaciones se pueden volver a leer de los mails; la
-- historia de tenencias diarias se pierde.
DELETE FROM bot_estado
 WHERE clave IN ('inversiones_valuacion', 'balanz_mails_repetidos', 'poller:Balanz');
DROP TABLE IF EXISTS tenencias_diarias;
DROP TABLE IF EXISTS operaciones_inversion;
