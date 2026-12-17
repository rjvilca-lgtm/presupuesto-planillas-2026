"""Archivo para migrar el presupuesto del año a Exactus, con el formato de «Plantilla_cargappto_sep.csv».

Columnas: PRESUPUESTO, LINEA, CENTRO_COSTO, CUENTA_CONTABLE, DIMENSION, TIPO y un monto por mes (encabezado con el
último día del mes, dd/mm/aaaa). Una fila por centro × cuenta × dimensión. CSV separado por comas, punto decimal,
hasta 2 decimales, sin separador de miles.

Reglas:
- Fuente: la vista del presupuesto en Azure, leída en el momento (todas las clasificaciones, también activo y
  diferido, como la plantilla del año anterior). Centros con la codificación nueva, como están en Azure.
- Signos de Azure (ingresos y gastos en positivo), salvo financieros: van en positivo (Ingresos.xlsx los trae en
  negativo).
- Montos anuales sin mes (Azure los trae sin mes en «Ingresos 2027»), decisión del usuario 2026-12-16:
  1. pensiones de pregrado (70.3.2.1.001): de marzo a diciembre, cada mes 1 % menos que el anterior (estudiantes ×
     precio); el total no cambia;
  2. retos y ajustes de planilla y B&S cargados en «Ingresos» (Tareas pendientes, etc.): 12 partes iguales, como
     en el flujo de caja del presupuesto;
  3. el resto (otros ingresos, financieros, solicitudes sin mes): con el ejecutado del pronóstico comparador
     (2026 10+2: real + proyección) del centro 2026 equivalente y la cuenta; si no hay, el de la cuenta; si no,
     12 partes. `tabla_estacionalidad` va en la hoja «Estacionalidad» del control.

Copia de pronostico-financiero/src/pronostico/salidas/migracion.py (app de pronóstico, local), para exportar
desde Streamlit Cloud (Presupuesto 2027 › administración › Migración a Exactus): mantener las dos iguales.
- LINEA: de la tabla centro → línea que entregan TI/Contabilidad (se sube en la app). Sin tabla, va vacía y el
  archivo sale marcado «líneas pendientes».
- DIMENSION (código interno de Exactus), en este orden:
  1. la de la planilla valorizada (app de planillas: 20–24, 33);
  2. la que registró Planeamiento en BD2 (0X.YY), con la equivalencia de `DIMENSIONES_BD2` (por confirmar con
     Contabilidad; se puede cambiar en el corte, `migracion.dimensiones`);
  3. la del presupuesto del año anterior (plantilla) para el centro equivalente y la cuenta (la de más monto);
  4. por cuenta: ingresos 10, remuneraciones 22, inversiones 50, financieros 40, resto 30.
"""
from __future__ import annotations

import calendar
import re
from pathlib import Path

import pandas as pd

# Código de dimensión de BD2 / Azure (DimensionPresupuestal) → código interno de la plantilla de Exactus.
# Deducido de la plantilla 2026 (POR CONFIRMAR con Contabilidad).
DIMENSIONES_BD2 = {
    "00.01": 10,
    "01.01": 20, "01.02": 21, "01.03": 22, "01.04": 23, "01.05": 24,
    "02.01": 30, "02.02": 31, "02.03": 32, "02.04": 33, "02.05": 34, "02.06": 35, "02.07": 36,
    "02.08": 37, "02.09": 38, "02.10": 39,
    "03.01": 40,
    "02.11": 41, "02.12": 42, "02.13": 43, "02.14": 44, "02.15": 45, "02.16": 46, "02.17": 47, "02.18": 48,
    "04.01": 50,
}
ORIGENES = ["Planilla (app)", "BD2 (Planeamiento)", "Plantilla año anterior", "Por cuenta"]
# Reparto por mes de los montos anuales de Azure (decisión del usuario, 2026-12-16)
CUENTAS_PENSIONES = {"70.3.2.1.001"}          # pensiones de pregrado (neto)
PENSION_DESDE = 3                             # desde marzo
PENSION_CAIDA = 0.01                          # cada mes 1 % menos (estudiantes × precio)
IGUALES_CLASIF = {"BIENES Y SERVICIOS", "Gastos de planilla"}   # retos y ajustes de «Ingresos»: como el flujo de caja
REPARTOS = ["Mes de Azure", "Pensiones: marzo a diciembre, −1 % por mes",
            "Retos y ajustes: 12 partes iguales (como el flujo de caja)",
            "Ejecutado del comparador (centro y cuenta)", "Ejecutado del comparador (cuenta)",
            "12 partes iguales (sin ejecutado)"]
CABECERA = ["PRESUPUESTO", "LINEA", "CENTRO_COSTO", "CUENTA_CONTABLE", "DIMENSION", "TIPO"]
MESES = list(range(1, 13))


def columnas_meses(anio: int) -> list[str]:
    return [f"{calendar.monthrange(anio, m)[1]:02d}/{m:02d}/{anio}" for m in MESES]


def dimension_por_cuenta(cuenta: str) -> int:
    c = str(cuenta)
    if c.startswith("7"):
        return 10
    if c.startswith("94.1.1"):
        return 22
    if c.startswith(("33", "34")):
        return 50
    if c.startswith("97"):
        return 40
    return 30


def codigo_dimension(valor, mapa: dict[str, int]) -> int | None:
    """'22' → 22; '02.15' → 45 (con el mapa); vacío o desconocido → None."""
    if valor is None or (isinstance(valor, float) and pd.isna(valor)) or pd.isna(valor):
        return None
    s = str(valor).strip()
    if re.fullmatch(r"\d{1,3}", s):
        return int(s)
    if re.fullmatch(r"\d{2}\.\d{2}", s):
        return mapa.get(s)
    return None


def _dominante(df: pd.DataFrame, claves: list[str], valor: str = "dim") -> dict:
    """Por claves, el valor con más monto absoluto."""
    if df.empty:
        return {}
    t = df.assign(_a=df["monto"].abs()).groupby(claves + [valor])["_a"].sum().reset_index()
    t = t.sort_values("_a", ascending=False).drop_duplicates(claves)
    return {tuple(r[:-2]) if len(claves) > 1 else r[0]: r[-2] for r in t.itertuples(index=False)}


def plantilla_anterior(ruta: Path) -> pd.DataFrame:
    """Plantilla del año anterior en largo: centro, cuenta, dim, monto anual."""
    t = pd.read_csv(ruta, dtype=str)
    meses = t.columns[6:]
    return pd.DataFrame({"centro": t["CENTRO_COSTO"].str.strip(), "cuenta": t["CUENTA_CONTABLE"].str.strip(),
                         "dim": pd.to_numeric(t["DIMENSION"], errors="coerce"),
                         "monto": t[meses].apply(pd.to_numeric, errors="coerce").fillna(0).sum(axis=1)})


