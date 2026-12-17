"""Archivo para migrar el presupuesto del año a Exactus, con el formato de «Plantilla_cargappto_sep.csv».

Columnas: PRESUPUESTO, LINEA, CENTRO_COSTO, CUENTA_CONTABLE, DIMENSION, TIPO y un monto por mes (encabezado con el
último día del mes, dd/mm/aaaa). Una fila por centro × cuenta × dimensión. CSV separado por comas, punto decimal,
hasta 2 decimales, sin separador de miles.

Reglas:
- Fuente: la vista del presupuesto en Azure, leída en el momento (todas las clasificaciones, también activo y
  diferido, como la plantilla del año anterior). Centros con la codificación nueva, como están en Azure.
- Signos de Azure (ingresos y gastos en positivo), salvo financieros: van en positivo (Ingresos.xlsx los trae en
  negativo).
- Montos anuales sin mes: el ingreso se reparte con la estacionalidad contable del pronóstico comparador (mismo
  criterio que el Excel para BD; `tabla_estacionalidad`, que va en la hoja «Estacionalidad» del control); el
  resto, en 12 partes.

Copia de pronostico-financiero/src/pronostico/salidas/migracion.py (app de pronóstico, local), para exportar
desde Streamlit Cloud (Presupuesto 2027 › administración › Migración a Exactus):
mantener las dos iguales.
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
    """Participación de cada mes (montos negativos a cero) por claves; solo las que suman más que cero."""
    t = base.groupby(claves + ["mes"])["monto"].sum().clip(lower=0).rename("m").reset_index()
    t["tot"] = t.groupby(claves)["m"].transform("sum")
    t = t[t["tot"] > 0]
    return t.assign(peso=t["m"] / t["tot"])[claves + ["mes", "peso"]]


def tabla_estacionalidad(comparador: pd.DataFrame | None, mapa_antiguo: dict[str, str],
                         centros: list[str]) -> pd.DataFrame:
    """Pesos por mes del ingreso del comparador para repartir los montos anuales: CENTRO_COSTO (2027; «*» = solo
    por cuenta), CUENTA_CONTABLE, MES, PESO. Cada centro 2027 toma los pesos de su centro 2026 equivalente."""
    cols = ["CENTRO_COSTO", "CUENTA_CONTABLE", "MES", "PESO"]
    if comparador is None or comparador.empty:
        return pd.DataFrame(columns=cols)
    base = comparador[comparador["grupo"] == "Ingreso (neto)"]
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
        t = xl.parse("Estacionalidad", dtype=str)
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


def repartir_meses(d: pd.DataFrame, estacionalidad: pd.DataFrame | None) -> pd.DataFrame:
    """Filas sin mes → 12 meses: el ingreso con la estacionalidad (centro y cuenta; si no, la cuenta; si no, 12
    partes), el resto en 12 partes. El total no cambia."""
    con, sin = d[d["MES"].notna()], d[d["MES"].isna()]
    if sin.empty:
        return d.assign(MES=d["MES"].astype(int))
    pesos_de = {}
    if estacionalidad is not None and not estacionalidad.empty:
        for k, g in estacionalidad.groupby(["CENTRO_COSTO", "CUENTA_CONTABLE"]):
            pesos_de[k] = dict(zip(g["MES"].astype(int), g["PESO"].astype(float)))
    partes = []
    for _, r in sin.iterrows():
        w = None
        if r["CLASIFICACION"] == "Ingreso (neto)":
            w = pesos_de.get((r["CENTRO_COSTO"], r["CUENTA_CONTABLE"])) or pesos_de.get(("*", r["CUENTA_CONTABLE"]))
        pesos = w or {m: 1 / 12 for m in MESES}
        for m, p in pesos.items():
            x = r.copy()
            x["MES"], x["MONTO"] = int(m), float(r["MONTO"]) * float(p)
            partes.append(x)
    out = pd.concat([con, pd.DataFrame(partes)], ignore_index=True)
    out["MES"] = out["MES"].astype(int)
    return out


def armar(d: pd.DataFrame, lineas: dict[str, str], anio: int, presupuesto: str, tipo: str = "N") -> pd.DataFrame:
    """Filas de la plantilla (más DESCRIPCION_CC y ORIGEN_DIMENSION para el control)."""
    claves = ["CENTRO_COSTO", "CUENTA_CONTABLE", "DIMENSION"]
    t = d.pivot_table(index=claves, columns="MES", values="MONTO", aggfunc="sum", fill_value=0.0)
    t = t.reindex(columns=MESES, fill_value=0.0).round(2)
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
    r = round(float(x), 2)
    if abs(r) < 0.005:
        return "0"
    if r == int(r):
        return str(int(r))
    return f"{r:.2f}".rstrip("0").rstrip(".")


def csv_texto(filas: pd.DataFrame, anio: int) -> str:
    meses = columnas_meses(anio)
    out = [",".join(CABECERA + meses)]
    for r in filas.itertuples(index=False):
        x = r._asdict()
        out.append(",".join([str(x["PRESUPUESTO"]), str(x["LINEA"] or ""), x["CENTRO_COSTO"], x["CUENTA_CONTABLE"],
                             str(int(x["DIMENSION"])), str(x["TIPO"])]
                            + [_num(v) for v in r[6:18]]))
    return "\r\n".join(out) + "\r\n"


def leer_lineas(archivo) -> pd.DataFrame:
    """Tabla centro → línea (xlsx con hoja «Líneas» o la primera; o csv). Columnas CENTRO_COSTO y LINEA."""
    nombre = str(getattr(archivo, "name", archivo)).lower()
    if nombre.endswith(".csv"):
        t = pd.read_csv(archivo, dtype=str, sep=None, engine="python")
    else:
        xl = pd.ExcelFile(archivo)
        hoja = "Líneas" if "Líneas" in xl.sheet_names else xl.sheet_names[0]
        t = xl.parse(hoja, dtype=str)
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
             estacionalidad: pd.DataFrame | None = None) -> tuple[Path, Path]:
    """Escribe el CSV para Exactus y el libro de control en `carpeta`."""
    carpeta.mkdir(parents=True, exist_ok=True)
    csv = carpeta / f"{nombre}.csv"
    csv.write_bytes(csv_texto(filas, anio).encode("utf-8"))
    xlsx = carpeta / f"{nombre} (control).xlsx"
    xlsx.write_bytes(control(filas, det, anio, lineas_2026, mapa, snapshot, csv.name, estacionalidad))
    return csv, xlsx


def control(filas: pd.DataFrame, det: pd.DataFrame, anio: int, lineas_2026: dict, mapa: dict[str, int],
            snapshot: pd.Series | None, nombre_csv: str, estacionalidad: pd.DataFrame | None = None) -> bytes:
    """Libro de control (Resumen, Líneas, Dimensiones, Filas y, si se da, Estacionalidad). `det`: detalle de Azure
    tal como se leyó (para comparar totales); `snapshot`: totales por clasificación del Azure leído para el deck."""
    import io

    import openpyxl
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
    notas = [
        "Financieros: Azure los guarda netos (el gasto en negativo); en el CSV el ingreso y el gasto van los dos en "
        "positivo, por eso el CSV suma más en esa línea. El resto solo difiere por redondeo a 2 decimales por mes.",
        "Montos anuales sin mes (ingresos): repartidos con la estacionalidad contable del pronóstico comparador "
        "(como el Excel para BD; hoja «Estacionalidad»); el resto en 12 partes."
        if estacionalidad is not None and not estacionalidad.empty else
        "Montos anuales sin mes: repartidos en 12 partes iguales (no se dio la estacionalidad de ingresos).",
        "Signos: ingresos y gastos en positivo, como en la plantilla del año anterior.",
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
        we.cell(len(estacionalidad) + 3, 1, "Peso de cada mes en el ingreso del pronóstico comparador, por centro 2027 "
                "(el de su centro 2026 equivalente) y cuenta; «*» = solo por cuenta. Este libro se puede subir en "
                "la app en la nube para repartir igual los ingresos anuales.").font = Font(italic=True)
        for c_, w in zip("ABCD", (16, 18, 8, 12)):
            we.column_dimensions[c_].width = w
        we.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
