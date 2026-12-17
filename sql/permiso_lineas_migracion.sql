/*
  Tabla de líneas de la migración a Exactus (centro de costo v3 → LINEA): la app
  Presupuesto 2027 (administración › Migración a Exactus) la guarda en Azure y de
  ahí la lee cada vez que genera el CSV.

  - Agrega quién y cuándo la guardó (EMAIL, ACTUALIZADO).
  - Da a la app permiso para reemplazarla (DELETE + INSERT) y leerla.
  Requiere que exista la tabla (la crea sql/cargar_referencias_migracion_2027_privado.sql).
  Ejecutar una vez en Azure (Query editor o SSMS).
*/
IF COL_LENGTH('dbo.MIGRACION_LINEAS_2027', 'EMAIL') IS NULL
    ALTER TABLE dbo.MIGRACION_LINEAS_2027 ADD EMAIL nvarchar(200) NULL;
IF COL_LENGTH('dbo.MIGRACION_LINEAS_2027', 'ACTUALIZADO') IS NULL
    ALTER TABLE dbo.MIGRACION_LINEAS_2027 ADD ACTUALIZADO datetime2(0) NULL;
GO
GRANT SELECT, INSERT, DELETE ON dbo.MIGRACION_LINEAS_2027 TO rol_app_planillas;
GO

-- Verificación (debe dar 1 en las tres columnas)
EXECUTE AS USER = 'app_planillas';
SELECT HAS_PERMS_BY_NAME('dbo.MIGRACION_LINEAS_2027', 'OBJECT', 'SELECT') AS leer,
       HAS_PERMS_BY_NAME('dbo.MIGRACION_LINEAS_2027', 'OBJECT', 'INSERT') AS agregar,
       HAS_PERMS_BY_NAME('dbo.MIGRACION_LINEAS_2027', 'OBJECT', 'DELETE') AS borrar;
REVERT;