def asignar_dimension(det: pd.DataFrame, dim_bd2: pd.DataFrame, anterior: pd.DataFrame, eq: pd.DataFrame,
                      mapa: dict[str, int]) -> pd.DataFrame:
    """Agrega las columnas DIMENSION y ORIGEN_DIMENSION (ver el docstring del módulo)."""
    d = det.copy()
    dim = pd.Series([None] * len(d), index=d.index, dtype="object")
    origen = pd.Series([None] * len(d), index=d.index, dtype="object")

    # 1. planilla
    pl = d["DIM_PLANILLA"].map(lambda v: codigo_dimension(v, mapa)) if "DIM_PLANILLA" in d else pd.Series(None, index=d.index)
    m = pl.notna()
    dim[m], origen[m] = pl[m], ORIGENES[0]

    # 2. BD2
    b = dim_bd2.assign(dim=dim_bd2["DIMENSION"].map(lambda v: codigo_dimension(v, mapa)),
                       monto=dim_bd2["MONTO"]).dropna(subset=["dim"])
    proy = _dominante(b[b["TIPO"] == "proyecto"], ["CLAVE", "PARTIDA"])
    req = _dominante(b[b["TIPO"] == "requerimiento"], ["CLAVE", "PARTIDA"])
    fuente = d["FUENTE"].astype(str)
    for i in d.index[dim.isna()]:
        f = fuente[i]
        v = None
        if f.startswith("Proyectos"):
            v = proy.get((d.at[i, "CENTRO_COSTO_REGISTRADO"], d.at[i, "CUENTA_CONTABLE"]))
        elif f.startswith("Requerimientos") and pd.notna(d.at[i, "REQUERIMIENTO"]):
            v = req.get((d.at[i, "REQUERIMIENTO"], d.at[i, "CUENTA_CONTABLE"]))
        if v is not None:
            dim[i], origen[i] = int(v), ORIGENES[1]

    # 3. año anterior: centros antiguos equivalentes al nuevo, misma cuenta
    ant = _dominante(anterior.dropna(subset=["dim"]), ["centro", "cuenta"])
    viejos = eq.groupby("CODIGO_NUEVO")["CODIGO_ANTIGUO"].apply(list).to_dict()
    tot_ant = anterior.groupby(["centro", "cuenta"])["monto"].apply(lambda s: s.abs().sum()).to_dict()
    for i in d.index[dim.isna()]:
        cta = d.at[i, "CUENTA_CONTABLE"]
        cands = [c for c in viejos.get(d.at[i, "CENTRO_COSTO"], []) + [d.at[i, "CENTRO_COSTO"]] if (c, cta) in ant]
        if cands:
            c = max(cands, key=lambda c: tot_ant.get((c, cta), 0))
            dim[i], origen[i] = int(ant[(c, cta)]), ORIGENES[2]

    # 4. por cuenta
    resto = dim.isna()
    dim[resto] = d.loc[resto, "CUENTA_CONTABLE"].map(dimension_por_cuenta)
    origen[resto] = ORIGENES[3]
    d["DIMENSION"] = dim.astype(int)
    d["ORIGEN_DIMENSION"] = origen
    return d


def signos(d: pd.DataFrame) -> pd.DataFrame:
    """Financieros en positivo (gasto o ingreso); el resto con el signo de Azure."""
    d = d.copy()
    fin = d["CLASIFICACION"].astype(str).eq("Financieros")
    d.loc[fin, "MONTO"] = d.loc[fin, "MONTO"].abs()
    return d


def _pesos(base: pd.DataFrame, claves: list[str]) -> pd.DataFrame:
    """Participación de cada mes por claves, con el signo del total anual (los meses de signo contrario van a cero);
    solo las claves con total distinto de cero."""
    t = base.groupby(claves + ["mes"])["monto"].sum().rename("m").reset_index()
    signo = t.groupby(claves)["m"].transform("sum").apply(lambda v: 1.0 if v >= 0 else -1.0)
    t["m"] = (t["m"] * signo).clip(lower=0)
    t["tot"] = t.groupby(claves)["m"].transform("sum")
    t = t[t["tot"] > 0]
    return t.assign(peso=t["m"] / t["tot"])[claves + ["mes", "peso"]]


def pesos_pensiones(desde: int = PENSION_DESDE, caida: float = PENSION_CAIDA) -> dict[int, float]:
    """Pensiones de `desde` a diciembre, cada mes `caida` menos que el anterior (estudiantes × precio); suman 1."""
    w = {m: (1 - caida) ** (m - desde) for m in MESES if m >= desde}
    t = sum(w.values())
    return {m: v / t for m, v in w.items()}


def tabla_estacionalidad(comparador: pd.DataFrame | None, mapa_antiguo: dict[str, str],
                         centros: list[str], cuentas: list[str] | None = None) -> pd.DataFrame:
    """Pesos por mes del ejecutado del comparador (real + proyección, p. ej. 2026 10+2) para repartir los montos
    anuales: CENTRO_COSTO (2027; «*» = solo por cuenta), CUENTA_CONTABLE, MES, PESO. Cada centro 2027 toma los pesos
    de su centro 2026 equivalente. `cuentas`: solo esas (por defecto, todas las del comparador)."""
    cols = ["CENTRO_COSTO", "CUENTA_CONTABLE", "MES", "PESO"]
    if comparador is None or comparador.empty:
        return pd.DataFrame(columns=cols)
    base = comparador if cuentas is None else comparador[comparador["cuenta_contable"].isin(set(cuentas))]
    pc = _pesos(base, ["centro_costo", "cuenta_contable"])
    pk = _pesos(base, ["cuenta_contable"])
    nuevos = pd.DataFrame({"CENTRO_COSTO": sorted(set(centros))})
    nuevos["centro_costo"] = nuevos["CENTRO_COSTO"].map(lambda c: mapa_antiguo.get(c, c))
    t = nuevos.merge(pc, on="centro_costo")
    t = pd.concat([t.rename(columns={"cuenta_contable": "CUENTA_CONTABLE", "mes": "MES", "peso": "PESO"})[cols],
                   pk.rename(columns={"cuenta_contable": "CUENTA_CONTABLE", "mes": "MES", "peso": "PESO"})
                   .assign(CENTRO_COSTO="*")[cols]], ignore_index=True)
    t["MES"] = t["MES"].astype(int)
    return t


def leer_estacionalidad(archivo) -> pd.DataFrame:
    """Hoja «Estacionalidad» (la del Excel de control) o csv con CENTRO_COSTO, CUENTA_CONTABLE, MES y PESO."""
    nombre = str(getattr(archivo, "name", archivo)).lower()
    if nombre.endswith(".csv"):
        t = pd.read_csv(archivo, dtype=str, sep=None, engine="python")
    else:
        xl = pd.ExcelFile(archivo)
        if "Estacionalidad" not in xl.sheet_names:
            raise ValueError("El libro no tiene la hoja «Estacionalidad».")
        t = pd.read_excel(xl, sheet_name="Estacionalidad", dtype=str)
    t.columns = [str(c).strip().upper() for c in t.columns]
    if not {"CENTRO_COSTO", "CUENTA_CONTABLE", "MES", "PESO"} <= set(t.columns):
        raise ValueError("La tabla debe tener las columnas CENTRO_COSTO, CUENTA_CONTABLE, MES y PESO.")
    t = t[["CENTRO_COSTO", "CUENTA_CONTABLE", "MES", "PESO"]].copy()
    for c in ("CENTRO_COSTO", "CUENTA_CONTABLE"):
        t[c] = t[c].astype(str).str.strip()
    t["MES"] = pd.to_numeric(t["MES"], errors="coerce")
    t["PESO"] = pd.to_numeric(t["PESO"], errors="coerce")
    t = t.dropna(subset=["MES", "PESO"])
    t["MES"] = t["MES"].astype(int)
    if not t["MES"].between(1, 12).all():
        raise ValueError("MES debe ir de 1 a 12.")
    suma = t.groupby(["CENTRO_COSTO", "CUENTA_CONTABLE"])["PESO"].sum()
    if not ((suma - 1).abs() < 1e-6).all():
        raise ValueError("Los pesos de cada centro y cuenta deben sumar 1.")
    return t.reset_index(drop=True)


def criterio_reparto(r) -> str:
    """Criterio para repartir por mes una fila anual (sin mes) de Azure."""
    if r["CLASIFICACION"] == "Ingreso (neto)" and r["CUENTA_CONTABLE"] in CUENTAS_PENSIONES:
        return REPARTOS[1]
    if str(r["FUENTE"]).startswith("Ingresos") and r["CLASIFICACION"] in IGUALES_CLASIF:
        return REPARTOS[2]
    return REPARTOS[3]


def repartir_meses(d: pd.DataFrame, estacionalidad: pd.DataFrame | None) -> pd.DataFrame:
    """Filas sin mes → 12 meses (columna REPARTO con el criterio; ver el docstring del módulo). El total no
    cambia."""
    d = d.copy()
    con, sin = d[d["MES"].notna()].assign(REPARTO=REPARTOS[0]), d[d["MES"].isna()]
    if sin.empty:
        return con.assign(MES=con["MES"].astype(int))
    pesos_de = {}
    if estacionalidad is not None and not estacionalidad.empty:
        for k, g in estacionalidad.groupby(["CENTRO_COSTO", "CUENTA_CONTABLE"]):
            pesos_de[k] = dict(zip(g["MES"].astype(int), g["PESO"].astype(float)))
    pension = pesos_pensiones()
    iguales = {m: 1 / 12 for m in MESES}
    partes = []
    for _, r in sin.iterrows():
        crit = criterio_reparto(r)
        if crit == REPARTOS[1]:
            pesos = pension
        elif crit == REPARTOS[2]:
            pesos = iguales
        else:
            pesos = pesos_de.get((r["CENTRO_COSTO"], r["CUENTA_CONTABLE"]))
            if pesos is None:
                pesos = pesos_de.get(("*", r["CUENTA_CONTABLE"]))
                crit = REPARTOS[4] if pesos is not None else REPARTOS[5]
            pesos = pesos or iguales
        for m, w in pesos.items():
            x = r.copy()
            x["MES"], x["MONTO"], x["REPARTO"] = int(m), float(r["MONTO"]) * float(w), crit
            partes.append(x)
    out = pd.concat([con, pd.DataFrame(partes)], ignore_index=True)
    out["MES"] = out["MES"].astype(int)
    return out


