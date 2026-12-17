"""Presupuesto · administración › Migración a Exactus.

Arma, desde Streamlit Cloud, el CSV para cargar el presupuesto del año en Exactus (formato de
«Plantilla_cargappto_sep.csv»), su Excel de control y la comprobación de centros v2-v3. Misma lógica que la
app de pronóstico (local): src/migracion.py es copia de su módulo. Solo lectura en Azure.

Todo sale de Azure; no hay que subir nada:
- el presupuesto, de la vista dbo.vw_PRESUPUESTO_{año}_DETALLE (en el momento);
- las referencias, de las tablas dbo.MIGRACION_*_{año}, que carga una vez el script
  sql/cargar_referencias_migracion_{año}_privado.sql (lo genera la app de pronóstico; tiene datos, por eso
  no está en el repositorio, que es público):
  · plantilla del año anterior (obligatoria): dimensión por centro equivalente y cuenta, y línea 2026 de
    referencia;
  · estacionalidad (ejecutado 2026 10+2): reparto por mes de los montos anuales que no son pensiones ni retos;
  · estructura de centros v3 (lista oficial «Nueva estructura centros costo 2026 UCSP»): los centros v2 de Azure
    pasan a v3 por código y descripción, sin v1 (migracion.mapa_v3_directo);
  · tabla de líneas (centro v3 → LINEA): se sube aquí y se guarda en Azure (dbo.MIGRACION_LINEAS_{año},
    con quién y cuándo; permiso: sql/permiso_lineas_migracion.sql). Sin ella el CSV sale con la LINEA vacía.
La plantilla, la estacionalidad y la estructura se pueden reemplazar subiendo el archivo (solo para esa sesión).
"""
from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st

from . import migracion as mg

ANIO = 2027
NOMBRES = {"plantilla": "Plantilla del año anterior", "estacionalidad": "Estacionalidad 2026 10+2",
           "estructura": "Estructura de centros v3", "lineas": "Tabla de líneas"}


def _generar(repo, anterior: pd.DataFrame, lin_2026: pd.Series, lineas: pd.DataFrame | None,
             estac: pd.DataFrame | None, presupuesto: str, tipo: str,
             estructura: pd.DataFrame | None = None) -> dict:
    det, dim_bd2, eq = repo.leer_migracion(ANIO)
    det = det[det["MONTO"].abs() > 0.004]
    x = mg.asignar_dimension(det, dim_bd2, anterior, eq, mg.DIMENSIONES_BD2)
    x = mg.repartir_meses(mg.signos(x), estac)
    mapa3 = None
    if estructura is not None:   # centros v2 (Azure) → v3 (libro de estructura)
        mapa3 = mg.mapa_v3_directo(estructura, x[["CENTRO_COSTO", "DESCRIPCION_CC"]])
        x = mg.a_v3(x, mapa3)
    lin = dict(zip(lineas["CENTRO_COSTO"], lineas["LINEA"])) if lineas is not None else {}
    filas = mg.armar(x, lin, ANIO, presupuesto, tipo)
    ref = mg.referencia_lineas_de(lin_2026, eq, mapa=mapa3) if mapa3 is not None else mg.referencia_lineas_de(lin_2026, eq)
    sin_linea = sorted(set(filas.loc[filas["LINEA"] == "", "CENTRO_COSTO"]))
    nombre = (f"{date.today():%Y%m%d} Migración {presupuesto}" + (" (centros v3)" if mapa3 is not None else "")
              + (" (líneas pendientes)" if sin_linea else ""))
    return {
        "nombre": nombre,
        "csv": mg.csv_texto(filas, ANIO).encode("utf-8"),
        "control": mg.control(filas, det, ANIO, ref, mg.DIMENSIONES_BD2, None, f"{nombre}.csv", estac, x),
        "comprobacion": (mg.comprobacion_v3(mapa3, eq, estructura, x, filas, ANIO, f"{nombre}.csv")
                         if mapa3 is not None else None),
        "v3": mapa3["CRITERIO"].value_counts().to_dict() if mapa3 is not None else None,
        "filas": len(filas), "centros": filas["CENTRO_COSTO"].nunique(), "sin_linea": len(sin_linea),
        "origenes": filas["ORIGEN_DIMENSION"].value_counts().to_dict(),
        "estacionalidad": estac is not None and not estac.empty,
    }


def _referencias_azure(repo) -> tuple[dict, str | None]:
    try:
        return repo.leer_referencias_migracion(ANIO), None
    except Exception as ex:  # noqa: BLE001
        return {}, f"{type(ex).__name__}: {str(ex)[:200]}"


