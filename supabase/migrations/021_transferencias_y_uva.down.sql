-- Rollback de la 021. Borra las transferencias registradas; los gastos quedan.
DROP TABLE IF EXISTS transferencias;
DROP TABLE IF EXISTS reglas_transferencia;
DROP TABLE IF EXISTS planes_uva;