def armar(d: pd.DataFrame, lineas: dict[str, str], anio: int, presupuesto: str, tipo: str = "N") -> pd.DataFrame:
    """Filas de la plantilla (más DESCRIPCION_CC y ORIGEN_DIMENSION para el control)."""
    claves = ["CENTRO_COSTO", "CUENTA_CONTABLE", "DIMENSION"]
    t = d.pivot_table(index=claves, columns="MES", values="MONTO", aggfunc="sum", fill_value=0.0)
    t = t.reindex(columns=MESES, fill_value=0.0).fillna(0.0).round(2)   # mes sin valor → 0
    t = t[(t.abs() >= 0.005).any(axis=1)].reset_index()
    desc = d.drop_duplicates("CENTRO_COSTO").set_index("CENTRO_COSTO")["DESCRIPCION_CC"]
    org = (d.assign(_a=d["MONTO"].abs()).groupby(claves + ["ORIGEN_DIMENSION"])["_a"].sum().reset_index()
           .sort_values("_a", ascending=False).drop_duplicates(claves).set_index(claves)["ORIGEN_DIMENSION"])
    t.columns = claves + columnas_meses(anio)
    t.insert(0, "PRESUPUESTO", presupuesto)
    t.insert(1, "LINEA", t["CENTRO_COSTO"].map(lambda c: lineas.get(c, "")))
    t.insert(5, "TIPO", tipo)
    t["DESCRIPCION_CC"] = t["CENTRO_COSTO"].map(desc)
    t["ORIGEN_DIMENSION"] = [org.get(tuple(k)) for k in t[claves].itertuples(index=False)]
    return t.sort_values(claves).reset_index(drop=True)


def _num(x: float) -> str:
    """Monto para el CSV: punto decimal, hasta 2 decimales, sin separador de miles; vacío o cero → «0»."""
    try:
        r = round(float(x), 2)
    except (TypeError, ValueError):
        return "0"
    if r != r or r in (float("inf"), float("-inf")):   # NaN o infinito
        return "0"
    if abs(r) < 0.005:
        return "0"
    if r == int(r):
        return str(int(r))
    return f"{r:.2f}".rstrip("0").rstrip(".")


def validar_csv(texto: str) -> None:
    """Reglas de carga de Exactus (ValueError si alguna falla): una sola fila por llave centro-partida-dimensión,
    los 12 montos llenos (0 si no hay valor), solo números con punto decimal (sin comas ni separador de miles) y
    el mismo número de campos en todas las filas."""
    lineas = [x for x in texto.split("\r\n") if x]
    n = len(lineas[0].split(","))
    errores = []
    vistos: dict[tuple, int] = {}
    num = re.compile(r"-?\d+(\.\d{1,2})?")
    for i, ln in enumerate(lineas[1:], 2):
        c = ln.split(",")
        if len(c) != n:
            errores.append(f"fila {i}: {len(c)} campos en vez de {n} (¿una coma dentro de un valor?)")
            continue
        k = (c[2], c[3], c[4])
        if k in vistos:
            errores.append(f"fila {i}: llave repetida centro-partida-dimensión {k} (también en la fila {vistos[k]})")
        vistos.setdefault(k, i)
        if not all(c[2:5]):
            errores.append(f"fila {i}: centro, partida o dimensión vacíos")
        malos = [v for v in c[6:] if not num.fullmatch(v)]
        if malos:
            errores.append(f"fila {i}: montos vacíos o con formato no válido {malos[:3]}")
    if errores:
        raise ValueError(f"El CSV no cumple el formato de carga ({len(errores)} problemas): " + "; ".join(errores[:5]))


def csv_texto(filas: pd.DataFrame, anio: int) -> str:
    """CSV para Exactus; se valida con `validar_csv` antes de devolverlo."""
    meses = columnas_meses(anio)
    out = [",".join(CABECERA + meses)]
    for r in filas.itertuples(index=False):
        x = r._asdict()
        out.append(",".join([str(x["PRESUPUESTO"]), str(x["LINEA"] or ""), x["CENTRO_COSTO"], x["CUENTA_CONTABLE"],
                             str(int(x["DIMENSION"])), str(x["TIPO"])]
                            + [_num(v) for v in r[6:18]]))
    texto = "\r\n".join(out) + "\r\n"
    validar_csv(texto)
    return texto


def leer_lineas(archivo) -> pd.DataFrame:
    """Tabla centro → línea (xlsx con hoja «Líneas» o la primera; o csv). Columnas CENTRO_COSTO y LINEA."""
    nombre = str(getattr(archivo, "name", archivo)).lower()
    if nombre.endswith(".csv"):
        t = pd.read_csv(archivo, dtype=str, sep=None, engine="python")
    else:
        xl = pd.ExcelFile(archivo)
        hoja = "Líneas" if "Líneas" in xl.sheet_names else xl.sheet_names[0]
        t = pd.read_excel(xl, sheet_name=hoja, dtype=str)
    t.columns = [str(c).strip().upper() for c in t.columns]
    if not {"CENTRO_COSTO", "LINEA"} <= set(t.columns):
        raise ValueError("La tabla debe tener las columnas CENTRO_COSTO y LINEA.")
    t = t[["CENTRO_COSTO", "LINEA"]].astype("string").apply(lambda s: s.str.strip())
    t = t[t["CENTRO_COSTO"].notna() & t["LINEA"].notna() & (t["LINEA"] != "")]
    t["LINEA"] = t["LINEA"].str.replace(r"\.0$", "", regex=True)
    if not t["LINEA"].str.fullmatch(r"\d+").all():
        malas = t.loc[~t["LINEA"].str.fullmatch(r"\d+"), "LINEA"].head(5).tolist()
        raise ValueError(f"Hay líneas que no son números: {malas}")
    dup_c = t[t.duplicated("CENTRO_COSTO", keep=False)]
    if not dup_c.empty:
        raise ValueError(f"Centros con más de una línea: {sorted(dup_c['CENTRO_COSTO'].unique())[:5]}")
    dup_l = t[t.duplicated("LINEA", keep=False)]
    if not dup_l.empty:
        raise ValueError(f"Líneas repetidas en varios centros: {sorted(dup_l['LINEA'].unique())[:5]}")
    return t.reset_index(drop=True)


def escribir(carpeta: Path, nombre: str, filas: pd.DataFrame, det: pd.DataFrame, anio: int,
             lineas_2026: dict, mapa: dict[str, int], snapshot: pd.Series | None,
             estacionalidad: pd.DataFrame | None = None, repartido: pd.DataFrame | None = None) -> tuple[Path, Path]:
    """Escribe el CSV para Exactus y el libro de control en `carpeta`."""
    carpeta.mkdir(parents=True, exist_ok=True)
    csv = carpeta / f"{nombre}.csv"
    csv.write_bytes(csv_texto(filas, anio).encode("utf-8"))
    xlsx = carpeta / f"{nombre} (control).xlsx"
    xlsx.write_bytes(control(filas, det, anio, lineas_2026, mapa, snapshot, csv.name, estacionalidad, repartido))
    return csv, xlsx