def _seccion_lineas(repo, usuario, refs: dict):
    """Tabla de líneas guardada en Azure: estado, subir y guardar (reemplaza la anterior)."""
    st.markdown("**Tabla de líneas (centro v3 → LINEA de Exactus)**")
    msg = st.session_state.pop("mig_lineas_msg", None)
    if msg:
        (st.success if msg[0] else st.error)(msg[1], icon="✅" if msg[0] else "🛑")
    try:
        info = repo.info_lineas_migracion(ANIO)
    except Exception as ex:  # noqa: BLE001
        info, _ = None, st.caption(f"No se pudo leer el estado de la tabla ({type(ex).__name__}).")
    if info is None:
        st.caption(f"La tabla dbo.MIGRACION_LINEAS_{ANIO} no existe: ejecuta el script de referencias.")
        return
    if info["centros"]:
        quien = f" · guardada por {info['email']} el {info['fecha']:%d/%m/%Y %H:%M}" if info.get("fecha") else ""
        st.caption(f"En Azure: {info['centros']} centros con línea{quien}.")
    else:
        st.caption("En Azure todavía no hay líneas: el CSV sale con la LINEA vacía.")
    up = st.file_uploader("Subir tabla de líneas para guardarla en Azure (xlsx o csv con CENTRO_COSTO y LINEA; "
                          "sirve la hoja «Líneas» del Excel de control ya completada). Reemplaza la anterior.",
                          type=["xlsx", "csv"], key="mig_lineas_az")
    if up is None:
        return
    try:
        t = mg.leer_lineas(up)
    except Exception as ex:  # noqa: BLE001
        st.error(f"No se pudo leer la tabla de líneas: {ex}", icon="🛑")
        return
    est = refs.get("estructura")
    if est is not None:
        v3 = set(est.loc[est["ACEPTA_V3"].map(mg._acepta), "CODIGO_V3"].astype(str).str.strip())
        fuera = sorted(set(t["CENTRO_COSTO"]) - v3)
        if fuera:
            st.warning(f"{len(fuera)} centros no son centros v3 que aceptan datos (¿códigos v1 o v2?): "
                       f"{', '.join(fuera[:8])}{'…' if len(fuera) > 8 else ''}", icon="⚠️")
    st.caption(f"Tabla leída: {len(t)} centros, una línea por centro y sin repetir.")
    if not getattr(usuario, "email", None):
        st.caption("Inicia sesión para guardar.")
        return
    if st.button(f"Guardar {len(t)} líneas en Azure", key="mig_lineas_guardar"):
        try:
            n = repo.guardar_lineas_migracion(ANIO, t, usuario.email)
            st.session_state["mig_lineas_msg"] = (True, f"Guardadas {n} líneas en Azure. Vuelve a generar el archivo.")
        except Exception as ex:  # noqa: BLE001
            texto = str(ex).lower()
            falta = "permission" in texto or "denied" in texto or "invalid column" in texto
            st.session_state["mig_lineas_msg"] = (False, "La app no puede guardar la tabla de líneas: ejecuta "
                                                  "`sql/permiso_lineas_migracion.sql` en Azure." if falta else
                                                  f"No se pudo guardar ({type(ex).__name__}): {str(ex)[:200]}")
        st.session_state.pop("mig_refs", None)
        st.session_state.pop("mig_res", None)
        st.rerun()


