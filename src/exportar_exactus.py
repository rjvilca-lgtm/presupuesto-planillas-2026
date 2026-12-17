"""Presupuesto · administración › Migración a Exactus.

Arma, desde Streamlit Cloud, el CSV para cargar el presupuesto del año en Exactus (formato de
«Plantilla_cargappto_sep.csv») y su Excel de control. Misma lógica que la app de pronóstico (local):
src/migracion.py es copia de su módulo. Lee Azure en el momento (solo lectura); los archivos que en la
app local salen del disco se suben aquí:

- Plantilla del año anterior (obligatoria): de ahí salen la dimensión por centro equivalente y cuenta,
  y la línea 2026 de referencia.
- Tabla de líneas (opcional): centro 2027 → LINEA. Sin ella el CSV sale con la LINEA vacía.
- Estacionalidad de ingresos (opcional): el Excel de control que genera la app de pronóstico (hoja
  «Estacionalidad»). Sin ella, los ingresos anuales se reparten en 12 partes iguales.

Nada se guarda en el servidor: los archivos quedan solo en la sesión.
"""
from __future__ import annotations

import io
from datetime import date

import pandas as pd
import streamlit as st

from . import migracion as mg

ANIO = 2027


def _generar(repo, plantilla: bytes, lineas: pd.DataFrame | None, estac: pd.DataFrame | None,
             presupuesto: str, tipo: str) -> dict:
    det, dim_bd2, eq = repo.leer_migracion(ANIO)
    det = det[det["MONTO"].abs() > 0.004]
    anterior = mg.plantilla_anterior(io.BytesIO(plantilla))
    x = mg.asignar_dimension(det, dim_bd2, anterior, eq, mg.DIMENSIONES_BD2)
    x = mg.repartir_meses(mg.signos(x), estac)
    lin = dict(zip(lineas["CENTRO_COSTO"], lineas["LINEA"])) if lineas is not None else {}
    filas = mg.armar(x, lin, ANIO, presupuesto, tipo)

    lin_ant = (pd.read_csv(io.BytesIO(plantilla), dtype=str).drop_duplicates("CENTRO_COSTO")
               .set_index("CENTRO_COSTO")["LINEA"])
    ref = {n: ", ".join(sorted({str(lin_ant[v]) for v in g["CODIGO_ANTIGUO"] if v in lin_ant.index},
                               key=lambda t: (len(t), t)))
           for n, g in eq.groupby("CODIGO_NUEVO")}
    sin_linea = sorted(set(filas.loc[filas["LINEA"] == "", "CENTRO_COSTO"]))
    nombre = f"{date.today():%Y%m%d} Migración {presupuesto}" + (" (líneas pendientes)" if sin_linea else "")
    return {
        "nombre": nombre,
        "csv": mg.csv_texto(filas, ANIO).encode("utf-8"),
        "control": mg.control(filas, det, ANIO, ref, mg.DIMENSIONES_BD2, None, f"{nombre}.csv", estac),
        "filas": len(filas), "centros": filas["CENTRO_COSTO"].nunique(), "sin_linea": len(sin_linea),
        "origenes": filas["ORIGEN_DIMENSION"].value_counts().to_dict(),
        "estacionalidad": estac is not None and not estac.empty,
    }