def control(filas: pd.DataFrame, det: pd.DataFrame, anio: int, lineas_2026: dict, mapa: dict[str, int],
            snapshot: pd.Series | None, nombre_csv: str, estacionalidad: pd.DataFrame | None = None,
            repartido: pd.DataFrame | None = None) -> bytes:
    """Libro de control (Resumen, Líneas, Dimensiones, Filas y, si se da, Estacionalidad). `det`: detalle de Azure
    tal como se leyó (para comparar totales); `snapshot`: totales por clasificación del Azure leído para el deck."""
    import io

    import openpyxl
    det_rep = repartido if repartido is not None else pd.DataFrame()
    from openpyxl.styles import Alignment, Font, PatternFill

    meses = columnas_meses(anio)
    filas = filas.assign(TOTAL=filas[meses].sum(axis=1))
    azure = det.groupby("CLASIFICACION")["MONTO"].sum()
    clasif = det.drop_duplicates("CUENTA_CONTABLE").set_index("CUENTA_CONTABLE")["CLASIFICACION"]
    csv_cl = filas.groupby(filas["CUENTA_CONTABLE"].map(clasif))["TOTAL"].sum()
    pend = sorted(set(filas.loc[filas["LINEA"] == "", "CENTRO_COSTO"]))

    wb = openpyxl.Workbook()
    H = Font(bold=True, color="FFFFFF")
    HF = PatternFill("solid", fgColor="1F4E78")
    AV = PatternFill("solid", fgColor="FCE4D6")

    def cab(ws, r, vals):
        for j, v in enumerate(vals, 1):
            c = ws.cell(r, j, v)
            c.font, c.fill = H, HF
            c.alignment = Alignment(horizontal="center", wrap_text=True)

    ws = wb.active
    ws.title = "Resumen"
    ws["A1"] = f"Migración del Presupuesto {anio} a Exactus – control"
    ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = (f"{len(filas):,} filas · {filas['CENTRO_COSTO'].nunique()} centros · "
                f"{filas['CUENTA_CONTABLE'].nunique()} cuentas. Archivo: {nombre_csv}")
    r = 3
    if pend:
        ws.cell(r, 1, f"⚠ {len(pend)} centros sin LINEA (hoja «Líneas»): el CSV no se puede cargar hasta "
                      "completar la tabla de líneas y volver a generar.").font = Font(bold=True, color="C00000")
        r += 1
    ws.cell(r, 1, "⚠ DIMENSION: la equivalencia de los códigos de BD2 (0X.YY) al código de Exactus está por "
                  "confirmar con Contabilidad (hoja «Dimensiones»).").font = Font(bold=True, color="C00000")
    r += 2
    cab(ws, r, ["Clasificación (Azure)", "Azure hoy (S/)", "CSV (S/)", "Diferencia (S/)"]
        + (["Azure leído para el deck (S/)", "Cambio desde esa lectura (S/)"] if snapshot is not None else []))
    r0 = r + 1
    for i, cl in enumerate(sorted(azure.index), r0):
        ws.cell(i, 1, cl)
        ws.cell(i, 2, float(azure[cl]))
        ws.cell(i, 3, float(csv_cl.get(cl, 0.0)))
        ws.cell(i, 4, f"=C{i}-B{i}")
        if snapshot is not None:
            ws.cell(i, 5, float(snapshot.get(cl, 0.0)))
            ws.cell(i, 6, f"=B{i}-E{i}")
    i = r0 + len(azure)
    ws.cell(i, 1, "Total").font = Font(bold=True)
    for j in range(2, 7 if snapshot is not None else 5):
        col = openpyxl.utils.get_column_letter(j)
        ws.cell(i, j, f"=SUM({col}{r0}:{col}{i - 1})").font = Font(bold=True)
    for rr in range(r0, i + 1):
        for j in range(2, 7):
            ws.cell(rr, j).number_format = "#,##0.00;(#,##0.00);-"
    i += 2
    if "REPARTO" in det_rep.columns:
        cab(ws, i, ["Reparto por mes (montos de Azure)", "Filas de Azure", "Monto anual (S/)"])
        rp = det_rep.groupby("REPARTO")["MONTO"].agg(["size", "sum"]).reindex(REPARTOS).dropna()
        for nom, x in rp.iterrows():
            i += 1
            ws.cell(i, 1, nom)
            ws.cell(i, 2, int(x["size"]))
            ws.cell(i, 3, float(x["sum"])).number_format = "#,##0;(#,##0);-"
        i += 2
    notas = [
        "Financieros: Azure los guarda netos (el gasto en negativo); en el CSV el ingreso y el gasto van los dos en "
        "positivo, por eso el CSV suma más en esa línea. El resto solo difiere por redondeo a 2 decimales por mes.",
        "Montos anuales sin mes: pensiones de marzo a diciembre con −1 % por mes; retos y ajustes de planilla y "
        "B&S en 12 partes (como el flujo de caja); el resto con el ejecutado del comparador (2026 10+2, hoja "
        "«Estacionalidad»)" + ("." if estacionalidad is not None and not estacionalidad.empty else
                               ": no se dio la estacionalidad, así que el resto va en 12 partes."),
        "Signos: ingresos y gastos en positivo, como en la plantilla del año anterior.",
        "Formato validado: una sola fila por centro-partida-dimensión, los 12 meses llenos (0 si no hay valor), "
        "números con punto decimal y sin comas.",
    ]
    for t in notas:
        ws.cell(i, 1, f"• {t}")
        i += 1
    ws.column_dimensions["A"].width = 30
    for j in "BCDEF":
        ws.column_dimensions[j].width = 20

    # Líneas
    wl = wb.create_sheet("Líneas")
    cab(wl, 1, ["CENTRO_COSTO", "DESCRIPCION_CC", "LINEA", "Línea 2026 del centro equivalente (referencia)",
                "Monto anual (S/)"])
    cen = filas.groupby(["CENTRO_COSTO", "DESCRIPCION_CC"], dropna=False)["TOTAL"].sum().reset_index()
    for k, x in enumerate(cen.itertuples(index=False), 2):
        lin = filas.loc[filas["CENTRO_COSTO"] == x.CENTRO_COSTO, "LINEA"].iloc[0]
        wl.cell(k, 1, x.CENTRO_COSTO)
        wl.cell(k, 2, x.DESCRIPCION_CC)
        c = wl.cell(k, 3, int(lin) if lin else None)
        if not lin:
            c.fill = AV
        wl.cell(k, 4, lineas_2026.get(x.CENTRO_COSTO, ""))
        wl.cell(k, 5, float(x.TOTAL)).number_format = "#,##0"
    wl.cell(len(cen) + 3, 1, "Completar la columna LINEA (una por centro, sin repetir), guardar y subir este libro "
                             "en la app (Migración a Exactus › Tabla de líneas). La columna de referencia muestra "
                             "las líneas 2026 de los centros que se juntaron en el nuevo.").font = Font(italic=True)
    for j, w in zip("ABCDE", (18, 50, 10, 40, 16)):
        wl.column_dimensions[j].width = w
    wl.freeze_panes = "A2"

    # Dimensiones
    wd = wb.create_sheet("Dimensiones")
    wd["A1"] = "Origen de la DIMENSION (por fila del CSV)"
    wd["A1"].font = Font(bold=True)
    cab(wd, 2, ["Origen", "Filas", "Monto anual (S/)"])
    o = filas.groupby("ORIGEN_DIMENSION")["TOTAL"].agg(["size", "sum"]).reindex(ORIGENES).fillna(0)
    for k, (nom, x) in enumerate(o.iterrows(), 3):
        wd.cell(k, 1, nom)
        wd.cell(k, 2, int(x["size"]))
        wd.cell(k, 3, float(x["sum"])).number_format = "#,##0"
    k = 3 + len(o) + 1
    wd.cell(k, 1, "Equivalencia BD2 → Exactus (POR CONFIRMAR con Contabilidad)").font = Font(bold=True, color="C00000")
    cab(wd, k + 1, ["Código BD2 / Azure", "Código Exactus (DIMENSION)", "Filas del CSV con ese código"])
    usados = filas["DIMENSION"].value_counts()
    for j, (cod, ex) in enumerate(sorted(mapa.items(), key=lambda t: t[1]), k + 2):
        wd.cell(j, 1, cod)
        wd.cell(j, 2, ex)
        wd.cell(j, 3, int(usados.get(ex, 0)))
    j = k + 2 + len(mapa) + 1
    for t in ["1. Planilla (app): la dimensión que guardó la app de planillas (20–24, 33).",
              "2. BD2: la que registró Planeamiento (proyectos por centro y partida; requerimientos por número y "
              "partida), con la equivalencia de arriba.",
              "3. Plantilla año anterior: la del centro 2026 equivalente y la misma cuenta (la de más monto).",
              "4. Por cuenta: ingresos 10, remuneraciones (94.1.1) 22, inversiones (33/34) 50, financieros (97) 40, "
              "resto 30."]:
        wd.cell(j, 1, t)
        j += 1
    for c_, w in zip("ABC", (34, 26, 26)):
        wd.column_dimensions[c_].width = w

    # Filas
    wf = wb.create_sheet("Filas")
    cols = CABECERA + meses + ["TOTAL", "DESCRIPCION_CC", "ORIGEN_DIMENSION"]
    cab(wf, 1, cols)
    for k, x in enumerate(filas[cols].itertuples(index=False), 2):
        for j, v in enumerate(x, 1):
            wf.cell(k, j, None if (isinstance(v, float) and pd.isna(v)) else v)
    for k in range(2, len(filas) + 2):
        for j in range(7, 20):
            wf.cell(k, j).number_format = "#,##0.00"
    wf.freeze_panes = "C2"
    wf.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(cols))}{len(filas) + 1}"

    if estacionalidad is not None and not estacionalidad.empty:
        we = wb.create_sheet("Estacionalidad")
        cab(we, 1, ["CENTRO_COSTO", "CUENTA_CONTABLE", "MES", "PESO"])
        for k, x in enumerate(estacionalidad.itertuples(index=False), 2):
            we.cell(k, 1, x.CENTRO_COSTO)
            we.cell(k, 2, x.CUENTA_CONTABLE)
            we.cell(k, 3, int(x.MES))
            we.cell(k, 4, float(x.PESO)).number_format = "0.0000%"
        we.cell(len(estacionalidad) + 3, 1, "Peso de cada mes en el ejecutado del pronóstico comparador (2026 10+2), por centro 2027 "
                "(el de su centro 2026 equivalente) y cuenta; «*» = solo por cuenta. Este libro se puede subir en "
                "la app en la nube para repartir igual los montos anuales.").font = Font(italic=True)
        for c_, w in zip("ABCD", (16, 18, 8, 12)):
            we.column_dimensions[c_].width = w
        we.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- Centros de costo: versión 2 (Azure) → versión 3
