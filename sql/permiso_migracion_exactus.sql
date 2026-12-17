/*
  Permiso de lectura para «Presupuesto · administración › Migración a Exactus»
  (src/exportar_exactus.py, RepositorioSQL.leer_migracion).

  Solo SELECT: la app lee el presupuesto 2027 consolidado y las dimensiones que
  registró Planeamiento en BD2; no escribe nada. Solo hace falta si la app en
  Streamlit Cloud entra con app_planillas (rol_app_planillas). Si entra con una
  cuenta que ya lee todo (db_datareader / db_owner), no cambia nada.

  Ejecutar una vez en Azure (Query editor o SSMS), en la base del presupuesto.
*/
GRANT SELECT ON dbo.vw_PRESUPUESTO_2027_DETALLE      TO rol_app_planillas;
GRANT SELECT ON dbo.EQUIVALENCIA_CECOS               TO rol_app_planillas;
GRANT SELECT ON PLANEAMIENTO.HST_PRESUPUESTO         TO rol_app_planillas;
GRANT SELECT ON PLANEAMIENTO.HST_REQUERIMIENTOS      TO rol_app_planillas;
GO

-- Verificación (debe dar 1 en las cuatro columnas)
EXECUTE AS USER = 'app_planillas';
SELECT HAS_PERMS_BY_NAME('dbo.vw_PRESUPUESTO_2027_DETALLE', 'OBJECT', 'SELECT') AS vista,
       HAS_PERMS_BY_NAME('dbo.EQUIVALENCIA_CECOS', 'OBJECT', 'SELECT')          AS equivalencia,
       HAS_PERMS_BY_NAME('PLANEAMIENTO.HST_PRESUPUESTO', 'OBJECT', 'SELECT')    AS proyectos_bd2,
       HAS_PERMS_BY_NAME('PLANEAMIENTO.HST_REQUERIMIENTOS', 'OBJECT', 'SELECT') AS requerimientos_bd2;
REVERT;