def vista_migracion(repo, usuario=None):
    st.caption(f"CSV para cargar el Presupuesto {ANIO} en Exactus: una fila por centro × cuenta × dimensión con "
               "los 12 meses. Lee el presupuesto de Azure en el momento. Junto al CSV salen el Excel de control y "
               "la comprobación de centros v2-v3.")
    if getattr(repo, "modo", "") != "sql":
        st.info("Necesita la conexión a Azure SQL (en modo demostración no hay presupuesto que migrar).",
                icon="🧪")
        return

    if st.button("↻ Volver a leer las referencias de Azure", key="mig_releer"):
        st.session_state.pop("mig_refs", None)
    if "mig_refs" not in st.session_state or st.session_state.get("mig_refs_err"):
        st.session_state["mig_refs"], st.session_state["mig_refs_err"] = _referencias_azure(repo)
    refs, err = st.session_state["mig_refs"], st.session_state["mig_refs_err"]

    c1, c2 = st.columns(2)
    presupuesto = c1.text_input("PRESUPUESTO", value=f"PPTO{ANIO}", key="mig_ppto").strip()
    tipo = c2.text_input("TIPO", value="N", max_chars=1, key="mig_tipo").strip()

    # Reemplazos opcionales (solo en esta sesión)
    ok = True
    subidos: dict = {}
    with st.expander("Reemplazar referencias con archivos (opcional)", expanded="plantilla" not in refs):
        st.caption("Solo si quieres usar otra versión que la cargada en Azure. Se usan en esta sesión y no se guardan.")
        up_pl = st.file_uploader("Plantilla del año anterior (CSV de Exactus)", type=["csv"], key="mig_plantilla")
        up_est = st.file_uploader("Estacionalidad (Excel de control de la app de pronóstico, hoja «Estacionalidad»)",
                                  type=["xlsx", "csv"], key="mig_estac")
        up_v3 = st.file_uploader("Estructura de centros v3 (lista oficial: CODIGO, DESCRIPCION, TIPO, ACEPTA DATOS)", type=["xlsx"],
                                 key="mig_v3")
        for clave, up, leer in (("plantilla", up_pl, mg.plantilla_tabla), ("estacionalidad", up_est, mg.leer_estacionalidad),
                                ("estructura", up_v3, mg.leer_estructura_v3)):
            if up is None:
                continue
            try:
                subidos[clave] = leer(up)
            except Exception as ex:  # noqa: BLE001
                st.error(f"No se pudo leer «{NOMBRES[clave]}»: {ex}", icon="🛑")
                ok = False

    usar = refs | subidos
    filas_estado = []
    for clave, nombre in NOMBRES.items():
        if clave in subidos:
            estado = f"Archivo subido ({len(subidos[clave]):,} filas)"
        elif clave in refs:
            estado = f"Azure ({len(refs[clave]):,} filas)"
        else:
            estado = "Falta" if clave == "plantilla" else "No cargada"
        filas_estado.append((nombre, estado))
    st.dataframe(pd.DataFrame(filas_estado, columns=["Referencia", "Origen"]), hide_index=True,
                 width="stretch")
    if err:
        st.warning(f"No se pudieron leer las referencias de Azure ({err}). Si las tablas ya existen, revisa el "
                   "permiso de lectura (lo da el mismo script).", icon="⚠️")
    if "plantilla" not in usar:
        st.warning("Falta la plantilla del año anterior en Azure: ejecuta "
                   f"`sql/cargar_referencias_migracion_{ANIO}_privado.sql` (lo genera la app de pronóstico) o sube "
                   "el archivo arriba.", icon="⚠️")
    if "estacionalidad" not in usar:
        st.caption("Sin estacionalidad, otros ingresos y financieros anuales se reparten en 12 partes iguales.")
    if "estructura" not in usar:
        st.caption("Sin estructura v3, el CSV sale con los centros v2 de Azure.")

    _seccion_lineas(repo, usuario, refs)

    if st.button("Generar archivo de migración", type="primary", key="mig_generar",
                 disabled="plantilla" not in usar or not ok or not presupuesto or not tipo):
        with st.spinner("Leyendo Azure y armando las filas…"):
            try:
                anterior, lin_2026 = mg.anterior_de_tabla(usar["plantilla"])
                est3 = usar.get("estructura")
                if est3 is not None:
                    est3 = est3.apply(lambda s: s.astype("string").str.strip())
                estac = usar.get("estacionalidad")
                if estac is not None:
                    estac = estac.assign(MES=estac["MES"].astype(int), PESO=estac["PESO"].astype(float),
                                         CENTRO_COSTO=estac["CENTRO_COSTO"].astype(str).str.strip(),
                                         CUENTA_CONTABLE=estac["CUENTA_CONTABLE"].astype(str).str.strip())
                lineas = usar.get("lineas")
                if lineas is not None:
                    lineas = lineas.astype("string").apply(lambda s: s.str.strip())
                st.session_state["mig_res"] = _generar(repo, anterior, lin_2026, lineas, estac, presupuesto,
                                                       tipo, est3)
            except Exception as ex:  # noqa: BLE001
                st.session_state.pop("mig_res", None)
                texto = str(ex)
                if "permission" in texto.lower() or "denied" in texto.lower():
                    st.error("La cuenta de la app no puede leer el presupuesto en Azure. Ejecuta "
                             "`sql/permiso_migracion_exactus.sql` en Azure y vuelve a intentar.", icon="🛑")
                else:
                    st.error(f"No se pudo generar ({type(ex).__name__}): {texto[:300]}", icon="🛑")

    r = st.session_state.get("mig_res")
    if r:
        st.success(f"{r['filas']:,} filas · {r['centros']} centros.", icon="✅")
        if r["sin_linea"]:
            st.warning(f"{r['sin_linea']} centros sin LINEA: completa la tabla de líneas y vuelve a generar.",
                       icon="⚠️")
        st.caption("Origen de la dimensión (filas): " + " · ".join(f"{k}: {v:,}" for k, v in r["origenes"].items()))
        if r.get("v3"):
            st.caption("Centros en versión 3. Criterio v2 → v3 (centros): "
                       + " · ".join(f"{k}: {v}" for k, v in r["v3"].items()))
        a, b, c3 = st.columns(3)
        a.download_button("⬇️ CSV para Exactus", r["csv"], file_name=f"{r['nombre']}.csv", mime="text/csv",
                          key="mig_csv")
        b.download_button("⬇️ Excel de control", r["control"], file_name=f"{r['nombre']} (control).xlsx",
                          mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          key="mig_ctrl")
        if r.get("comprobacion"):
            c3.download_button("⬇️ Comprobación v2-v3", r["comprobacion"],
                               file_name=f"{r['nombre']} (comprobación centros v2-v3).xlsx",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                               key="mig_v3_desc")