# Azure tiene la versión 2 de los centros (EQUIVALENCIA_CECOS: v1 vigente → v2). La versión 3, la que usará el
# presupuesto 2027 en Exactus, viene del libro «Estructura de nueva estructura CeCo propuesta y CeCo vigentes»
# (hoja «01-12 Exactus»: código v3 y el código v1 que recibe). Cada centro v2 va al v3 de sus centros v1:
HOJA_V3 = "01-12 Exactus"
CRITERIOS_V3 = [
    "Equivalencia por v1",                         # todos sus v1 van al mismo v3
    "Equivalencia por v1 (se parte: mismo código)",  # sus v1 van a varios v3: el de su mismo código
    "Equivalencia por v1 (se parte: el de más v1)",  # … si ninguno tiene su código, el que recibe más v1
    "Sin v1: mismo código en v3",                  # centro creado en v2: su código existe en v3 y acepta datos
    "Sin v1: misma descripción en v3",             # … si no, el único v3 con su descripción que acepta datos
    "SIN EQUIVALENCIA (queda el código v2)",
]


def _texto(s) -> str:
    import unicodedata

    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return " ".join(s.upper().split())


def leer_estructura_v3(archivo) -> pd.DataFrame:
    """Estructura v3: CODIGO_V3, DESCRIPCION_V3, TIPO_V3, ACEPTA_V3, CODIGO_V1, DESCRIPCION_V1, ACEPTA_V1.
    Acepta la lista oficial («Nueva estructura centros costo 2026 UCSP»: CODIGO, DESCRIPCION, TIPO, ACEPTA DATOS;
    sin v1) o el libro de estructura con la hoja «01-12 Exactus» (v3 y su v1)."""
    xl = pd.ExcelFile(archivo)
    hoja = HOJA_V3 if HOJA_V3 in xl.sheet_names else next((h for h in xl.sheet_names if "exactus" in h.lower()), None)
    if hoja is None:
        for h in xl.sheet_names:
            t = pd.read_excel(xl, sheet_name=h, dtype=str)
            cab = [_texto(c) for c in t.columns]
            if len(cab) >= 4 and cab[0] == "CODIGO" and cab[1] == "DESCRIPCION" and cab[3].startswith("ACEPTA"):
                t = t.iloc[:, :4]
                t.columns = ["CODIGO_V3", "DESCRIPCION_V3", "TIPO_V3", "ACEPTA_V3"]
                t = t.apply(lambda s: s.astype("string").str.strip())
                t = t[t["CODIGO_V3"].fillna("").str.fullmatch(r"\d\d(\.\d\d){4}")].reset_index(drop=True)
                if t.empty:
                    raise ValueError(f"La hoja «{h}» no trae códigos de centro (formato 01.01.01.01.01).")
                return t.assign(CODIGO_V1=pd.NA, DESCRIPCION_V1=pd.NA, ACEPTA_V1=pd.NA).astype("string")
        raise ValueError("El libro no es la lista de centros v3 (columnas CODIGO, DESCRIPCION, TIPO, ACEPTA DATOS) "
                         f"ni tiene la hoja «{HOJA_V3}».")
    t = pd.read_excel(xl, sheet_name=hoja, header=1, dtype=str).iloc[:, :7]
    if t.shape[1] < 7:
        raise ValueError(f"La hoja «{hoja}» debe tener 7 columnas (v3: código, descripción, tipo, acepta datos; "
                         "v1: código, descripción, acepta datos).")
    t.columns = ["CODIGO_V3", "DESCRIPCION_V3", "TIPO_V3", "ACEPTA_V3", "CODIGO_V1", "DESCRIPCION_V1", "ACEPTA_V1"]
    t = t.apply(lambda s: s.astype("string").str.strip())
    t = t[t["CODIGO_V3"].fillna("").str.fullmatch(r"\d\d(\.\d\d){4}")].reset_index(drop=True)
    if t.empty:
        raise ValueError(f"La hoja «{hoja}» no trae códigos de centro (formato 01.01.01.01.01).")
    rep = t.dropna(subset=["CODIGO_V1"])
    rep = rep[rep["CODIGO_V1"].duplicated(keep=False)]
    if not rep.empty:
        raise ValueError(f"Centros v1 con más de un v3: {sorted(rep['CODIGO_V1'].unique())[:5]}")
    return t


def _acepta(v) -> bool:
    return str(v or "").strip().upper().startswith("S")


def _info_v3(estructura: pd.DataFrame) -> pd.DataFrame:
    """Una fila por código v3; si el libro repite un código, la que acepta datos (y, entre esas, la que tiene v1)."""
    e = estructura.assign(_a=~estructura["ACEPTA_V3"].map(_acepta), _v=estructura["CODIGO_V1"].isna())
    return e.sort_values(["CODIGO_V3", "_a", "_v"], kind="stable").drop_duplicates("CODIGO_V3").set_index("CODIGO_V3")


def v3_repetidos(estructura: pd.DataFrame) -> list[str]:
    """Códigos v3 que el libro trae en más de una fila sin ser un mismo centro con varios v1 (p. ej. un nivel mal
    codificado)."""
    sin_v1 = estructura[estructura["CODIGO_V1"].isna()]
    return sorted(set(sin_v1["CODIGO_V3"]) & set(estructura.loc[estructura.duplicated("CODIGO_V3", keep=False),
                                                                "CODIGO_V3"]))