def vista_migracion(repo):
    st.caption(f"CSV para cargar el Presupuesto {ANIO} en Exactus, con el formato de la plantilla de carga: una "
               "fila por centro × cuenta × dimensión con los 12 meses. Lee Azure en el momento (todas las "
               "clasificaciones, centros 2027). Junto al CSV sale un Excel de control con los totales contra "
               "Azure, las líneas por centro, el origen de cada dimensión y todas las filas. Los archivos que "
               "subes se usan solo en esta sesión; no se guardan.")
    if getattr(repo, "modo", "") != "sql":
        st.info("Necesita la conexión a Azure SQL (en modo demostración no hay presupuesto que migrar).",
                icon="🧪")
        return
    st.info("La equivalencia de las dimensiones de BD2 (0X.YY) al código de Exactus está **por confirmar con "
            "Contabilidad** (hoja «Dimensiones» del control).", icon="ℹ️")

    c1, c2 = st.columns(2)
    presupuesto = c1.text_input("PRESUPUESTO", value=f"PPTO{ANIO}", key="mig_ppto").strip()
    tipo = c2.text_input("TIPO", value="N", max_chars=1, key="mig_tipo").strip()

    plantilla = st.file_uploader("1 · Plantilla del año anterior (CSV de Exactus, p. ej. Plantilla_cargappto_sep.csv)",
                                 type=["csv"], key="mig_plantilla")
    up_lin = st.file_uploader("2 · Tabla de líneas (opcional): xlsx o csv con CENTRO_COSTO y LINEA; sirve la hoja "
                              "«Líneas» del Excel de control ya completada", type=["xlsx", "csv"], key="mig_lineas")
    up_est = st.file_uploader("3 · Estacionalidad de ingresos (opcional): el Excel de control que genera la app de "
                              "pronóstico (hoja «Estacionalidad»)", type=["xlsx", "csv"], key="mig_estac")

    lineas = estac = None
    ok = True
    if up_lin is not None:
        try:
            lineas = mg.leer_lineas(up_lin)
            st.success(f"Tabla de líneas: {len(lineas)} centros.", icon="✅")
        except Exception as ex:  # noqa: BLE001
            st.error(f"No se pudo leer la tabla de líneas: {ex}", icon="🛑")
            ok = False
    else:
        st.warning("Sin tabla de líneas el CSV sale con la LINEA vacía y Exactus no lo acepta. Puedes generarlo "
                   "igual, completar la hoja «Líneas» del control y subirla aquí.", icon="⚠️")
    if up_est is not None:
        try:
            estac = mg.leer_estacionalidad(up_est)
            st.success(f"Estacionalidad: {estac[['CENTRO_COSTO', 'CUENTA_CONTABLE']].drop_duplicates().shape[0]} "
                       "combinaciones de centro y cuenta.", icon="✅")
        except Exception as ex:  # noqa: BLE001
            st.error(f"No se pudo leer la estacionalidad: {ex}", icon="🛑")
            ok = False
    else:
        st.caption("Sin estacionalidad, los ingresos que en Azure son anuales se reparten en 12 partes iguales "
                   "(en la app de pronóstico se reparten como el ingreso contable del año anterior).")

    if st.button("Generar archivo de migración", type="primary", key="mig_generar",
                 disabled=plantilla is None or not ok or not presupuesto or not tipo):
        with st.spinner("Leyendo Azure y armando las filas…"):
            try:
                st.session_state["mig_res"] = _generar(repo, plantilla.getvalue(), lineas, estac,
                                                       presupuesto, tipo)
            except Exception as ex:  # noqa: BLE001
                st.session_state.pop("mig_res", None)
                texto = str(ex)
                if "permission" in texto.lower() or "denied" in texto.lower():
                    st.error("La cuenta de la app no puede leer el presupuesto en Azure. Ejecuta "
                             "`sql/permiso_migracion_exactus.sql` en Azure y vuelve a intentar.", icon="🛑")
                else:
                    st.error(f"No se pudo generar ({type(ex).__name__}): {texto[:300]}", icon="🛑")
    if plantilla is None:
        st.caption("Sube la plantilla del año anterior para habilitar el botón.")

    r = st.session_state.get("mig_res")
    if r:
        st.success(f"{r['filas']:,} filas · {r['centros']} centros.", icon="✅")
        if r["sin_linea"]:
            st.warning(f"{r['sin_linea']} centros sin LINEA: completa la tabla de líneas y vuelve a generar.",
                       icon="⚠️")
        if not r["estacionalidad"]:
            st.caption("Ingresos anuales repartidos en 12 partes iguales.")
        st.caption("Origen de la dimensión (filas): " + " · ".join(f"{k}: {v:,}" for k, v in r["origenes"].items()))
        a, b = st.columns(2)
        a.download_button("⬇️ CSV para Exactus", r["csv"], file_name=f"{r['nombre']}.csv", mime="text/csv",
                          key="mig_csv")
        b.download_button("⬇️ Excel de control", r["control"], file_name=f"{r['nombre']} (control).xlsx",
                          mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          key="mig_ctrl")