def mapa_v3(eq: pd.DataFrame, estructura: pd.DataFrame, centros_v2: pd.DataFrame) -> pd.DataFrame:
    """Centro v2 → v3 para los centros del presupuesto (`centros_v2`: CENTRO_COSTO, DESCRIPCION_CC). Columnas:
    CENTRO_V2, DESCRIPCION_V2, CODIGOS_V1, CENTRO_V3, DESCRIPCION_V3, ACEPTA_V3, CRITERIO, OTROS_V3."""
    v13 = estructura.dropna(subset=["CODIGO_V1"]).set_index("CODIGO_V1")["CODIGO_V3"]
    info = _info_v3(estructura)
    acepta = {c for c, a in info["ACEPTA_V3"].items() if _acepta(a)}
    por_desc: dict[str, list[str]] = {}
    for c, dsc in info["DESCRIPCION_V3"].items():
        if c in acepta:
            por_desc.setdefault(_texto(dsc), []).append(c)
    v1_de = eq.groupby("CODIGO_NUEVO")["CODIGO_ANTIGUO"].apply(lambda s: sorted(set(s))).to_dict()
    filas = []
    for v2, dsc in centros_v2.drop_duplicates("CENTRO_COSTO")[["CENTRO_COSTO", "DESCRIPCION_CC"]].itertuples(index=False):
        v1s = v1_de.get(v2, [])
        cuenta: dict[str, int] = {}
        for v in v1s:
            if v in v13.index:
                cuenta[v13[v]] = cuenta.get(v13[v], 0) + 1
        otros = []
        if len(cuenta) == 1:
            v3, crit = next(iter(cuenta)), CRITERIOS_V3[0]
        elif len(cuenta) > 1:
            otros = sorted(cuenta)
            if v2 in cuenta:
                v3, crit = v2, CRITERIOS_V3[1]
            else:
                v3, crit = max(sorted(cuenta), key=lambda k: cuenta[k]), CRITERIOS_V3[2]
            otros = [o for o in otros if o != v3]
        elif v2 in acepta:
            v3, crit = v2, CRITERIOS_V3[3]
        elif len(por_desc.get(_texto(dsc), [])) == 1:
            v3, crit = por_desc[_texto(dsc)][0], CRITERIOS_V3[4]
        else:
            v3, crit = None, CRITERIOS_V3[5]
        filas.append({"CENTRO_V2": v2, "DESCRIPCION_V2": dsc, "CODIGOS_V1": ", ".join(v1s),
                      "CENTRO_V3": v3, "DESCRIPCION_V3": info["DESCRIPCION_V3"].get(v3) if v3 else None,
                      "ACEPTA_V3": ("Sí" if v3 in acepta else "No") if v3 else None, "CRITERIO": crit,
                      "OTROS_V3": ", ".join(otros)})
    return pd.DataFrame(filas)


# Emparejamiento directo v2 (Azure) → v3 (lista oficial), sin v1 (decisión del usuario, 2026-12-17). Por centro:
CRITERIOS_DIRECTO = [
    "Mismo código y descripción",
    "Misma descripción, otro código",       # el único v3 que acepta datos con esa descripción (el código cambió)
    "Mismo código, descripción parecida",   # p. ej. FACI → FAI (≥ 85 % de parecido)
    "Descripción parecida, otro código",
    "Asignado a mano",                      # MANUAL_V3 (o migracion.v3_manual en el corte)
    "SIN EQUIVALENCIA (queda el código v2)",
]
# Centros v2 sin pareja por código ni descripción (decisión del usuario, 2026-12-17)
MANUAL_V3 = {"01.04.01.01.01": "01.04.02.01.01"}   # Dir. de Administración y Finanzas → Dir. General de Administración


def _parecido(a: str, b: str) -> float:
    import difflib

    return difflib.SequenceMatcher(None, a, b).ratio()


def mapa_v3_directo(estructura: pd.DataFrame, centros_v2: pd.DataFrame,
                    manual: dict[str, str] | None = None) -> pd.DataFrame:
    """Centro v2 → v3 con la lista oficial, por código y descripción (ver CRITERIOS_DIRECTO). Mismas columnas que
    `mapa_v3`."""
    manual = MANUAL_V3 if manual is None else manual
    info = _info_v3(estructura)
    acepta = {c for c, a in info["ACEPTA_V3"].items() if _acepta(a)}
    desc3 = {c: _texto(info.at[c, "DESCRIPCION_V3"]) for c in acepta}
    por_desc: dict[str, list[str]] = {}
    for c, dsc in desc3.items():
        por_desc.setdefault(dsc, []).append(c)
    filas = []
    for v2, dsc in centros_v2.drop_duplicates("CENTRO_COSTO")[["CENTRO_COSTO", "DESCRIPCION_CC"]].itertuples(index=False):
        d = _texto(dsc)
        if v2 in manual and manual[v2] in acepta:
            v3, crit = manual[v2], CRITERIOS_DIRECTO[4]
        elif v2 in acepta and desc3[v2] == d:
            v3, crit = v2, CRITERIOS_DIRECTO[0]
        elif len(por_desc.get(d, [])) == 1:
            v3, crit = por_desc[d][0], CRITERIOS_DIRECTO[1]
        elif v2 in acepta and _parecido(desc3[v2], d) >= 0.85:
            v3, crit = v2, CRITERIOS_DIRECTO[2]
        else:
            cand = sorted(((_parecido(x, d), x) for x in por_desc if len(por_desc[x]) == 1), reverse=True)[:2]
            if cand and cand[0][0] >= 0.85 and (len(cand) == 1 or cand[0][0] - cand[1][0] >= 0.05):
                v3, crit = por_desc[cand[0][1]][0], CRITERIOS_DIRECTO[3]
            else:
                v3, crit = None, CRITERIOS_DIRECTO[5]
        filas.append({"CENTRO_V2": v2, "DESCRIPCION_V2": dsc, "CODIGOS_V1": "",
                      "CENTRO_V3": v3, "DESCRIPCION_V3": info["DESCRIPCION_V3"].get(v3) if v3 else None,
                      "ACEPTA_V3": ("Sí" if v3 in acepta else "No") if v3 else None, "CRITERIO": crit,
                      "OTROS_V3": ""})
    return pd.DataFrame(filas)


def a_v3(d: pd.DataFrame, mapa: pd.DataFrame) -> pd.DataFrame:
    """Cambia CENTRO_COSTO y DESCRIPCION_CC a la versión 3 (los centros sin equivalencia quedan con el código v2)
    y guarda el v2 en CENTRO_V2."""
    m = mapa.dropna(subset=["CENTRO_V3"]).set_index("CENTRO_V2")
    d = d.copy()
    d["CENTRO_V2"] = d["CENTRO_COSTO"]
    d["CENTRO_COSTO"] = d["CENTRO_V2"].map(m["CENTRO_V3"]).fillna(d["CENTRO_V2"])
    d["DESCRIPCION_CC"] = d["CENTRO_V2"].map(m["DESCRIPCION_V3"]).fillna(d["DESCRIPCION_CC"])
    return d


def comprobacion_v3(mapa: pd.DataFrame, eq: pd.DataFrame, estructura: pd.DataFrame, repartido: pd.DataFrame,
                    filas: pd.DataFrame, anio: int, nombre_csv: str) -> bytes:
    """Libro de comprobación v1 → v2 → v3: Resumen, Centros v2→v3, v1→v2→v3 y Totales v3. `repartido`: filas de
    Azure ya repartidas por mes, con CENTRO_V2 y CENTRO_COSTO (v3); `filas`: las del CSV (v3)."""
    import io

    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    H, HF = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F4E78")
    AV, OK = PatternFill("solid", fgColor="FCE4D6"), PatternFill("solid", fgColor="E2EFDA")
    NUM = "#,##0.00;(#,##0.00);-"

    def cab(ws, r, vals):
        for j, v in enumerate(vals, 1):
            c = ws.cell(r, j, v)
            c.font, c.fill = H, HF
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    meses = columnas_meses(anio)
    csv_v3 = filas.assign(T=filas[meses].sum(axis=1)).groupby("CENTRO_COSTO")["T"].sum()
    az_v2 = repartido.groupby("CENTRO_V2")["MONTO"].sum()
    az_v3 = repartido.groupby("CENTRO_COSTO")["MONTO"].sum()
    info = _info_v3(estructura)
    d1 = estructura.dropna(subset=["CODIGO_V1"]).set_index("CODIGO_V1")
    con_v1 = bool(mapa["CODIGOS_V1"].fillna("").ne("").any())
    normales = {CRITERIOS_V3[0], CRITERIOS_DIRECTO[0]}
    v2_a_v3 = mapa.set_index("CENTRO_V2")["CENTRO_V3"]
    varios_v2 = mapa.dropna(subset=["CENTRO_V3"]).groupby("CENTRO_V3")["CENTRO_V2"].apply(list)
    varios_v2 = varios_v2[varios_v2.map(len) > 1]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Resumen"
    ws["A1"] = (f"Comprobación de centros de costo {'v1 → v2 → v3' if con_v1 else 'v2 → v3'} – migración del "
                f"presupuesto {anio}")
    ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = (f"CSV: {nombre_csv}. v2 = los centros del presupuesto en Azure; v3 = la estructura nueva, con la "
                "que se carga el presupuesto en Exactus" + (" (v1 = estructura vigente)." if con_v1 else "."))
    r = 4
    cab(ws, r, ["Criterio v2 → v3", "Centros v2", "Monto anual (S/)"])
    for crit in CRITERIOS_V3 + CRITERIOS_DIRECTO:
        cs = mapa.loc[mapa["CRITERIO"] == crit, "CENTRO_V2"]
        if cs.empty:
            continue
        r += 1
        ws.cell(r, 1, crit)
        ws.cell(r, 2, len(cs))
        ws.cell(r, 3, float(az_v2.reindex(cs).fillna(0).sum())).number_format = NUM
        if crit not in normales:
            for j in (1, 2, 3):
                ws.cell(r, j).fill = AV
    r += 2
    cab(ws, r, ["Control", "Valor", "¿Bien?"])
    sin = mapa[mapa["CENTRO_V3"].isna()]
    no_acepta = mapa[mapa["ACEPTA_V3"].eq("No")]
    dif = float((az_v3.reindex(csv_v3.index).fillna(0) - csv_v3).abs().max()) if len(csv_v3) else 0.0
    controles = [
        ("Centros v2 del presupuesto", len(mapa), True),
        ("Centros v3 en el CSV", int(filas["CENTRO_COSTO"].nunique()), True),
        ("Total Azure repartido (S/)", float(az_v2.sum()), True),
        ("Total CSV (S/)", float(csv_v3.sum()), abs(float(az_v2.sum()) - float(csv_v3.sum())) < 1.0),
        ("Mayor diferencia por centro v3, Azure vs CSV (S/; redondeo)", dif, dif < 1.0),
        ("Centros v2 sin equivalencia v3 (quedan con el código v2)", len(sin), sin.empty),
        ("Centros v3 de destino que no aceptan datos", len(no_acepta), no_acepta.empty),
        ("Centros v2 que se parten en varios v3 (va al indicado)", int(mapa["OTROS_V3"].ne("").sum()), True),
        ("Centros v3 que reciben varios v2 (se suman)", len(varios_v2), True),
        ("Códigos v3 repetidos en la estructura (se toma la fila que acepta datos): " + ", ".join(v3_repetidos(estructura)),
         len(v3_repetidos(estructura)), not v3_repetidos(estructura)),
    ]
    for nom, val, bien in controles:
        r += 1
        ws.cell(r, 1, nom)
        c = ws.cell(r, 2, val)
        if isinstance(val, float):
            c.number_format = NUM
        e = ws.cell(r, 3, "Sí" if bien else "Revisar")
        e.fill = OK if bien else AV
    r += 2
    regla = ("Regla: cada centro v2 va al v3 de sus centros v1 (EQUIVALENCIA_CECOS de Azure + hoja del libro). Si "
             "sus v1 van a varios v3, al de su mismo código (los otros v3 ya tienen su propio centro v2) o, si no, "
             "al que recibe más v1. Los centros creados en v2 (sin v1) van a su mismo código en v3 o, si no existe, "
             "al único v3 con su descripción." if con_v1 else
             "Regla (sin v1): cada centro v2 va al v3 que acepta datos con su mismo código y descripción; si el código "
             "cambió o se usa para otro centro, al único v3 con su descripción; si solo cambia algo del nombre "
             "(p. ej. FACI → FAI), al de su mismo código; los que no tienen pareja, asignados a mano "
             f"({', '.join(f'{k} → {v}' for k, v in MANUAL_V3.items())}).")
    for t in [regla,
              "Los montos son los del CSV (financieros en positivo); el total no cambia con la versión."]:
        ws.cell(r, 1, f"• {t}")
        r += 1
    for c_, w in zip("ABC", (62, 20, 12)):
        ws.column_dimensions[c_].width = w

    w2 = wb.create_sheet("Centros v2→v3")
    cols = ["Centro v2", "Descripción v2", "Centros v1", "Descripción v1", "Centro v3", "Descripción v3",
            "v3 acepta datos", "Criterio", "Otros v3 de sus v1", "Monto anual (S/)"]
    if not con_v1:
        cols[2], cols[3], cols[8] = "—", "—", "—"
    cab(w2, 1, cols)
    for k, x in enumerate(mapa.sort_values("CENTRO_V2").itertuples(index=False), 2):
        v1s = [v for v in str(x.CODIGOS_V1 or "").split(", ") if v]
        vals = [x.CENTRO_V2, x.DESCRIPCION_V2, x.CODIGOS_V1, " | ".join(str(d1["DESCRIPCION_V1"].get(v, "")) for v in v1s),
                x.CENTRO_V3, x.DESCRIPCION_V3, x.ACEPTA_V3, x.CRITERIO, x.OTROS_V3, float(az_v2.get(x.CENTRO_V2, 0.0))]
        for j, v in enumerate(vals, 1):
            w2.cell(k, j, v)
        w2.cell(k, 10).number_format = NUM
        if x.CRITERIO not in normales or x.ACEPTA_V3 != "Sí":
            for j in range(1, 11):
                w2.cell(k, j).fill = AV
    for c_, w in zip("ABCDEFGHIJ", (16, 40, 32, 50, 16, 40, 10, 40, 30, 16)):
        w2.column_dimensions[c_].width = w
    w2.freeze_panes = "B2"
    w2.auto_filter.ref = f"A1:J{len(mapa) + 1}"

    if con_v1:   # sin v1 (emparejamiento directo) no hay hoja v1→v2→v3
        w3 = wb.create_sheet("v1→v2→v3")
        cab(w3, 1, ["Centro v1", "Descripción v1", "Centro v2 (Azure)", "Centro v3 del libro", "Descripción v3",
                    "Centro v3 aplicado (vía v2)", "¿Coincide?", "En el presupuesto"])
        en_ppto = set(mapa["CENTRO_V2"])
        k = 1
        for v1, v2 in eq.sort_values("CODIGO_ANTIGUO")[["CODIGO_ANTIGUO", "CODIGO_NUEVO"]].itertuples(index=False):
            k += 1
            libro = d1["CODIGO_V3"].get(v1)
            aplicado = v2_a_v3.get(v2) if v2 in en_ppto else None
            coincide = "—" if v2 not in en_ppto else ("Sí" if libro == aplicado else "No")
            vals = [v1, d1["DESCRIPCION_V1"].get(v1), v2, libro, info["DESCRIPCION_V3"].get(libro) if libro else None,
                    aplicado, coincide, "Sí" if v2 in en_ppto else "No"]
            for j, v in enumerate(vals, 1):
                w3.cell(k, j, v)
            if coincide == "No":
                for j in range(1, 9):
                    w3.cell(k, j).fill = AV
        w3.cell(k + 2, 1, "«No» = el v1 va en el libro a otro v3 que el que recibe su centro v2 (centros v2 que se parten): "
                          "su presupuesto ya está en un solo centro v2 y no se puede separar por v1.").font = Font(italic=True)
        for c_, w in zip("ABCDEFGH", (16, 44, 16, 16, 44, 18, 10, 12)):
            w3.column_dimensions[c_].width = w
        w3.freeze_panes = "B2"
        w3.auto_filter.ref = f"A1:H{k}"

    w4 = wb.create_sheet("Totales v3")
    cab(w4, 1, ["Centro v3", "Descripción v3", "Centros v2 que suma", "Azure repartido (S/)", "CSV (S/)",
                "Diferencia (S/)"])
    origen = mapa.assign(C=mapa["CENTRO_V3"].fillna(mapa["CENTRO_V2"])).groupby("C")["CENTRO_V2"].apply(", ".join)
    desc = filas.drop_duplicates("CENTRO_COSTO").set_index("CENTRO_COSTO")["DESCRIPCION_CC"]
    todos = sorted(set(csv_v3.index) | set(az_v3.index))
    for k, c in enumerate(todos, 2):
        w4.cell(k, 1, c)
        w4.cell(k, 2, desc.get(c))
        w4.cell(k, 3, origen.get(c))
        w4.cell(k, 4, float(az_v3.get(c, 0.0))).number_format = NUM
        w4.cell(k, 5, float(csv_v3.get(c, 0.0))).number_format = NUM
        w4.cell(k, 6, f"=E{k}-D{k}").number_format = NUM
    n = len(todos) + 2
    w4.cell(n, 1, "Total").font = Font(bold=True)
    for j, col in ((4, "D"), (5, "E"), (6, "F")):
        c = w4.cell(n, j, f"=SUM({col}2:{col}{n - 1})")
        c.font, c.number_format = Font(bold=True), NUM
    for c_, w in zip("ABCDEF", (16, 44, 30, 18, 18, 14)):
        w4.column_dimensions[c_].width = w
    w4.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def referencia_lineas(plantilla_anterior_csv, eq: pd.DataFrame, estructura: pd.DataFrame | None = None) -> dict:
    """Centro (v2, o v3 si se da la estructura) → líneas 2026 de sus centros v1, de la plantilla del año anterior."""
    lin = (pd.read_csv(plantilla_anterior_csv, dtype=str).drop_duplicates("CENTRO_COSTO")
           .set_index("CENTRO_COSTO")["LINEA"])
    return referencia_lineas_de(lin, eq, estructura)


def referencia_lineas_de(lin: pd.Series, eq: pd.DataFrame, estructura: pd.DataFrame | None = None,
                         mapa: pd.DataFrame | None = None) -> dict:
    """Como `referencia_lineas`, con la serie centro v1 → línea 2026. Con `mapa` (emparejamiento directo v2 → v3,
    sin v1 en la estructura), el v3 junta las líneas 2026 de sus centros v2."""
    if mapa is not None:
        por_v2 = referencia_lineas_de(lin, eq)
        out: dict[str, set] = {}
        for v2, v3 in mapa[["CENTRO_V2", "CENTRO_V3"]].itertuples(index=False):
            out.setdefault(v3 or v2, set()).update(x for x in por_v2.get(v2, "").split(", ") if x)
        return {k: ", ".join(sorted(v, key=lambda t: (len(t), t))) for k, v in out.items()}
    if estructura is not None:
        grupos = estructura.dropna(subset=["CODIGO_V1"]).groupby("CODIGO_V3")["CODIGO_V1"]
    else:
        grupos = eq.groupby("CODIGO_NUEVO")["CODIGO_ANTIGUO"]
    return {n: ", ".join(sorted({str(lin[v]) for v in g if v in lin.index}, key=lambda t: (len(t), t)))
            for n, g in grupos}



# ---------------------------------------------------------------- Referencias en Azure (para la app en la nube)
# La app en Streamlit Cloud no tiene los archivos locales y su repositorio es público: la plantilla del año anterior,
# la estacionalidad y la estructura v3 se guardan en tablas de Azure con un script que se ejecuta una vez (lo genera
# la app de pronóstico; se guarda como *_privado.sql, que git ignora).
TABLAS_REF = {
    "plantilla": ("MIGRACION_PLANTILLA_ANTERIOR_{anio}",
                  [("CENTRO_COSTO", "varchar(20)"), ("CUENTA_CONTABLE", "varchar(20)"), ("DIMENSION", "int"),
                   ("LINEA", "varchar(10)"), ("MONTO", "decimal(18,2)")]),
    "estacionalidad": ("MIGRACION_ESTACIONALIDAD_{anio}",
                       [("CENTRO_COSTO", "varchar(20)"), ("CUENTA_CONTABLE", "varchar(20)"), ("MES", "int"),
                        ("PESO", "float")]),
    "estructura": ("MIGRACION_CENTROS_V3_{anio}",
                   [("CODIGO_V3", "varchar(20)"), ("DESCRIPCION_V3", "nvarchar(150)"), ("TIPO_V3", "nvarchar(20)"),
                    ("ACEPTA_V3", "nvarchar(5)"), ("CODIGO_V1", "varchar(20)"), ("DESCRIPCION_V1", "nvarchar(150)"),
                    ("ACEPTA_V1", "nvarchar(5)")]),
    "lineas": ("MIGRACION_LINEAS_{anio}", [("CENTRO_COSTO", "varchar(20)"), ("LINEA", "varchar(10)")]),
}


def plantilla_tabla(ruta) -> pd.DataFrame:
    """Plantilla del año anterior para la tabla de Azure: centro, cuenta, dimensión, línea y monto anual."""
    t = pd.read_csv(ruta, dtype=str)
    meses = t.columns[6:]
    return pd.DataFrame({"CENTRO_COSTO": t["CENTRO_COSTO"].str.strip(), "CUENTA_CONTABLE": t["CUENTA_CONTABLE"].str.strip(),
                         "DIMENSION": pd.to_numeric(t["DIMENSION"], errors="coerce"),
                         "LINEA": t["LINEA"].astype("string").str.strip(),
                         "MONTO": t[meses].apply(pd.to_numeric, errors="coerce").fillna(0).sum(axis=1).round(2)})


def anterior_de_tabla(t: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    """(plantilla en largo como `plantilla_anterior`, centro v1 → línea 2026) desde la tabla de Azure."""
    t = t.copy()
    for c in ("CENTRO_COSTO", "CUENTA_CONTABLE", "LINEA"):
        t[c] = t[c].astype("string").str.strip()
    ant = pd.DataFrame({"centro": t["CENTRO_COSTO"], "cuenta": t["CUENTA_CONTABLE"],
                        "dim": pd.to_numeric(t["DIMENSION"], errors="coerce"),
                        "monto": pd.to_numeric(t["MONTO"], errors="coerce").fillna(0.0).astype(float)})
    lin = t.dropna(subset=["LINEA"]).drop_duplicates("CENTRO_COSTO").set_index("CENTRO_COSTO")["LINEA"]
    return ant, lin


def _valor_sql(v, tipo: str) -> str:
    if v is None or (isinstance(v, float) and v != v) or (not isinstance(v, str) and pd.isna(v)):
        return "NULL"
    if tipo.startswith(("int", "decimal", "float")):
        return str(int(v)) if tipo == "int" else repr(float(v))
    return ("N'" if tipo.startswith("n") else "'") + str(v).replace("'", "''") + "'"


def script_referencias(tablas: dict[str, pd.DataFrame], anio: int, rol: str = "rol_app_planillas") -> str:
    """Script de Azure SQL que crea (si no existen) y llena las tablas de referencia de la migración, en una
    transacción, y da permiso de lectura al rol de la app. Las tablas que no vienen en `tablas` no se tocan."""
    out = [f"/* Referencias para la migración del presupuesto {anio} a Exactus (app Presupuesto {anio} › "
           "administración › Migración a Exactus).",
           "   Generado por la app de pronóstico. Contiene datos del presupuesto: NO subir al repositorio",
           "   (se guarda como *_privado.sql, que git ignora). Ejecutar completo en Azure (Query editor o SSMS). */",
           "SET XACT_ABORT ON;", "SET NOCOUNT ON;"]
    for clave, (nombre, cols) in TABLAS_REF.items():
        tabla = f"dbo.{nombre.format(anio=anio)}"
        defs = ", ".join(f"{c} {t}{' NOT NULL' if c in ('CENTRO_COSTO', 'CODIGO_V3') else ' NULL'}" for c, t in cols)
        out += [f"IF OBJECT_ID('{tabla}', 'U') IS NULL", f"    CREATE TABLE {tabla} ({defs});",
                f"GRANT SELECT ON {tabla} TO {rol};"]
    out += ["GO", "BEGIN TRANSACTION;"]
    for clave, t in tablas.items():
        nombre, cols = TABLAS_REF[clave]
        tabla = f"dbo.{nombre.format(anio=anio)}"
        out.append(f"DELETE FROM {tabla};")
        nombres = [c for c, _ in cols]
        filas = [f"({', '.join(_valor_sql(r[c], tp) for c, tp in cols)})" for _, r in t[nombres].iterrows()]
        for i in range(0, len(filas), 900):
            out.append(f"INSERT INTO {tabla} ({', '.join(nombres)}) VALUES\n" + ",\n".join(filas[i:i + 900]) + ";")
    out.append("COMMIT;")
    out.append("SELECT " + ", ".join(f"(SELECT COUNT(*) FROM dbo.{TABLAS_REF[k][0].format(anio=anio)}) AS {k}"
                                     for k in TABLAS_REF) + ";")
    return "\n".join(out) + "\n"
