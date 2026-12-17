"""
Capa de datos con dos implementaciones intercambiables.

  RepositorioSQL   producción: Azure SQL vía python-tds, con carga transaccional
                   (DELETE + INSERT parametrizado + EXEC, todo o nada).
  RepositorioDemo  demostración: catálogos y padrón de ejemplo en memoria,
                   sin base de datos. Permite desplegar y mostrar la UX sin
                   credenciales.

crear_repositorio() elige según haya o no secrets de SQL configurados.
La interfaz es idéntica, así que la interfaz de usuario no distingue el modo.
"""

from __future__ import annotations

import concurrent.futures
import queue
from datetime import datetime, timedelta, timezone
import threading
import time
from contextlib import contextmanager

import pandas as pd
import streamlit as st

from .diagnostico import anotar_sql
from .config import (CARGA_ACADEMICA, CONCEPTO_ACADEMICAS, HORAS_PLAN_TC, MESES, PLANILLAS,
                     PRESUPUESTO, TOLERANCIA_HORAS, cfg_de, dims_fila)

COLS_BITACORA = ["FECHA", "ORIGEN", "HOJA_ORIGEN", "EMAIL", "FILAS", "VALORIZADO"]
COLS_CATALOGO = ["CENTRO_COSTO", "DESCRIPCION_CC", "DIRECCION", "DEPARTAMENTOS", "FICHA_TC", "FILAS_2027"]


def insertar_por_lotes(cur, tabla: str, cols: list[str], filas) -> None:
    """INSERT de muchas filas con pocos viajes a la base.

    executemany manda una fila por viaje: contra Azure (Brasil) eran ~0,36 s
    por fila, 70 s para un plan TC de 190 filas. Aquí va un INSERT ... VALUES
    con varias filas por sentencia, dentro de los límites de SQL Server
    (2100 parámetros y 1000 filas por VALUES)."""
    filas = [list(f) for f in filas]
    if not filas:
        return
    n = len(cols)
    por_lote = max(1, min(1000, 2000 // n))
    fila_sql = "(" + ", ".join(["%s"] * n) + ")"
    cabeza = f"INSERT INTO {tabla} ({', '.join(cols)}) VALUES "
    for i in range(0, len(filas), por_lote):
        lote = filas[i:i + por_lote]
        cur.execute(cabeza + ", ".join([fila_sql] * len(lote)),
                    [v for f in lote for v in f])


def _hora_lima() -> datetime:
    """Hora de Lima (UTC-5, sin horario de verano), como el resto de la app:
    SYSDATETIME() en Azure es UTC."""
    return datetime.now(timezone(timedelta(hours=-5))).replace(tzinfo=None, microsecond=0)

# Columnas de DATOS_ENTRADA que se leen para retomar lo guardado
COLS_ENTRADA = ["HOJA_ORIGEN", "DNI", "NOMBRE", "CENTRO_COSTO", "CONCEPTO", "CONCEPTO_2",
                "TIPO", "TIPO_BLOQUE", "MES", "HORAS", "IMPORTE", "TARIFA"]
# Componentes del salario (Remuneraciones_2027); el sp 2027 suma todos
COLS_REMUNERACION = ["Basico", "Asignacion_Familiar", "Bonificacion_Docente_TC",
                     "Bonificacion_Dedicacion_Exclusiva", "Bono_por_Decano",
                     "Bono_por_Director_de_Escuela", "Bono_por_Departamento", "Bono_al_Cargo",
                     "Bonificacion_Variable_por_Profesor_Extranjero",
                     "Bonificacion_Ordinaria_por_Acuerdo_Rem", "Bonificacion_por_Representacion",
                     "Grado_de_Maestria", "Grado_de_Doctorado", "Asignacion_por_Vivienda",
                     "Asignacion_por_Hijo_Menor", "Vale_por_Alimentos"]
DATOS_REMUNERACION = ["DNI", "Nombre", "Categoria", "DPTO"]
CAMPOS_ESTADO = {"BLOQUEO", "CERRADO", "FECHA_GUARDADO", "FECHA_VALORIZACION",
                 "FECHA_CIERRE"}


# ---------------------------------------------------------------------
# Datos de ejemplo (derivados de las hojas reales del formato 2026)
# ---------------------------------------------------------------------
_CCOS_DEMO = {
    "DAIC": [
        ("03.01.07.01.01", "Gestión administrativa"),
        ("03.01.07.02.01", "Escuela de Ingeniería"),
        ("03.01.07.02.02", "Escuela de Arquitectura"),
        ("03.01.07.03.01", "Postgrado"),
        ("03.01.07.04.01", "Investigación"),
        ("03.01.07.05.01", "Servicio y proyección"),
    ],
    "DMAT": [
        ("03.01.08.01.01", "Gestión administrativa"),
        ("03.01.08.02.01", "Escuela de Matemática"),
        ("03.01.08.04.01", "Investigación"),
    ],
}

# Catálogo de tarifas por tipo (server-side; el usuario nunca lo teclea).
_TARIFAS_DEMO = {
    "Horas Adicionales": {"Titular": 152.0, "Jefe de practica": 105.0, "Asistente": 100.0},
    "Ayudantias": {"Ayudantía": 4.5},
    "Practicas": {"Hora de práctica": 9.0},
    # Montos de ejemplo (los reales van solo en Azure)
    "Puestos nuevos": {"NUEVO · ANALISTA": 4000.0, "NUEVO · AUXILIAR": 2500.0,
                       "UPGRADE · ASISTENTE A ANALISTA": 500.0},
}

_ROSTER_DEMO = {
    "DAIC": [
        ("43931784", "Acero Condori, Roberto"),
        ("41402789", "Almonte Burgos, Juan Carlos"),
        ("42870321", "Calderón Colca, Yaneth"),
        ("40163004", "Cano Valencia, Alejandro"),
        ("70004934", "Carpio Salazar, Yimy"),
    ],
    "DMAT": [
        ("29876543", "Delgado Rivera, Ana"),
        ("31122334", "Fuentes Loayza, Marco"),
    ],
}

_DEPARTAMENTOS = [("DAIC", "Arquitectura e Ingeniería"),
                  ("DMAT", "Matemática y Estadística")]

_AREAS_DEMO = [("SGEN", "Secretaría General")]
_CCOS_AREAS_DEMO = {"SGEN": [("01.02.01.02.01", "SECRETARIA GENERAL"),
                             ("01.02.01.02.02", "REGISTROS ACADEMICOS Y ARCHIVO CENTRAL")]}

# Estructura CECO -> conceptos para la ficha por docente (planillas TC).
# Vocabulario de conceptos derivado de las columnas de horas (G-W) de la
# hoja real "Hoja DTC.xlsx" (una fila por docente, un CECO puede repetirse
# en varios conceptos), pero mapeado sobre los CECOs demo de arriba.
# TODO: cuando exista la tabla maestra en SQL (p. ej. CECO_CONCEPTO_TC),
# reemplazar este dict y RepositorioSQL.estructura_tc() por una consulta a
# esa tabla, filtrada por departamento.
_CECO_CONCEPTOS_DEMO = {
    "DAIC": {
        "03.01.07.01.01": ["Gestión Administrativa", "Gestión de Dirección"],
        "03.01.07.02.01": ["Horas Dictado Pregrado", "Otras Actividades Pregrado"],
        "03.01.07.02.02": ["Horas Dictado Pregrado", "Otras Actividades Pregrado"],
        "03.01.07.03.01": ["Gestión Administrativa Postgrado"],
        "03.01.07.04.01": ["Gestión Administrativa Investigación", "Horas de Investigación"],
        "03.01.07.05.01": ["Proyectos Solidarios", "Servicios a Terceros"],
    },
    "DMAT": {
        "03.01.08.01.01": ["Gestión Administrativa", "Gestión de Dirección"],
        "03.01.08.02.01": ["Horas Dictado Pregrado", "Otras Actividades Pregrado"],
        "03.01.08.04.01": ["Gestión Administrativa Investigación", "Horas de Investigación"],
    },
}


class ConflictoGuardado(Exception):
    """Otra persona guardó la planilla después de que esta sesión la abrió."""

    def __init__(self, email, fecha):
        self.email, self.fecha = email, fecha
        super().__init__(f"{email} guardó esta planilla el {fecha}")


class RepositorioDemo:
    """Todo en memoria. No escribe en ninguna base."""

    modo = "demo"

    def departamentos(self):
        return _DEPARTAMENTOS

    def centros_costo(self, origen: str) -> pd.DataFrame:
        filas = _CCOS_DEMO.get(origen, [])
        return pd.DataFrame(filas, columns=["CODIGO_CECO", "DESCRIPCION_CECO"])

    def tarifas(self, hoja: str) -> dict:
        return dict(_TARIFAS_DEMO.get(hoja, {}))

    def tarifas_todas(self) -> pd.DataFrame:
        return pd.DataFrame([(h, t, v) for h, d in _TARIFAS_DEMO.items() for t, v in d.items()],
                            columns=["HOJA_ORIGEN", "TIPO", "TARIFA"])

    def guardar_tarifas(self, cambios: list[tuple], email: str):
        for hoja, tipo, _, despues in cambios:
            _TARIFAS_DEMO[hoja][tipo] = float(despues)

    def agregar_tarifa(self, hoja: str, tipo: str, tarifa: float, email: str):
        _TARIFAS_DEMO.setdefault(hoja, {})[tipo] = float(tarifa)

    def roster(self, origen: str) -> pd.DataFrame:
        filas = _ROSTER_DEMO.get(origen, [])
        return pd.DataFrame(filas, columns=["DNI", "NOMBRE"]).assign(HORAS_META=40.0)

    def estructura_tc(self, origen: str) -> pd.DataFrame:
        """CECO -> conceptos para la ficha por docente (planillas TC).
        Una fila por par (CODIGO_CECO, CONCEPTO); un mismo CECO puede
        repetirse con varios conceptos, igual que en la hoja real."""
        ccos = dict(_CCOS_DEMO.get(origen, []))
        conceptos = _CECO_CONCEPTOS_DEMO.get(origen, {})
        filas = [
            (ceco, ccos.get(ceco, ceco), concepto)
            for ceco, lista in conceptos.items()
            for concepto in lista
        ]
        return pd.DataFrame(filas, columns=["CODIGO_CECO", "DESCRIPCION_CECO", "CONCEPTO"])

    def guardar(self, hoja: str, origen: str, filas: list[list]) -> int:
        # En demo no se persiste; se confirma como si hubiera cargado.
        return len(filas)

    def horas_dictado_prelim(self, origen: str) -> pd.DataFrame:
        return pd.DataFrame(columns=["DNI", "HOJA_ORIGEN", "CENTRO_COSTO", "HORAS"])

    def todos_centros_costo(self) -> pd.DataFrame:
        filas = sorted({f for lista in _CCOS_DEMO.values() for f in lista})
        return pd.DataFrame(filas, columns=["CODIGO_CECO", "DESCRIPCION_CECO"])

    def carga_academica(self, actual: bool = True) -> pd.DataFrame:
        return pd.DataFrame(columns=["MES", "CENTRO_COSTO", "CONCEPTO", "IMPORTE"])

    def horas_dtc(self) -> pd.DataFrame:
        return pd.DataFrame(columns=["MES", "CENTRO_COSTO", "ORIGEN", "DNI", "NOMBRE", "HORAS"])

    def horas_tc(self) -> pd.DataFrame:
        partes = [df.assign(ORIGEN=o) for (h, o), df in self._entrada.items()
                  if h in ("1. Plan TC-I", "Plan TC-II") and len(df)]
        cols = ["ORIGEN", "HOJA_ORIGEN", "DNI", "NOMBRE", "CENTRO_COSTO", "CONCEPTO", "HORAS"]
        return pd.concat(partes)[cols] if partes else pd.DataFrame(columns=cols)

    def horas_docentes_todos(self) -> pd.DataFrame:
        filas = [r for d, _ in self.departamentos() for r in
                 self.roster(d).assign(DPTO=d).itertuples(index=False)]
        df = pd.DataFrame(filas)
        if df.empty:
            return pd.DataFrame(columns=["DPTO", "DNI", "NOMBRE", "HORAS"])
        return df.rename(columns={"HORAS_META": "HORAS"})[["DPTO", "DNI", "NOMBRE", "HORAS"]]

    def limpiar_cache(self):
        pass

    # En demo lo guardado y el estado viven en memoria del proceso
    _entrada: dict = {}
    _estados: dict = {}
    _fecha_bloqueo = None

    def areas(self):
        return _AREAS_DEMO

    def centros_costo_area(self, area: str) -> pd.DataFrame:
        return pd.DataFrame(_CCOS_AREAS_DEMO.get(area, []),
                            columns=["CODIGO_CECO", "DESCRIPCION_CECO"])

    def guardar_borrador(self, hoja, origen, filas, cols, email=None, version=None, sps=(),
                         al_confirmar=None):
        df = pd.DataFrame(filas, columns=cols)
        self._entrada[(hoja, origen)] = df.reindex(columns=COLS_ENTRADA).assign(HOJA_ORIGEN=hoja)
        if al_confirmar:
            al_confirmar(None)
        from datetime import datetime
        self._bitacora.append({"FECHA": datetime.now().replace(microsecond=0), "ORIGEN": origen,
                               "HOJA_ORIGEN": hoja, "EMAIL": email, "FILAS": len(filas),
                               "VALORIZADO": bool(sps)})
        return len(filas), None

    _bitacora: list = []

    def historial_guardados(self, origenes=None, limite=500) -> pd.DataFrame:
        df = pd.DataFrame(self._bitacora, columns=COLS_BITACORA)
        if origenes is not None:
            df = df[df["ORIGEN"].isin(origenes)]
        return df.sort_values("FECHA", ascending=False).head(limite).reset_index(drop=True)

    def seguimiento(self) -> dict:
        """Mismo formato que RepositorioSQL.seguimiento, con los datos en memoria."""
        filas = [(o, h, len(df)) for (h, o), df in self._entrada.items() if len(df)]
        planillas = pd.DataFrame(filas, columns=["ORIGEN", "HOJA_ORIGEN", "FILAS"])
        docentes = []
        for d, _ in self.departamentos():
            padron = self.roster(d)
            for h in ("1. Plan TC-I", "Plan TC-II"):
                g = self._entrada.get((h, d))
                horas = (g[g["CONCEPTO"] != CONCEPTO_ACADEMICAS].groupby("DNI")["HORAS"].sum()
                         if g is not None and len(g) else pd.Series(dtype=float))
                metas = padron.set_index("DNI")["HORAS_META"].fillna(HORAS_PLAN_TC)
                h_doc = horas.reindex(metas.index).fillna(0.0)
                docentes.append((d, h, len(metas), int((h_doc > 0).sum()),
                                 int(((h_doc - metas).abs() <= TOLERANCIA_HORAS).sum())))
        return {"planillas": planillas,
                "docentes": pd.DataFrame(docentes, columns=["DPTO", "HOJA", "PADRON",
                                                            "CON_HORAS", "COMPLETOS"]),
                "montos": pd.DataFrame(columns=["DEPTO", "IMPORTE"])}

    def version_planilla(self, hoja, origen):
        return None

    def entrada(self, origen: str) -> pd.DataFrame:
        partes = [df for (h, o), df in self._entrada.items() if o == origen]
        return pd.concat(partes, ignore_index=True) if partes else pd.DataFrame(columns=COLS_ENTRADA)

    def valorizar(self, origen: str, sps: list[tuple]) -> None:
        pass

    def estado_flujo(self):
        filas = [{"DEPARTAMENTO": d, **e} for d, e in self._estados.items()]
        return pd.DataFrame(filas), self._fecha_bloqueo, True

    def actualizar_estado(self, depto: str, **campos):
        assert set(campos) <= CAMPOS_ESTADO
        self._estados.setdefault(depto, {}).update(campos)

    def fijar_fecha_bloqueo(self, fecha):
        RepositorioDemo._fecha_bloqueo = fecha

    _usuarios: list = []

    def valorizacion(self, anio: int, origenes: list[str]) -> pd.DataFrame:
        return pd.DataFrame(columns=["DEPTO", "ORIGEN", "PARTIDA", "DESCRIPCION",
                                     "CENTRO_COSTO", "MES", "IMPORTE"])

    def parametros(self):
        return None

    def ddh_disponible(self) -> bool:
        return False

    def precalentar(self):
        pass

    def precalentar_en_segundo_plano(self):
        pass

    def limpieza_disponible(self) -> bool:
        return False

    # ------------------------------------------- Gestión de centros de costo
    # En demo se modifican los mismos diccionarios que usan las planillas

    _auditoria_cecos: list = []

    def gestion_cecos_disponible(self) -> bool:
        return True

    def _catalogo_demo(self) -> dict:
        cat = {}
        for depto, lista in _CCOS_DEMO.items():
            for c, d in lista:
                cat.setdefault(c, [d, "FACULTAD DEMO"])
        cat.update({c: [d, v] for c, (d, v) in getattr(self, "_cat_extra", {}).items()})
        return cat

    def catalogo_cecos(self) -> pd.DataFrame:
        cat = self._catalogo_demo()
        filas = []
        for c, (d, v) in sorted(cat.items()):
            deptos = sorted(k for k, lista in _CCOS_DEMO.items() if c in dict(lista))
            ficha = sorted(k for k, m in _CECO_CONCEPTOS_DEMO.items() if c in m)
            filas.append((c, d, v, ", ".join(deptos) or None, ", ".join(ficha) or None, 0))
        return pd.DataFrame(filas, columns=COLS_CATALOGO)

    def verificacion_cecos(self) -> dict:
        cat = self._catalogo_demo()
        sin = [(c, d, v) for c, (d, v) in cat.items()
               if not any(c in dict(l) for l in _CCOS_DEMO.values())]
        return {"sin_departamento": pd.DataFrame(sin, columns=["CENTRO_COSTO", "DESCRIPCION_CC",
                                                              "DIRECCION"]),
                "asignados_inexistentes": pd.DataFrame(columns=["DEPARTAMENTO", "CENTRO_COSTO"]),
                "ficha_inexistentes": pd.DataFrame(columns=["DEPARTAMENTO", "CENTRO_COSTO", "CONCEPTOS"]),
                "datos_fuera": pd.DataFrame(columns=["ORIGEN", "HOJA_ORIGEN", "CENTRO_COSTO", "FILAS",
                                                     "PROBLEMA"]),
                "deptos_sin_cecos": pd.DataFrame(
                    [(d,) for d, _ in self.departamentos() if not _CCOS_DEMO.get(d)],
                    columns=["DEPARTAMENTO"]),
                "otra_facultad": pd.DataFrame(columns=[
                    "DEPARTAMENTO", "SU_FACULTAD", "CENTRO_COSTO", "DESCRIPCION_CC", "DIRECCION"]),
                "ficha_nombre_facultad": pd.DataFrame(columns=[
                    "DEPARTAMENTO", "CENTRO_COSTO", "CONCEPTO", "DESCRIPCION_CC"]),
                "permisos_bi_vacios": pd.DataFrame(columns=["TIPO", "VALOR", "CUENTAS"])}

    def guardar_cecos(self, filas, asignar_a, email) -> dict:
        extra = getattr(self, "_cat_extra", {})
        cat = self._catalogo_demo()
        nuevos = sum(1 for c, _, _ in filas if c not in cat)
        cambiados = sum(1 for c, d, v in filas if c in cat and cat[c] != [d, v or cat[c][1]])
        for c, d, v in filas:
            extra[c] = (d, v or cat.get(c, [None, "FACULTAD DEMO"])[1])
            for k, lista in _CCOS_DEMO.items():
                _CCOS_DEMO[k] = [(x, d if x == c else y) for x, y in lista]
        self._cat_extra = extra
        n = self.asignar_cecos(asignar_a, [c for c, _, _ in filas], False, email)["hechos"] \
            if asignar_a else 0
        return {"nuevos": nuevos, "cambiados": cambiados, "asignaciones": n}

    def asignar_cecos(self, deptos, codigos, quitar, email) -> dict:
        cat, hechos = self._catalogo_demo(), 0
        for depto in deptos:
            lista = _CCOS_DEMO.setdefault(depto, [])
            for c in codigos:
                if quitar and c in dict(lista):
                    lista.remove((c, dict(lista)[c])); hechos += 1
                elif not quitar and c not in dict(lista) and c in cat:
                    lista.append((c, cat[c][0])); hechos += 1
        return {"hechos": hechos, "con_datos": []}

    def agregar_ceco_ficha(self, depto, codigo, conceptos, email) -> int:
        self.asignar_cecos([depto], [codigo], False, email)
        actual = _CECO_CONCEPTOS_DEMO.setdefault(depto, {}).setdefault(codigo, [])
        nuevos = [c for c in conceptos if c not in actual]
        actual.extend(nuevos)
        return len(nuevos)

    def quitar_ceco_ficha(self, depto, codigo, email) -> int:
        return len(_CECO_CONCEPTOS_DEMO.get(depto, {}).pop(codigo, []))

    def auditoria_cecos(self) -> pd.DataFrame:
        return pd.DataFrame(self._auditoria_cecos, columns=["FECHA", "EMAIL", "ACCION", "DETALLE"])

    _focos_demo: dict = {"Foco Pregrado": 26, "Foco Investigación (Departamentos)": 107,
                         "Facultad de Computación": 2}

    def focos_disponible(self) -> bool:
        return True

    def focos_2027(self) -> pd.DataFrame:
        return pd.DataFrame([(f, n, 0, None) for f, n in sorted(self._focos_demo.items())],
                            columns=["FOCO", "CENTROS", "CUENTAS", "ANTES"])

    def renombrar_foco(self, anterior, nuevo, email) -> dict:
        n = self._focos_demo.pop(anterior, 0)
        self._focos_demo[nuevo] = self._focos_demo.get(nuevo, 0) + n
        return {"cuentas": 0}

    _foco_centros_demo: dict = {"01.01.04.01.01": ("FACULTAD DE COMPUTACION", "Facultad de Computación", "manual"),
                                "01.01.04.06.01": ("GESTION ADMINISTRATIVA SPS FC", "Foco Pregrado", "heredada")}

    def foco_centro_disponible(self) -> bool:
        return True

    def focos_centros_2027(self) -> pd.DataFrame:
        return pd.DataFrame([(c, d, "FACULTAD DEMO", f, o)
                             for c, (d, f, o) in sorted(self._foco_centros_demo.items())],
                            columns=["CENTRO_COSTO", "DESCRIPCION_CC", "DIRECCION", "FOCO",
                                     "ORIGEN_FOCO"])

    def cambiar_foco_centro(self, codigo, foco, email) -> None:
        d, f, _ = self._foco_centros_demo[codigo]
        self._foco_centros_demo[codigo] = (d, foco or "Foco Pregrado",
                                           "manual" if foco else "heredada")

    _permisos_bi_demo: dict = {"focos": {("dsps-bi@ucsp.edu.pe", "Foco Pregrado")},
                               "prefijos": {("focos-aci-bi@ucsp.edu.pe", "01.01.04."):
                                            "Facultad de Computación"}}

    def permisos_bi_disponible(self) -> bool:
        return True

    def _centros_bi_demo(self, correo) -> list[str]:
        d = self._permisos_bi_demo
        focos = {f for c, f in d["focos"] if c == correo}
        pref = [p for c, p in d["prefijos"] if c == correo]
        return sorted(c for c, (_, f, _) in self._foco_centros_demo.items()
                      if f in focos or any(c.startswith(p) for p in pref))

    def cuentas_bi_2027(self) -> pd.DataFrame:
        d = self._permisos_bi_demo
        correos = sorted({c for c, _ in d["focos"]} | {c for c, _ in d["prefijos"]})
        return pd.DataFrame(
            [(c, 0, len(self._centros_bi_demo(c)),
              " · ".join(sorted(f for x, f in d["focos"] if x == c)) or None,
              " · ".join(sorted(p for x, p in d["prefijos"] if x == c)) or None)
             for c in correos], columns=["CORREO", "DEPTO", "CENTRO", "FOCOS", "PREFIJOS"])

    def permisos_bi_cuenta(self, correo: str) -> dict:
        correo, d = correo.strip().lower(), self._permisos_bi_demo
        centros = pd.DataFrame(
            [(c, self._foco_centros_demo[c][0], self._foco_centros_demo[c][1], 1, 1)
             for c in self._centros_bi_demo(correo)],
            columns=["CENTRO_COSTO", "DESCRIPCION_CC", "FOCO", "USUARIOS", "USUARIO_CENTRO"])
        return {"centros": centros,
                "base": pd.DataFrame(columns=["CENTRO_COSTO", "DEPARTAMENTO"]),
                "focos": pd.DataFrame(sorted(f for c, f in d["focos"] if c == correo),
                                      columns=["FOCO"]),
                "prefijos": pd.DataFrame(sorted((p, m) for (c, p), m in d["prefijos"].items()
                                                if c == correo), columns=["PREFIJO", "MOTIVO"])}

    def dar_permiso_bi(self, correo, tipo, valor, email, motivo=None) -> int:
        correo, d = correo.strip().lower(), self._permisos_bi_demo
        if tipo == "FOCO":
            n = (correo, valor) not in d["focos"]
            d["focos"].add((correo, valor))
        else:
            n = (correo, valor) not in d["prefijos"]
            d["prefijos"].setdefault((correo, valor), motivo)
        return int(n)

    def quitar_permiso_bi(self, correo, tipo, valor, email) -> int:
        correo, d = correo.strip().lower(), self._permisos_bi_demo
        if tipo == "FOCO":
            n = (correo, valor) in d["focos"]
            d["focos"].discard((correo, valor))
        else:
            n = d["prefijos"].pop((correo, valor), False) is not False
        return int(n)

    def permisos_usuario(self, email: str) -> pd.DataFrame:
        filas = [u for u in self._usuarios if u["EMAIL"] == email and u.get("ACTIVO", True)]
        return pd.DataFrame(filas, columns=["ROL", "DEPARTAMENTO"])

    def listar_usuarios(self) -> pd.DataFrame:
        return pd.DataFrame(self._usuarios, columns=["EMAIL", "ROL", "DEPARTAMENTO", "ACTIVO"])

    def gestores_investigacion(self, depto: str) -> list[str]:
        return sorted(u["EMAIL"] for u in self._usuarios if u["ROL"] == "INVESTIGACION"
                      and u["DEPARTAMENTO"] == depto and u.get("ACTIVO", True))

    def ultimo_guardado(self, hoja: str, origen: str):
        return None

    def guardar_usuario(self, email, rol, departamento, activo=True):
        self._usuarios = [u for u in self._usuarios if (u["EMAIL"], u["ROL"], u["DEPARTAMENTO"])
                          != (email, rol, departamento)]
        self._usuarios.append({"EMAIL": email, "ROL": rol, "DEPARTAMENTO": departamento,
                               "ACTIVO": activo})

    def guardar_usuarios(self, accesos, activo=True):
        for email, rol, departamento in accesos:
            self.guardar_usuario(email, rol, departamento, activo)
        return len(accesos)


# TIMEOUT_CONEXION: segundos que se espera a pytds antes de cortar a la
# fuerza. pytds no siempre respeta su propio login_timeout durante el
# handshake TLS; si la red lo bloquea en silencio (firewall que descarta
# en vez de rechazar), la app se queda colgada sin ningún error visible.
# Se corre pytds.connect() en un hilo aparte para poder darle un límite
# duro, e imprime cada paso a stdout para que quede en los logs de Cloud.
TIMEOUT_CONEXION = 15

# Permisos de Power BI 2027 que la app puede dar o quitar: tipo → (tabla, columna).
_TABLA_PERMISO_BI = {"FOCO": ("USUARIOS_FOCOS_2027", "FOCO"),
                     "PREFIJO": ("USUARIOS_PREFIJOS_2027", "PREFIJO")}


def _cifrada(conn) -> bool:
    """¿La sesión quedó cifrada con TLS? Se mira el socket de pytds
    (EncryptedSocket), que no exige permisos en la base: las cuentas con
    permisos mínimos (sql/crear_permisos_app.sql) no pueden leer
    sys.dm_exec_connections. Si pytds cambiara por dentro, se pregunta al
    servidor."""
    sock = getattr(getattr(conn, "_tds_socket", None), "sock", None)
    if sock is not None:
        return type(sock).__name__ == "EncryptedSocket"
    cur = conn.cursor()
    cur.execute("SELECT encrypt_option FROM sys.dm_exec_connections WHERE session_id = @@SPID")
    cifrada = str(cur.fetchone()[0]).upper() == "TRUE"
    conn.rollback()
    return cifrada


def _conectar_con_timeout(server, port, database, user, password):
    import certifi
    import pytds

    def _intentar():
        print(f"[sql] conectando a {server}:{port}/{database}...", flush=True)
        t0 = time.time()
        conn = pytds.connect(
            server=server, port=port, database=database,
            user=user, password=password,
            autocommit=False, login_timeout=TIMEOUT_CONEXION,
            # Azure SQL exige TLS (ENCRYPT_REQ); sin cafile, pytds declara
            # "no soporto encriptación" (ENCRYPT_NOT_SUP) y el servidor
            # corta la conexión. certifi.where() da el bundle de CAs
            # públicas que valida el certificado de *.database.windows.net.
            cafile=certifi.where(),
            validate_host=True,   # el certificado debe ser de este servidor
        )
        # Comunicación cifrada obligatoria: si la sesión no quedó con TLS, no se usa
        if not _cifrada(conn):
            conn.close()
            raise ConnectionError("La conexión con la base de datos no está cifrada; "
                                  "se rechazó por seguridad.")
        print(f"[sql] conectado (cifrado TLS) en {time.time() - t0:.1f}s", flush=True)
        return conn

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        futuro = ex.submit(_intentar)
        try:
            return futuro.result(timeout=TIMEOUT_CONEXION + 5)
        except concurrent.futures.TimeoutError:
            print(f"[sql] TIMEOUT forzado tras {TIMEOUT_CONEXION + 5}s: pytds no "
                  "respondió (bloqueo de red a nivel de conexión/TLS, no error "
                  "de login).", flush=True)
            raise TimeoutError(
                f"No se pudo conectar a {server}:{port} en "
                f"{TIMEOUT_CONEXION + 5}s. La conexión se quedó colgada sin "
                "responder (probable bloqueo de red, no credenciales).")


# Los catálogos casi no cambian durante una sesión y Streamlit re-ejecuta el
# script en cada interacción: sin caché, cada tecla abriría varias conexiones
# TLS nuevas a Azure. Se cachean por 10 minutos (por consulta + parámetros).
# Conexiones de lectura compartidas por todas las sesiones. Abrir una conexión
# TLS a Azure cuesta ~0.7 s (más desde Streamlit Cloud): con una por consulta,
# la primera carga de la página tardaba 15-20 s. Con una sola compartida, una
# consulta lenta (el resumen 2026 tarda ~12 s sin caché) congelaba a todos los
# usuarios; con varias, los demás siguen trabajando. Cada conexión la usa una
# consulta a la vez (pytds no admite uso concurrente de una conexión) y se abre
# recién cuando hace falta.
CONEXIONES_LECTURA = 4
_PRECALENTANDO = threading.Lock()   # un solo precalentado a la vez


@st.cache_resource(show_spinner=False)
def _conexion_lectura(server, port, database, user):
    """Grupo de CONEXIONES_LECTURA espacios; cada uno guarda su conexión."""
    grupo = queue.Queue()
    for _ in range(CONEXIONES_LECTURA):
        grupo.put({"conn": None})
    return grupo


# Conexiones de escritura reutilizadas: abrir una conexión TLS nueva en cada
# guardado costaba ~1,2 s desde Streamlit Cloud. Con transacción (autocommit
# OFF); cada guardado termina con COMMIT o ROLLBACK, así que vuelven al grupo
# limpias. Dos: los guardados de distintas personas no se esperan entre sí.
CONEXIONES_ESCRITURA = 2


@st.cache_resource(show_spinner=False)
def _grupo_escritura(server, port, database, user):
    # LIFO: se reutiliza la última conexión usada (la que sigue abierta); la
    # segunda solo se abre si dos personas guardan a la vez
    grupo = queue.LifoQueue()
    for _ in range(CONEXIONES_ESCRITURA):
        grupo.put({"conn": None})
    return grupo


def _cerrar(conn) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _conexion_caida(e: Exception) -> bool:
    """¿El error es de una conexión que Azure ya cerró (y no de la consulta)?
    Los errores que reporta SQL Server son pytds.tds_base.Error; todo lo demás
    (OSError, OpenSSL.SSL.Error con «protocol is shutdown», EOF…) viene de la
    red o del TLS."""
    import pytds
    if isinstance(e, pytds.tds_base.ClosedConnectionError):
        return True
    if not isinstance(e, pytds.tds_base.Error):
        return True
    texto = str(e).lower()
    return any(m in texto for m in ("connection", "socket", "closed", "broken pipe",
                                    "reset by peer", "transport"))


def _consultar(server, port, database, user, password,
               sql: str, params: tuple) -> pd.DataFrame:
    grupo = _conexion_lectura(server, port, database, user)
    t0 = time.perf_counter()
    compartida = grupo.get()          # espera si las 4 están ocupadas
    espera = time.perf_counter() - t0
    t1, filas = time.perf_counter(), None
    try:
        for intento in (1, 2):
            if compartida["conn"] is None:
                nueva = _conectar_con_timeout(server, port, database, user, password)
                # Solo lecturas: sin transacción. Con la transacción implícita de
                # pytds cada lectura terminaba con un ROLLBACK, otro viaje de ida
                # y vuelta a Azure (Brasil): ~1/3 del tiempo de cada consulta.
                nueva.autocommit = True
                compartida["conn"] = nueva
            conn = compartida["conn"]
            try:
                cur = conn.cursor()
                cur.execute(sql, list(params))
                columnas = [d[0] for d in cur.description]
                filas = cur.fetchall()
                return pd.DataFrame(filas, columns=columnas)
            except Exception as e:
                # Conexión caída (Azure cierra las inactivas): se reabre una vez
                print(f"[sql] lectura falló ({e!r}); reconectando", flush=True)
                try:
                    conn.close()
                except Exception:
                    pass
                compartida["conn"] = None
                if intento == 2:
                    raise
    finally:
        grupo.put(compartida)
        anotar_sql(espera, time.perf_counter() - t1, sql,
                   len(filas) if filas is not None else None)


# Catálogos y datos que cambian poco: 1 hora en memoria. Todo guardado desde la
# app vacía esta caché (limpiar_cache), así que lo nuevo se ve al instante; lo
# cambiado directamente en Azure tarda hasta 1 hora (o el botón de
# Administración › Tiempos de respuesta).
@st.cache_data(ttl=3600, show_spinner=False)
def _leer_cacheado(server, port, database, user, password,
                   sql: str, params: tuple) -> pd.DataFrame:
    return _consultar(server, port, database, user, password, sql, params)


# Años cerrados (2026): no cambian, así que se guardan medio día y no se
# borran al guardar. La consulta del resumen 2026 tarda ~10 s en el nivel
# Basic de Azure; así solo la paga el primer usuario.
@st.cache_data(ttl=12 * 3600, show_spinner=False)
def _leer_historico(server, port, database, user, password,
                    sql: str, params: tuple) -> pd.DataFrame:
    return _consultar(server, port, database, user, password, sql, params)


@st.cache_data(ttl=300, show_spinner=False)
def _sp_visible(server, port, database, user, password, nombre: str) -> bool:
    conn = _conectar_con_timeout(server, port, database, user, password)
    try:
        cur = conn.cursor()
        cur.execute("SELECT OBJECT_ID(%s, 'P')", [nombre])
        return cur.fetchone()[0] is not None
    finally:
        conn.close()


@st.cache_data(ttl=20, show_spinner=False)
def _leer_corto(server, port, database, user, password,
                sql: str, params: tuple) -> pd.DataFrame:
    return _consultar(server, port, database, user, password, sql, params)


# Datos que cambian solo desde la app y por acciones de administración
# (permisos de un correo, catálogo y verificación de centros de costo): 5
# minutos. Los guardados de usuarios y de centros la vacían al instante.
@st.cache_data(ttl=300, show_spinner=False)
def _leer_medio(server, port, database, user, password,
                sql: str, params: tuple) -> pd.DataFrame:
    return _consultar(server, port, database, user, password, sql, params)


# Filas de PLANILLA fuera del centro '0' (las NULL se quedan)
SIN_CECO_0 = "(p.CENTRO_COSTO IS NULL OR LTRIM(RTRIM(p.CENTRO_COSTO)) <> '0')"


# Valorización 2027 (PLANILLA): solo cambia al valorizar, al guardar las
# ayudantías de un área (se valorizan al guardar), al importar DDH o al limpiar.
# Se guarda 1 hora y se vacía en esos momentos, no con cada guardado (la
# consulta trae ~9 mil filas y tarda unos segundos en Basic).
@st.cache_data(ttl=3600, show_spinner=False)
def _leer_valorizado(server, port, database, user, password,
                     sql: str, params: tuple) -> pd.DataFrame:
    return _consultar(server, port, database, user, password, sql, params)


class RepositorioSQL:
    """Producción sobre Azure SQL. Requiere secrets['sql'].

    Usa python-tds (import pytds): driver 100% Python, sin dependencias de
    sistema. En Streamlit Community Cloud no se puede instalar ni el ODBC
    Driver 18 de Microsoft (exige su propio repo APT) ni FreeTDS vía apt
    (tdsodbc choca con el unixODBC que ya trae la imagen); pytds evita el
    problema por completo al no necesitar nada fuera de pip.

    Nota de sintaxis: los parámetros usan %s (paramstyle de pytds), no el
    ? de pyodbc/ODBC."""

    modo = "sql"

    def __init__(self, secrets):
        s = secrets["sql"]
        self._server = s["server"]
        self._port = int(s.get("port", 1433))
        self._database = s["database"]
        self._user = s["username"]
        self._password = s["password"]
        # Opcional: credenciales propias para salarios ([sql_rrhh]), de un login
        # de base de datos que sea el único con acceso a Remuneraciones_2027
        try:
            self._rrhh = dict(secrets["sql_rrhh"]) if "sql_rrhh" in secrets else None
        except Exception:
            self._rrhh = None

    @contextmanager
    def _conn(self):
        conn = _conectar_con_timeout(
            self._server, self._port, self._database,
            self._user, self._password)
        try:
            yield conn
        finally:
            conn.close()

    def _leer(self, sql: str, params: tuple = ()) -> pd.DataFrame:
        return _leer_cacheado(self._server, self._port, self._database,
                              self._user, self._password, sql, params)

    def leer_migracion(self, anio: int) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        """Para el CSV de migración a Exactus (src/exportar_exactus.py). Solo lectura y sin caché, en el
        momento: (detalle de la vista del presupuesto con la dimensión de la planilla y el número de
        requerimiento, dimensiones que registró Planeamiento en BD2, equivalencia de centros). Permisos:
        sql/permiso_migracion_exactus.sql. Mismas consultas que la app de pronóstico (azure_ppto.py)."""
        anio = int(anio)
        detalle = f"""
SELECT FUENTE, CENTRO_COSTO, CENTRO_COSTO_REGISTRADO, DESCRIPCION_CC, CUENTA_CONTABLE, CLASIFICACION, MES,
       DIM_PLANILLA, REQUERIMIENTO, SUM(MONTO) AS MONTO
FROM (
    SELECT FUENTE, CENTRO_COSTO, CENTRO_COSTO_REGISTRADO, DESCRIPCION_CC, CUENTA_CONTABLE, CLASIFICACION, MES,
           CASE WHEN FUENTE LIKE 'Planilla%' THEN CAST(LTRIM(RTRIM(DETALLE)) AS nvarchar(50)) END AS DIM_PLANILLA,
           CASE WHEN FUENTE LIKE 'Requerimientos%'
                THEN CAST(LTRIM(RTRIM(LEFT(REFERENCIA, CHARINDEX(N' · ', REFERENCIA + N' · ') - 1))) AS nvarchar(60))
           END AS REQUERIMIENTO,
           CAST(MONTO AS float) AS MONTO
    FROM dbo.vw_PRESUPUESTO_{anio}_DETALLE
) v
GROUP BY FUENTE, CENTRO_COSTO, CENTRO_COSTO_REGISTRADO, DESCRIPCION_CC, CUENTA_CONTABLE, CLASIFICACION, MES,
         DIM_PLANILLA, REQUERIMIENTO"""
        bd2 = f"""
SELECT 'proyecto' AS TIPO, CAST(LTRIM(RTRIM(h.CENTRO_COSTO)) AS nvarchar(100)) AS CLAVE, h.PARTIDA,
       CAST(h.[DIMENSIÓN] AS nvarchar(20)) AS DIMENSION, SUM(CAST(h.MONTO_SOLES AS float)) AS MONTO
FROM PLANEAMIENTO.HST_PRESUPUESTO h
WHERE h.PERIODO = N'{anio}' AND h.FECHA_ACTUALIZACION IS NOT DISTINCT FROM
      (SELECT MAX(x.FECHA_ACTUALIZACION) FROM PLANEAMIENTO.HST_PRESUPUESTO x WHERE x.PERIODO = N'{anio}')
GROUP BY h.CENTRO_COSTO, h.PARTIDA, h.[DIMENSIÓN]
UNION ALL
SELECT 'requerimiento', CAST(LTRIM(RTRIM(r.NUMERO_REQUERIMIENTO)) AS nvarchar(100)), r.PARTIDA,
       CAST(r.DIMENSION AS nvarchar(20)), SUM(CAST(r.MONTO_SOLES AS float))
FROM PLANEAMIENTO.HST_REQUERIMIENTOS r
WHERE r.PERIODO = N'{anio}' AND r.FECHA_ACTUALIZACION IS NOT DISTINCT FROM
      (SELECT MAX(x.FECHA_ACTUALIZACION) FROM PLANEAMIENTO.HST_REQUERIMIENTOS x WHERE x.PERIODO = N'{anio}')
GROUP BY r.NUMERO_REQUERIMIENTO, r.PARTIDA, r.DIMENSION"""

        def tabla(cur, sql):
            cur.execute(sql)
            cols = [c[0] for c in cur.description]
            return pd.DataFrame([tuple(f) for f in cur.fetchall()], columns=cols)

        with self._conn() as conn:
            cur = conn.cursor()
            try:
                det = tabla(cur, detalle)
                dim = tabla(cur, bd2)
                eq = tabla(cur, "SELECT CODIGO_ANTIGUO, CODIGO_NUEVO FROM dbo.EQUIVALENCIA_CECOS")
            finally:
                conn.rollback()
        for c in ("FUENTE", "CENTRO_COSTO", "CENTRO_COSTO_REGISTRADO", "DESCRIPCION_CC", "CUENTA_CONTABLE",
                  "CLASIFICACION", "DIM_PLANILLA", "REQUERIMIENTO"):
            det[c] = det[c].astype("string").str.strip()
        det["MES"] = pd.to_numeric(det["MES"], errors="coerce").astype("Int64")
        det["MONTO"] = det["MONTO"].astype(float)
        for c in ("TIPO", "CLAVE", "PARTIDA", "DIMENSION"):
            dim[c] = dim[c].astype("string").str.strip()
        dim["MONTO"] = dim["MONTO"].astype(float)
        eq = eq.astype("string").apply(lambda s: s.str.strip())
        return det, dim, eq

    def leer_referencias_migracion(self, anio: int) -> dict[str, pd.DataFrame]:
        """Tablas de referencia de la migración a Exactus que existan y tengan filas (las carga el script
        sql/cargar_referencias_migracion_{anio}_privado.sql que genera la app de pronóstico): plantilla del año
        anterior, estacionalidad, estructura de centros v3 y tabla de líneas. Solo lectura, sin caché."""
        from .migracion import TABLAS_REF

        out = {}
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                for clave, (nombre, cols) in TABLAS_REF.items():
                    tabla = f"dbo.{nombre.format(anio=int(anio))}"
                    cur.execute("SELECT OBJECT_ID(%s, 'U')", [tabla])
                    if cur.fetchone()[0] is None:
                        continue
                    cur.execute(f"SELECT {', '.join(c for c, _ in cols)} FROM {tabla}")
                    t = pd.DataFrame([tuple(f) for f in cur.fetchall()], columns=[c for c, _ in cols])
                    if not t.empty:
                        out[clave] = t
            finally:
                conn.rollback()
        return out

    def info_lineas_migracion(self, anio: int) -> dict | None:
        """Estado de la tabla de líneas de la migración: centros, quién y cuándo la guardó (None si no existe)."""
        tabla = f"dbo.MIGRACION_LINEAS_{int(anio)}"
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                cur.execute("SELECT OBJECT_ID(%s, 'U'), COL_LENGTH(%s, 'EMAIL')", [tabla, tabla])
                existe, con_auditoria = cur.fetchone()
                if existe is None:
                    return None
                extra = ", MAX(EMAIL), MAX(ACTUALIZADO)" if con_auditoria else ", NULL, NULL"
                cur.execute(f"SELECT COUNT(*){extra} FROM {tabla}")
                n, email, fecha = cur.fetchone()
            finally:
                conn.rollback()
        return {"centros": n, "email": email, "fecha": fecha, "auditoria": bool(con_auditoria)}

    def guardar_lineas_migracion(self, anio: int, lineas: pd.DataFrame, email: str) -> int:
        """Reemplaza la tabla de líneas (centro v3 → LINEA de Exactus) en una transacción. Permiso:
        sql/permiso_lineas_migracion.sql."""
        tabla = f"dbo.MIGRACION_LINEAS_{int(anio)}"
        ahora = _hora_lima()
        filas = [(str(c), str(l), email, ahora) for c, l in zip(lineas["CENTRO_COSTO"], lineas["LINEA"])]

        def trabajo(cur):
            cur.execute(f"DELETE FROM {tabla}")
            insertar_por_lotes(cur, tabla, ["CENTRO_COSTO", "LINEA", "EMAIL", "ACTUALIZADO"], filas)
        self._transaccion(self._conn(), trabajo)
        return len(filas)

    def departamentos(self):
        df = self._leer("SELECT CODIGO, DESCRIPCION FROM Departamentos ORDER BY CODIGO")
        return list(df.itertuples(index=False, name=None))

    def _cecos_2027(self) -> bool:
        """¿Ya existen los centros de costo 2027 (sql/crear_cecos_2027.sql)?
        Mientras no, la app sigue con el catálogo antiguo CENTROS_COSTOS."""
        df = self._leer("SELECT OBJECT_ID('dbo.CECOS_DEPARTAMENTO_2027', 'U') AS ID")
        return df["ID"].iloc[0] is not None

    def centros_costo(self, origen: str) -> pd.DataFrame:
        if self._cecos_2027():
            # Un código 2027 puede ser de varios departamentos (p. ej. proyectos
            # de la facultad): cada uno lo ve en su lista
            return self._leer(
                "SELECT c.CENTRO_COSTO AS CODIGO_CECO, c.DESCRIPCION_CC AS DESCRIPCION_CECO "
                "FROM CECOS_DEPARTAMENTO_2027 d "
                "JOIN CENTROS_COSTOS_2027 c ON c.CENTRO_COSTO = d.CENTRO_COSTO "
                "WHERE d.DEPARTAMENTO = %s ORDER BY c.CENTRO_COSTO", (origen,))
        # CENTROS_COSTOS.DEPARTAMENTO guarda la descripción del departamento,
        # no el código: se cruza vía Departamentos.
        return self._leer(
            "SELECT c.CENTRO_COSTO AS CODIGO_CECO, c.DESCRIPCION_CC AS DESCRIPCION_CECO "
            "FROM CENTROS_COSTOS c JOIN Departamentos d ON d.DESCRIPCION = c.DEPARTAMENTO "
            "WHERE d.CODIGO = %s ORDER BY c.CENTRO_COSTO", (origen,))

    def tarifas(self, hoja: str) -> dict:
        df = self._leer("SELECT TIPO, TARIFA FROM tarifas_2027 WHERE HOJA_ORIGEN = %s",
                        (hoja,))
        return {t: float(v) for t, v in zip(df["TIPO"], df["TARIFA"])}

    def roster(self, origen: str) -> pd.DataFrame:
        """Padrón del departamento. HORAS_META: horas cronológicas que debe
        sumar el plan de trabajo del docente (40, o menos si es carga parcial)."""
        df = self._leer(
            "SELECT DNI, NOMBRE, MAX(HORAS) AS HORAS_META FROM HORAS_DOCENTES "
            "WHERE DPTO = %s GROUP BY DNI, NOMBRE ORDER BY NOMBRE", (origen,))
        df["HORAS_META"] = pd.to_numeric(df["HORAS_META"], errors="coerce")
        return df

    def estructura_tc(self, origen: str) -> pd.DataFrame:
        """CECO -> conceptos de la ficha TC para el departamento.

        Fuente: la tabla maestra CECO_CONCEPTO_TC (sql/crear_ceco_concepto_tc.sql).
        Mientras no exista, se deriva de las cargas TC que ya hay en
        DATOS_ENTRADA (las tres hojas que procesa sp_ValorizarPlanilla_Total_2026),
        con la limitación de que un concepto guardado con 0 horas en todas las
        hojas TC deja de aparecer. Puede incluir CECOs de otros departamentos
        (docentes transversales)."""
        existe = self._leer("SELECT OBJECT_ID('dbo.CECO_CONCEPTO_TC', 'U') AS ID")
        catalogo = "CENTROS_COSTOS_2027" if self._cecos_2027() else "CENTROS_COSTOS"
        if existe["ID"].iloc[0] is not None:
            return self._leer(
                # CENTRO_COSTO '0' es intencional: horas de Gestión de Dirección
                # que valoriza Desarrollo Humano y se excluyen del reporte. Cuentan
                # en el total de horas del docente (reparto del sueldo en el sp).
                "SELECT t.CENTRO_COSTO AS CODIGO_CECO, "
                "CASE WHEN t.CENTRO_COSTO = '0' THEN N'Gestión de Dirección (sin centro de costo; la valoriza Desarrollo Humano)' "
                "ELSE COALESCE(c.DESCRIPCION_CC, t.CENTRO_COSTO) END AS DESCRIPCION_CECO, "
                "t.CONCEPTO "
                "FROM CECO_CONCEPTO_TC t "
                f"LEFT JOIN {catalogo} c ON c.CENTRO_COSTO = t.CENTRO_COSTO "
                "WHERE t.DEPARTAMENTO = %s AND t.ACTIVO = 1 "
                # Gestión de Dirección (CECO '0') al final
                "ORDER BY CASE WHEN t.CENTRO_COSTO = '0' THEN 1 ELSE 0 END, "
                "t.CENTRO_COSTO, t.CONCEPTO", (origen,))
        # Derivada de los borradores: cambia al guardar
        return self._leer_vivo(
            "SELECT DISTINCT LTRIM(RTRIM(de.CENTRO_COSTO)) AS CODIGO_CECO, "
            "CASE WHEN LTRIM(RTRIM(de.CENTRO_COSTO)) = '0' THEN N'Gestión de Dirección (sin centro de costo; la valoriza Desarrollo Humano)' "
            "ELSE COALESCE(c.DESCRIPCION_CC, LTRIM(RTRIM(de.CENTRO_COSTO))) END AS DESCRIPCION_CECO, "
            "LTRIM(RTRIM(de.CONCEPTO)) AS CONCEPTO "
            "FROM DATOS_ENTRADA de "
            "LEFT JOIN CENTROS_COSTOS c ON c.CENTRO_COSTO = LTRIM(RTRIM(de.CENTRO_COSTO)) "
            "WHERE de.ORIGEN = %s "
            "AND de.HOJA_ORIGEN IN ('1. Plan TC-I', 'Plan TC-II', 'Plan TC Transversales') "
            "AND NULLIF(LTRIM(RTRIM(de.CONCEPTO)), '') IS NOT NULL "
            "AND LTRIM(RTRIM(de.CONCEPTO)) <> '0' "
            "ORDER BY CODIGO_CECO, CONCEPTO", (origen,))

    def horas_dictado_prelim(self, origen: str) -> pd.DataFrame:
        """Horas de dictado preliminares 2027 del departamento (DNI, hoja, centro
        de costo, horas académicas) para precargar el Plan TC
        (sql/crear_horas_dictado_prelim_2027.sql). Vacío si no hay tabla."""
        vacio = pd.DataFrame(columns=["DNI", "HOJA_ORIGEN", "CENTRO_COSTO", "HORAS"])
        existe = self._leer("SELECT OBJECT_ID('dbo.HORAS_DICTADO_PRELIM_2027', 'U') AS ID")
        if existe["ID"].iloc[0] is None:
            return vacio
        df = self._leer("SELECT DNI, HOJA_ORIGEN, CENTRO_COSTO, CAST(HORAS AS float) AS HORAS "
                        "FROM HORAS_DICTADO_PRELIM_2027 WHERE DPTO = %s", (origen,))
        return df if not df.empty else vacio

    def areas(self) -> list[tuple]:
        """Áreas no académicas que presupuestan ayudantías (sql/crear_areas_2027.sql).
        Vacío mientras no exista la tabla."""
        existe = self._leer("SELECT OBJECT_ID('dbo.AREAS_2027', 'U') AS ID")
        if existe["ID"].iloc[0] is None:
            return []
        df = self._leer("SELECT CODIGO, DESCRIPCION FROM AREAS_2027 WHERE ACTIVO = 1 "
                        "ORDER BY DESCRIPCION")
        return list(df.itertuples(index=False, name=None))

    def centros_costo_area(self, area: str) -> pd.DataFrame:
        """Centros de costo 2027 de la dirección del área. Si el área tiene
        PREFIJO_CECO (sql/areas_dga_comunidad_2027.sql), solo los de su
        dirección que empiezan con él: Comunidad Universitaria no es una
        dirección del catálogo, son los 01.03.01.04.* de Persona y Cultura."""
        prefijo = self._leer("SELECT COL_LENGTH('dbo.AREAS_2027', 'PREFIJO_CECO') AS L")
        filtro = ("AND (a.PREFIJO_CECO IS NULL OR c.CENTRO_COSTO LIKE a.PREFIJO_CECO + '%%') "
                  if prefijo["L"].iloc[0] is not None else "")
        return self._leer(
            "SELECT c.CENTRO_COSTO AS CODIGO_CECO, c.DESCRIPCION_CC AS DESCRIPCION_CECO "
            "FROM AREAS_2027 a JOIN CENTROS_COSTOS_2027 c ON c.DIRECCION = a.DIRECCION "
            f"WHERE a.CODIGO = %s {filtro}ORDER BY c.CENTRO_COSTO", (area,))

    def todos_centros_costo(self) -> pd.DataFrame:
        tabla = "CENTROS_COSTOS_2027" if self._cecos_2027() else "CENTROS_COSTOS"
        return self._leer(
            "SELECT DISTINCT CENTRO_COSTO AS CODIGO_CECO, DESCRIPCION_CC AS DESCRIPCION_CECO "
            f"FROM {tabla} ORDER BY CENTRO_COSTO")

    def carga_academica(self, actual: bool = True) -> pd.DataFrame:
        """Filas de la hoja Carga Academica en DATOS_ENTRADA. actual=True: las
        de PRESUPUESTO (2027); False: las del Excel 2026 (PRESUPUESTO NULL),
        que sirven de punto de partida."""
        filtro = "PRESUPUESTO = %s" if actual else "PRESUPUESTO IS NULL"
        params = (CARGA_ACADEMICA["hoja"], CARGA_ACADEMICA["origen"]) + (
            (PRESUPUESTO,) if actual else ())
        if not actual and self._cecos_2027():
            # 2026 con los centros de costo pasados a la codificación 2027
            return self._leer(
                "SELECT LTRIM(RTRIM(d.MES)) AS MES, "
                "COALESCE(e.CODIGO_NUEVO, LTRIM(RTRIM(d.CENTRO_COSTO))) AS CENTRO_COSTO, "
                "LTRIM(RTRIM(d.CONCEPTO)) AS CONCEPTO, CAST(SUM(d.IMPORTE) AS float) AS IMPORTE "
                "FROM DATOS_ENTRADA d LEFT JOIN EQUIVALENCIA_CECOS e "
                "ON e.CODIGO_ANTIGUO = LTRIM(RTRIM(d.CENTRO_COSTO)) "
                "WHERE d.HOJA_ORIGEN = %s AND d.ORIGEN = %s AND d." + filtro + " "
                "GROUP BY LTRIM(RTRIM(d.MES)), COALESCE(e.CODIGO_NUEVO, LTRIM(RTRIM(d.CENTRO_COSTO))), "
                "LTRIM(RTRIM(d.CONCEPTO))", params)
        leer = self._leer_vivo if actual else self._leer
        return leer(
            "SELECT LTRIM(RTRIM(MES)) AS MES, LTRIM(RTRIM(CENTRO_COSTO)) AS CENTRO_COSTO, "
            "LTRIM(RTRIM(CONCEPTO)) AS CONCEPTO, CAST(IMPORTE AS float) AS IMPORTE "
            "FROM DATOS_ENTRADA WHERE HOJA_ORIGEN = %s AND ORIGEN = %s AND " + filtro,
            params)

    def horas_dtc(self) -> pd.DataFrame:
        """Horas académicas de dictado de los planes TC 2027 por docente, centro
        de costo y semestre: las que sp_Valorizar_CargaAcademica_2027 resta de
        las horas de titulares (mismo filtro y misma regla de semestre: MES
        1-7 -> 2027-1, 8-12 -> 2027-2)."""
        sem1, sem2 = CARGA_ACADEMICA["semestres"]
        return self._leer_vivo(
            "SELECT MES, CENTRO_COSTO, ORIGEN, DNI, NOMBRE, "
            "CAST(SUM(HORAS) AS float) AS HORAS FROM ("
            "  SELECT CASE WHEN TRY_CAST(MES AS INT) BETWEEN 1 AND 7 THEN %s "
            "              WHEN TRY_CAST(MES AS INT) BETWEEN 8 AND 12 THEN %s END AS MES, "
            "  LTRIM(RTRIM(CENTRO_COSTO)) AS CENTRO_COSTO, ORIGEN, DNI, NOMBRE, "
            "  ISNULL(HORAS, 0) AS HORAS "
            "  FROM DATOS_ENTRADA "
            "  WHERE LTRIM(RTRIM(HOJA_ORIGEN)) IN ('Plan TC Transversales', '1. Plan TC-I', 'Plan TC-II') "
            "  AND LTRIM(RTRIM(CONCEPTO)) = %s AND PRESUPUESTO = %s"
            ") t GROUP BY MES, CENTRO_COSTO, ORIGEN, DNI, NOMBRE",
            (sem1, sem2, CONCEPTO_ACADEMICAS, PRESUPUESTO))

    def limpiar_cache(self):
        """Tras cambiar catálogos o datos de Desarrollo Humano: la consulta debe
        ver lo recién cargado, no la copia cacheada."""
        _leer_cacheado.clear()
        _leer_corto.clear()
        _leer_medio.clear()
        _leer_valorizado.clear()

    def limpiar_cache_trabajo(self):
        """Tras guardar o valorizar: solo cambian los borradores, la valorización
        y los estados (caché corta). Los catálogos se quedan: vaciarlos en cada
        guardado (cada minuto con el guardado automático) obligaba a volver a
        leer padrón, centros de costo y estructura TC de la base en el siguiente
        clic."""
        _leer_corto.clear()

    def precalentar(self):
        """Carga en la caché los catálogos de todos los departamentos y el
        resumen 2026, para que el primer usuario no espere. Lo llama la
        pantalla de login (la visita automática de cada hora pasa por ahí).
        Solo datos no confidenciales."""
        import time as _t
        t0 = _t.time()
        deptos = [d for d, _ in self.departamentos()]
        self.todos_centros_costo()
        for d in deptos:
            self.centros_costo(d)
            self.roster(d)
            self.estructura_tc(d)
            self.horas_dictado_prelim(d)
        for a, _ in self.areas():
            self.centros_costo_area(a)
        for hoja, cfg in PLANILLAS.items():
            if cfg["tarifa"] in ("catalogo", "fija"):
                self.tarifas(hoja)
        self.valorizacion(2026, deptos)
        print(f"[cache] precalentada en {_t.time() - t0:.1f}s", flush=True)

    def precalentar_en_segundo_plano(self):
        """precalentar() en un hilo aparte, uno a la vez: la pantalla de login
        responde al instante aunque la caché tarde en llenarse."""
        if not _PRECALENTANDO.acquire(blocking=False):
            return

        def tarea():
            try:
                self.precalentar()
            except Exception as ex:
                print(f"[cache] no se pudo precalentar: {ex!r}", flush=True)
            finally:
                _PRECALENTANDO.release()

        threading.Thread(target=tarea, daemon=True, name="precalentar").start()

    def _leer_medio(self, sql: str, params: tuple = ()) -> pd.DataFrame:
        return _leer_medio(self._server, self._port, self._database,
                           self._user, self._password, sql, params)

    def _leer_vivo(self, sql: str, params: tuple = ()) -> pd.DataFrame:
        """Datos que cambian con el trabajo de los usuarios (borradores,
        estados): caché de pocos segundos, que se limpia al escribir."""
        return _leer_corto(self._server, self._port, self._database,
                           self._user, self._password, sql, params)

    def entrada(self, origen: str) -> pd.DataFrame:
        """Todo lo guardado en DATOS_ENTRADA por el departamento para este
        PRESUPUESTO (todas las planillas). Sirve para retomar el trabajo y para
        el resumen antes de valorizar."""
        df = self._leer_vivo(
            f"SELECT {', '.join(COLS_ENTRADA)} FROM DATOS_ENTRADA "
            "WHERE ORIGEN = %s AND PRESUPUESTO = %s", (origen, PRESUPUESTO))
        for c in ("HORAS", "IMPORTE", "TARIFA"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        return df

    def guardar_borrador(self, hoja: str, origen: str, filas: list[list],
                         cols: list[str], email: str | None = None,
                         version: int | None = None,
                         sps: tuple = (), al_confirmar=None) -> tuple[int, int | None]:
        """Reemplaza lo guardado de la planilla. version: la que esta sesión vio
        al abrir la planilla (version_planilla); si alguien guardó después,
        lanza ConflictoGuardado y no guarda nada. sps: procedimientos que
        valorizan en la misma transacción (las áreas, que tienen una sola
        planilla); sin sps queda sin valorizar. al_confirmar(nueva versión): se
        llama apenas se confirma la transacción (ver borrador.versiones).
        Devuelve (filas guardadas, nueva versión)."""
        n, nueva = self.guardar(hoja, origen, filas, cols, list(sps), email=email,
                                version=version, al_confirmar=al_confirmar)
        self.limpiar_cache_trabajo()
        if sps:
            _leer_valorizado.clear()
        return n, nueva

    def _control_versiones(self) -> bool:
        """¿Existe GUARDADOS_2027 (sql/crear_guardados_2027.sql)? Sin ella se
        guarda sin detectar conflictos, como antes."""
        df = self._leer("SELECT OBJECT_ID('dbo.GUARDADOS_2027', 'U') AS ID")
        return df["ID"].iloc[0] is not None

    def version_planilla(self, hoja: str, origen: str) -> int | None:
        """Versión guardada de la planilla (0 si nunca se guardó; None sin control)."""
        if not self._control_versiones():
            return None
        df = self._leer_vivo("SELECT VERSION FROM GUARDADOS_2027 WHERE PRESUPUESTO = %s "
                             "AND HOJA_ORIGEN = %s AND ORIGEN = %s", (PRESUPUESTO, hoja, origen))
        return int(df["VERSION"].iloc[0]) if not df.empty else 0

    def valorizar(self, origen: str, sps: list[tuple]) -> None:
        """Ejecuta los sp en una sola transacción: si uno falla, ninguno queda."""
        print(f"[valorizar] {origen}: {[s for s, _ in sps]}", flush=True)
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                for sp, lleva_origen in sps:
                    if lleva_origen:
                        cur.execute(f"EXEC {sp} @OrigenEntrada = %s", [origen])
                    else:
                        cur.execute(f"EXEC {sp}")
                    print(f"[valorizar] EXEC {sp} ok", flush=True)
                conn.commit()
                print("[valorizar] COMMIT", flush=True)
            except Exception as e:
                conn.rollback()
                print(f"[valorizar] ROLLBACK por error: {e!r}", flush=True)
                raise
        self.limpiar_cache_trabajo()
        _leer_valorizado.clear()

    def estado_flujo(self):
        """(estados por departamento, fecha de bloqueo, tablas disponibles).
        Si aún no se ejecutó sql/crear_estado_presupuesto.sql, devuelve
        disponible=False y la app funciona sin bloqueos."""
        existe = self._leer(
            "SELECT OBJECT_ID('dbo.ESTADO_DEPARTAMENTO', 'U') AS E, "
            "OBJECT_ID('dbo.CONFIG_PRESUPUESTO', 'U') AS C")
        if existe["E"].iloc[0] is None or existe["C"].iloc[0] is None:
            return pd.DataFrame(), None, False
        estados = self._leer_vivo(
            "SELECT DEPARTAMENTO, BLOQUEO, CERRADO, FECHA_GUARDADO, FECHA_VALORIZACION, "
            "FECHA_CIERRE FROM ESTADO_DEPARTAMENTO WHERE PRESUPUESTO = %s", (PRESUPUESTO,))
        cfg = self._leer_vivo(
            "SELECT FECHA_BLOQUEO FROM CONFIG_PRESUPUESTO WHERE PRESUPUESTO = %s",
            (PRESUPUESTO,))
        fecha = cfg["FECHA_BLOQUEO"].iloc[0] if not cfg.empty else None
        return estados, fecha, True

    def _escribir(self, sql: str, params: list):
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(sql, params)
            conn.commit()
        _leer_corto.clear()
        _leer_medio.clear()

    def actualizar_estado(self, depto: str, **campos):
        cols = [c for c in campos if c in CAMPOS_ESTADO]
        assert cols and len(cols) == len(campos), campos
        valores = [campos[c] for c in cols]
        sets = ", ".join(f"t.{c} = %s" for c in cols)
        self._escribir(
            "MERGE ESTADO_DEPARTAMENTO AS t "
            "USING (SELECT %s AS PRESUPUESTO, %s AS DEPARTAMENTO) AS s "
            "ON t.PRESUPUESTO = s.PRESUPUESTO AND t.DEPARTAMENTO = s.DEPARTAMENTO "
            f"WHEN MATCHED THEN UPDATE SET {sets}, t.ACTUALIZADO = SYSDATETIME() "
            f"WHEN NOT MATCHED THEN INSERT (PRESUPUESTO, DEPARTAMENTO, {', '.join(cols)}) "
            f"VALUES (s.PRESUPUESTO, s.DEPARTAMENTO, {', '.join(['%s'] * len(cols))});",
            [PRESUPUESTO, depto] + valores + valores)

    # ------------------------------------------------ Desarrollo Humano

    def _auditar(self, cur, email, tabla, accion, dni=None, detalle=None):
        cur.execute("INSERT INTO AUDITORIA_DESARROLLO_HUMANO (EMAIL, TABLA, DNI, ACCION, DETALLE) "
                    "VALUES (%s, %s, %s, %s, %s)", [email, tabla, dni, accion, detalle])

    def _transaccion(self, conn_ctx, trabajo):
        with conn_ctx as conn:
            cur = conn.cursor()
            try:
                trabajo(cur)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        self.limpiar_cache()

    def horas_docentes_todos(self) -> pd.DataFrame:
        df = self._leer_vivo("SELECT DPTO, DNI, NOMBRE, CAST(HORAS AS float) AS HORAS "
                             "FROM HORAS_DOCENTES ORDER BY DPTO, NOMBRE")
        return df

    def horas_tc(self) -> pd.DataFrame:
        """Horas de los planes TC 2027 (TC-I y TC-II) de todos los departamentos,
        por docente, centro de costo y concepto: reporte de Desarrollo Humano."""
        df = self._leer_vivo(
            "SELECT ORIGEN, HOJA_ORIGEN, LTRIM(RTRIM(DNI)) AS DNI, MAX(NOMBRE) AS NOMBRE, "
            "LTRIM(RTRIM(CENTRO_COSTO)) AS CENTRO_COSTO, LTRIM(RTRIM(CONCEPTO)) AS CONCEPTO, "
            "CAST(SUM(ISNULL(HORAS, 0)) AS float) AS HORAS FROM DATOS_ENTRADA "
            "WHERE PRESUPUESTO = %s AND HOJA_ORIGEN IN ('1. Plan TC-I', 'Plan TC-II') "
            "GROUP BY ORIGEN, HOJA_ORIGEN, LTRIM(RTRIM(DNI)), LTRIM(RTRIM(CENTRO_COSTO)), "
            "LTRIM(RTRIM(CONCEPTO))", (PRESUPUESTO,))
        df["HORAS"] = pd.to_numeric(df["HORAS"], errors="coerce")
        return df

    def dni_con_plan_tc(self) -> pd.DataFrame:
        """Docentes que ya tienen plan TC 2027 guardado por su departamento."""
        return self._leer_vivo(
            "SELECT DISTINCT ORIGEN, DNI FROM DATOS_ENTRADA WHERE PRESUPUESTO = %s "
            "AND HOJA_ORIGEN IN ('1. Plan TC-I', 'Plan TC-II')", (PRESUPUESTO,))

    def tarifas_todas(self) -> pd.DataFrame:
        return self._leer_vivo("SELECT HOJA_ORIGEN, TIPO, CAST(TARIFA AS float) AS TARIFA "
                               "FROM tarifas_2027 ORDER BY HOJA_ORIGEN, TIPO")

    def guardar_tarifas(self, cambios: list[tuple], email: str):
        """cambios: (hoja, tipo, tarifa_anterior, tarifa_nueva). Las tarifas no
        son confidenciales: la auditoría guarda los valores.
        Prácticas y puestos nuevos se valorizan con la tarifa vigente: al cambiarla
        se vuelven a valorizar (todos los departamentos) en la misma transacción."""
        def trabajo(cur):
            for hoja, tipo, antes, despues in cambios:
                cur.execute("UPDATE tarifas_2027 SET TARIFA = %s "
                            "WHERE HOJA_ORIGEN = %s AND TIPO = %s", [despues, hoja, tipo])
                self._auditar(cur, email, "tarifas_2027", "CAMBIO",
                              detalle=f"{tipo} ({hoja}): {antes} -> {despues}")
            for sp in sps_por_tarifa(cambios):
                cur.execute(f"EXEC {sp}")   # sin @OrigenEntrada: todos
        self._transaccion(self._conn(), trabajo)
        if sps_por_tarifa(cambios):
            self.limpiar_cache_trabajo()
            _leer_valorizado.clear()

    def agregar_tarifa(self, hoja: str, tipo: str, tarifa: float, email: str):
        """Alta de un tipo de tarifa (sql/permiso_agregar_tarifas.sql). Falla si
        ya existe ese tipo en la planilla (sin distinguir mayúsculas)."""
        def trabajo(cur):
            cur.execute("SELECT COUNT(*) FROM tarifas_2027 WITH (UPDLOCK, HOLDLOCK) "
                        "WHERE HOJA_ORIGEN = %s AND UPPER(LTRIM(RTRIM(TIPO))) = UPPER(%s)",
                        [hoja, tipo])
            if cur.fetchone()[0]:
                raise ValueError(f"«{tipo}» ya existe en {hoja}.")
            cur.execute("INSERT INTO tarifas_2027 (HOJA_ORIGEN, TIPO, TARIFA) VALUES (%s, %s, %s)",
                        [hoja, tipo, tarifa])
            self._auditar(cur, email, "tarifas_2027", "ALTA",
                          detalle=f"{tipo} ({hoja}): {tarifa}")
        self._transaccion(self._conn(), trabajo)
        self.limpiar_cache()   # las grillas leen las tarifas con caché larga

    @contextmanager
    def _conn_rrhh(self):
        c = self._rrhh or {}
        conn = _conectar_con_timeout(
            c.get("server", self._server), int(c.get("port", self._port)),
            c.get("database", self._database), c.get("username", self._user),
            c.get("password", self._password))
        try:
            yield conn
        finally:
            conn.close()

    def remuneraciones(self) -> pd.DataFrame:
        """Salarios 2027. Confidencial: lectura directa, SIN caché (la caché de
        Streamlit es memoria compartida del servidor) y nunca se imprime."""
        cols = ", ".join(DATOS_REMUNERACION + [f"CAST({c} AS float) AS {c}"
                                                for c in COLS_REMUNERACION])
        with self._conn_rrhh() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT {cols} FROM Remuneraciones_2027 ORDER BY Nombre")
            nombres = [d[0] for d in cur.description]
            datos = cur.fetchall()
            conn.rollback()
        return pd.DataFrame(datos, columns=nombres)

    def importar_rrhh(self, docentes: list[list], salarios: list[list], email: str,
                      detalle: str) -> None:
        """Importación de la plantilla única: reemplaza el padrón de docentes TC
        y los salarios 2027. Con una sola cuenta de base de datos va todo en una
        transacción; con [sql_rrhh] (cuenta propia para salarios) son dos, primero
        salarios. La auditoría guarda solo conteos."""
        cols_sal = DATOS_REMUNERACION + COLS_REMUNERACION
        bloqueo = ("DECLARE @r int; EXEC @r = sp_getapplock @Resource = 'IMPORTAR_RRHH', "
                   "@LockMode = 'Exclusive', @LockOwner = 'Transaction', @LockTimeout = 30000; "
                   "IF @r < 0 THROW 50023, 'Otra importación en curso; intenta de nuevo.', 1;")

        def padron(cur):
            cur.execute("DELETE FROM HORAS_DOCENTES")
            insertar_por_lotes(cur, "HORAS_DOCENTES", ["DPTO", "DNI", "NOMBRE", "HORAS"], docentes)
            # Reemplazo completo: el padrón debe quedar exactamente con el
            # archivo (el 19/10/2026 dos importaciones cruzadas duplicaron filas)
            cur.execute("SELECT COUNT(*) FROM HORAS_DOCENTES")
            if cur.fetchone()[0] != len(docentes):
                raise RuntimeError("El padrón no quedó igual al archivo; se revierte.")

        def sueldos(cur):
            cur.execute("DELETE FROM Remuneraciones_2027")
            insertar_por_lotes(cur, "Remuneraciones_2027", cols_sal, salarios)

        if self._rrhh is None:
            def todo(cur):
                cur.execute(bloqueo)
                sueldos(cur)
                padron(cur)
                self._auditar(cur, email, "IMPORTACION", "CARGA EXCEL", detalle=detalle)
            self._transaccion(self._conn(), todo)
        else:
            def solo_sueldos(cur):
                cur.execute(bloqueo)
                sueldos(cur)
            def solo_padron(cur):
                cur.execute(bloqueo)
                padron(cur)
                self._auditar(cur, email, "IMPORTACION", "CARGA EXCEL", detalle=detalle)
            self._transaccion(self._conn_rrhh(), solo_sueldos)
            self._transaccion(self._conn(), solo_padron)

    def auditoria_dh(self) -> pd.DataFrame:
        return self._leer_vivo("SELECT TOP 200 FECHA, EMAIL, TABLA, DNI, ACCION, DETALLE "
                               "FROM AUDITORIA_DESARROLLO_HUMANO ORDER BY ID DESC")

    # ------------------------------------------------ Valorización DDH 2027

    def ddh_disponible(self) -> bool:
        """¿Existe sp_Importar_DDH_2027? Se pregunta con la cuenta que lo
        ejecuta ([sql_rrhh]): OBJECT_ID devuelve NULL si la cuenta no tiene
        permiso sobre el objeto, y la cuenta general no lo tiene."""
        c = self._rrhh or {}
        return _sp_visible(c.get("server", self._server), int(c.get("port", self._port)),
                           c.get("database", self._database), c.get("username", self._user),
                           c.get("password", self._password), "dbo.sp_Importar_DDH_2027")

    def dimensiones_ddh(self) -> pd.DataFrame:
        """Dimensiones de remuneraciones (20 Docencia, 22 Administrativa, ...),
        sin la cabecera 01.00, más las que DDH ya usó en PLANILLA aunque no estén
        en DIMENSIONES (la 33, en las partidas 013 y 014)."""
        return self._leer(
            "SELECT CODIGO_INTERNO AS CODIGO, DESCRIPCION FROM DIMENSIONES "
            "WHERE RIGHT(DIMENSION_CONTABLE, 3) <> '.00' "
            "UNION SELECT DISTINCT DIMENSION, "
            "N'Usada por DDH en 2025-2026 (no está en la tabla DIMENSIONES)' FROM PLANILLA "
            "WHERE ORIGEN_2 = 'DDH' AND AÑO IN ('2025', '2026') AND DIMENSION IS NOT NULL "
            "AND DIMENSION NOT IN (SELECT CODIGO_INTERNO FROM DIMENSIONES) "
            "ORDER BY CODIGO")

    def partidas(self) -> set:
        return set(self._leer("SELECT Codigo FROM PartidaPresupuestal")["Codigo"].astype(str))

    def equivalencia_cecos(self) -> dict:
        df = self._leer("SELECT CODIGO_ANTIGUO, CODIGO_NUEVO FROM EQUIVALENCIA_CECOS")
        return dict(zip(df["CODIGO_ANTIGUO"], df["CODIGO_NUEVO"]))

    def totales_ddh(self) -> pd.DataFrame:
        """Filas e importe total de DDH por año (2026 y 2027), solo agregados."""
        return self._leer_vivo(
            "SELECT AÑO AS ANIO, COUNT(*) AS FILAS, CAST(SUM(IMPORTE) AS float) AS TOTAL "
            "FROM PLANILLA WHERE ORIGEN_2 = 'DDH' AND AÑO IN ('2026', '2027') GROUP BY AÑO")

    def importar_ddh(self, df: pd.DataFrame, email: str) -> dict:
        """Reemplaza la valorización DDH 2027 en PLANILLA, en una transacción.
        Va con la cuenta de Desarrollo Humano ([sql_rrhh]) si está configurada.

        En el nivel Basic de Azure lo que limita es la escritura del log, así que:
          - las filas se cargan con bulk copy (una sola operación, no miles de
            INSERT) en una tabla temporal #CARGA_DDH, que no escribe en el log
            de la base;
          - sp_Importar_DDH_2027 escribe solo las diferencias con lo que ya
            está en PLANILLA (reimportar un archivo corregido toca pocas filas).
        Devuelve {filas, insertadas, borradas}."""
        from decimal import Decimal

        from pytds.tds_base import Column
        from pytds.tds_types import DecimalType, IntType, VarCharType

        columnas = [Column("CENTRO_COSTO", VarCharType(size=50), 0),
                    Column("PARTIDA", VarCharType(size=50), 0),
                    Column("DIMENSION", VarCharType(size=50), 0),
                    Column("MES", IntType(), 0),
                    Column("IMPORTE", DecimalType(precision=10, scale=2), 0),
                    Column("CONCEPTO", VarCharType(size=100), Column.fNullable)]
        filas = [(r.CENTRO_COSTO, r.PARTIDA, r.DIMENSION, int(r.MES),
                  Decimal(f"{r.IMPORTE:.2f}"), r.CONCEPTO or None)
                 for r in df.itertuples(index=False)]
        resultado = {}

        def trabajo(cur):
            cur.execute("DECLARE @r int; EXEC @r = sp_getapplock @Resource = 'IMPORTAR_DDH', "
                        "@LockMode = 'Exclusive', @LockOwner = 'Transaction', "
                        "@LockTimeout = 30000; IF @r < 0 THROW 50033, "
                        "'Otra importación de DDH en curso; intenta de nuevo.', 1;")
            cur.execute("IF OBJECT_ID('tempdb..#CARGA_DDH') IS NOT NULL DROP TABLE #CARGA_DDH; "
                        "CREATE TABLE #CARGA_DDH (CENTRO_COSTO varchar(50) NOT NULL, "
                        "PARTIDA varchar(50) NOT NULL, DIMENSION varchar(50) NOT NULL, "
                        "MES int NOT NULL, IMPORTE decimal(10,2) NOT NULL, "
                        "CONCEPTO varchar(100) NULL)")
            cur.copy_to(table_or_view="#CARGA_DDH", columns=columnas, data=filas,
                        check_constraints=True, tablock=True)
            cur.execute("EXEC sp_Importar_DDH_2027 @Email = %s", [email])
            while cur.description is None and cur.nextset():   # hasta el SELECT final
                pass
            n, insertadas, borradas = cur.fetchone()
            resultado.update(filas=n, insertadas=insertadas, borradas=borradas)
            cur.execute("DROP TABLE #CARGA_DDH")

        t0 = time.time()
        self._transaccion(self._conn_rrhh(), trabajo)
        print(f"[ddh] {resultado} en {time.time() - t0:.1f}s", flush=True)
        return resultado

    # ------------------------------------------------ Limpieza 2027

    def limpieza_disponible(self) -> bool:
        df = self._leer_vivo("SELECT OBJECT_ID('dbo.sp_Limpiar_2027', 'P') AS ID")
        return df["ID"].iloc[0] is not None

    def conteos_2027(self) -> pd.DataFrame:
        """Filas 2027 por departamento: borradores, valorización y estado."""
        return self._leer_vivo(
            "SELECT DEPTO, SUM(B) AS BORRADORES, SUM(V) AS VALORIZACION, SUM(E) AS ESTADO FROM ("
            "  SELECT ORIGEN AS DEPTO, COUNT(*) AS B, 0 AS V, 0 AS E FROM DATOS_ENTRADA "
            "  WHERE PRESUPUESTO = %s GROUP BY ORIGEN "
            "  UNION ALL SELECT ORIGEN_2, 0, COUNT(*), 0 FROM PLANILLA "
            "  WHERE AÑO = '2027' GROUP BY ORIGEN_2 "
            "  UNION ALL SELECT DEPARTAMENTO, 0, 0, 1 FROM ESTADO_DEPARTAMENTO "
            "  WHERE PRESUPUESTO = %s"
            ") t GROUP BY DEPTO ORDER BY DEPTO", (PRESUPUESTO, PRESUPUESTO))

    def limpiar_2027(self, deptos: list | None, borradores: bool, valorizacion: bool,
                     estado: bool, email: str) -> dict:
        """Borra lo elegido del presupuesto 2027 (deptos=None: todos) con
        sp_Limpiar_2027, todo en una transacción. Devuelve las filas borradas."""
        total = {"borradores": 0, "valorizacion": 0, "estado": 0}

        def trabajo(cur):
            for depto in (deptos or [None]):
                cur.execute("EXEC sp_Limpiar_2027 @Departamento = %s, @Borradores = %s, "
                            "@Valorizacion = %s, @Estado = %s, @Email = %s",
                            [depto, borradores, valorizacion, estado, email])
                while cur.description is None and cur.nextset():
                    pass
                b, v, e = cur.fetchone()
                total["borradores"] += b
                total["valorizacion"] += v
                total["estado"] += e

        self._transaccion(self._conn(), trabajo)
        _leer_corto.clear()
        print(f"[limpieza] {email}: {deptos or 'todos'} -> {total}", flush=True)
        return total

    def auditoria_limpieza(self) -> pd.DataFrame:
        return self._leer_vivo("SELECT TOP 50 FECHA, EMAIL, ISNULL(DEPARTAMENTO, 'Todos') AS "
                               "DEPARTAMENTO, BORRADORES, VALORIZACION, ESTADO "
                               "FROM AUDITORIA_LIMPIEZA_2027 ORDER BY ID DESC")

    # ------------------------------------------------ Parámetros 2027

    def parametros(self) -> pd.DataFrame | None:
        """Tasas que leen los sp 2027 (sql/crear_parametros_2027.sql).
        None si la tabla aún no existe."""
        existe = self._leer_vivo("SELECT OBJECT_ID('dbo.PARAMETROS_2027', 'U') AS ID")
        if existe["ID"].iloc[0] is None:
            return None
        return self._leer_vivo("SELECT CODIGO, DESCRIPCION, CAST(VALOR AS float) AS VALOR, "
                               "ACTUALIZADO, EMAIL FROM PARAMETROS_2027 ORDER BY ORDEN")

    def guardar_parametros(self, cambios: list[tuple], email: str):
        """cambios: (codigo, valor_anterior, valor_nuevo). No son confidenciales:
        la auditoría guarda los valores."""
        def trabajo(cur):
            for codigo, antes, despues in cambios:
                cur.execute("UPDATE PARAMETROS_2027 SET VALOR = %s, ACTUALIZADO = SYSDATETIME(), "
                            "EMAIL = %s WHERE CODIGO = %s", [despues, email, codigo])
                cur.execute("INSERT INTO AUDITORIA_PARAMETROS (EMAIL, CODIGO, VALOR_ANTERIOR, "
                            "VALOR_NUEVO) VALUES (%s, %s, %s, %s)", [email, codigo, antes, despues])
        self._transaccion(self._conn(), trabajo)

    def auditoria_parametros(self) -> pd.DataFrame:
        return self._leer_vivo(
            "SELECT TOP 100 a.FECHA, a.EMAIL, p.DESCRIPCION, "
            "CAST(a.VALOR_ANTERIOR AS float) AS VALOR_ANTERIOR, "
            "CAST(a.VALOR_NUEVO AS float) AS VALOR_NUEVO "
            "FROM AUDITORIA_PARAMETROS a LEFT JOIN PARAMETROS_2027 p ON p.CODIGO = a.CODIGO "
            "ORDER BY a.ID DESC")

    def valorizacion(self, anio: int, origenes: list[str]) -> pd.DataFrame:
        """Sin el centro '0' (Gestión de Dirección: la valoriza Desarrollo
        Humano, no el departamento). Montos de PLANILLA por departamento (ORIGEN_2) y planilla (ORIGEN).
        2027: con partida, centro de costo y mes (el reporte los usa). Años
        anteriores: solo el total por departamento y planilla, que es lo único
        que el reporte compara; el detalle (26 mil filas) tardaba ~35 s en Basic,
        el total menos de 1 s. Las columnas de detalle quedan vacías."""
        cols = ["DEPTO", "ORIGEN", "PARTIDA", "DESCRIPCION", "CENTRO_COSTO", "MES", "IMPORTE"]
        if not origenes:
            return pd.DataFrame(columns=cols)
        if anio < 2027:
            # Una sola consulta con todos los departamentos, compartida por
            # todos los usuarios (cada uno filtra lo suyo); medio día en memoria
            sql = ("SELECT p.ORIGEN_2 AS DEPTO, p.ORIGEN, CAST(SUM(p.IMPORTE) AS float) AS IMPORTE "
                   "FROM PLANILLA p WHERE p.AÑO = CAST(%s AS varchar(20)) "
                   f"AND {SIN_CECO_0} "
                   "GROUP BY p.ORIGEN_2, p.ORIGEN")
            todo = _leer_historico(self._server, self._port, self._database, self._user,
                                   self._password, sql, (str(anio),))
            todo = todo.assign(PARTIDA="", DESCRIPCION="", CENTRO_COSTO=None, MES=None)[cols]
            return todo[todo["DEPTO"].isin(origenes)].reset_index(drop=True)
        marcas = ", ".join(["%s"] * len(origenes))
        sql = ("SELECT p.ORIGEN_2 AS DEPTO, p.ORIGEN, p.PARTIDA, pp.Descripcion AS DESCRIPCION, "
               "p.CENTRO_COSTO, p.MES, CAST(SUM(p.IMPORTE) AS float) AS IMPORTE "
               "FROM PLANILLA p LEFT JOIN PartidaPresupuestal pp ON pp.Codigo = p.PARTIDA "
               # AÑO es varchar: compararlo con texto deja usar IX_PLANILLA_ANIO
               # (con un número SQL convierte toda la columna y la recorre entera)
               f"WHERE p.AÑO = CAST(%s AS varchar(20)) AND p.ORIGEN_2 IN ({marcas}) "
               f"AND {SIN_CECO_0} "
               "GROUP BY p.ORIGEN_2, p.ORIGEN, p.PARTIDA, pp.Descripcion, p.CENTRO_COSTO, p.MES")
        return _leer_valorizado(self._server, self._port, self._database, self._user,
                                self._password, sql, (str(anio), *origenes))

    # ------------------------------------------- Gestión de centros de costo
    # sql/crear_gestion_cecos_2027.sql da los permisos de escritura y crea
    # AUDITORIA_CECOS_2027. Solo la usa Presupuesto · administración.

    def gestion_cecos_disponible(self) -> bool:
        df = self._leer_vivo("SELECT OBJECT_ID('dbo.AUDITORIA_CECOS_2027', 'U') AS ID")
        return df["ID"].iloc[0] is not None

    def catalogo_cecos(self) -> pd.DataFrame:
        """Catálogo 2027 con quién usa cada centro: departamentos que pueden
        presupuestarlo, departamentos que lo tienen en la ficha TC y filas
        guardadas en 2027."""
        return self._leer_medio(
            "SELECT c.CENTRO_COSTO, c.DESCRIPCION_CC, c.DIRECCION, "
            "(SELECT STRING_AGG(d.DEPARTAMENTO, ', ') WITHIN GROUP (ORDER BY d.DEPARTAMENTO) "
            " FROM CECOS_DEPARTAMENTO_2027 d WHERE d.CENTRO_COSTO = c.CENTRO_COSTO) AS DEPARTAMENTOS, "
            "(SELECT STRING_AGG(x.DEPARTAMENTO, ', ') WITHIN GROUP (ORDER BY x.DEPARTAMENTO) "
            " FROM (SELECT DISTINCT t.DEPARTAMENTO FROM CECO_CONCEPTO_TC t "
            "       WHERE t.CENTRO_COSTO = c.CENTRO_COSTO AND t.ACTIVO = 1) x) AS FICHA_TC, "
            "ISNULL(f.FILAS, 0) AS FILAS_2027 "
            "FROM CENTROS_COSTOS_2027 c LEFT JOIN (SELECT CENTRO_COSTO, COUNT(*) AS FILAS "
            " FROM DATOS_ENTRADA WHERE PRESUPUESTO = %s GROUP BY CENTRO_COSTO) f "
            " ON f.CENTRO_COSTO = c.CENTRO_COSTO ORDER BY c.CENTRO_COSTO", (PRESUPUESTO,))

    def verificacion_cecos(self) -> dict:
        """Lo que impide presupuestar o no cuadra entre catálogo, asignaciones,
        ficha TC y lo guardado en 2027."""
        leer = lambda sql, params=(): self._leer_medio(sql, params)
        return {
            # Centros de una facultad que ningún departamento puede presupuestar
            "sin_departamento": leer(
                "SELECT c.CENTRO_COSTO, c.DESCRIPCION_CC, c.DIRECCION FROM CENTROS_COSTOS_2027 c "
                "WHERE c.DIRECCION LIKE 'FACULTAD%%' AND NOT EXISTS (SELECT 1 FROM "
                "CECOS_DEPARTAMENTO_2027 d WHERE d.CENTRO_COSTO = c.CENTRO_COSTO) "
                "ORDER BY c.DIRECCION, c.CENTRO_COSTO"),
            "asignados_inexistentes": leer(
                "SELECT d.DEPARTAMENTO, d.CENTRO_COSTO FROM CECOS_DEPARTAMENTO_2027 d "
                "WHERE NOT EXISTS (SELECT 1 FROM CENTROS_COSTOS_2027 c "
                "WHERE c.CENTRO_COSTO = d.CENTRO_COSTO) ORDER BY 1, 2"),
            # '0' es Gestión de Dirección: va sin centro de costo a propósito
            "ficha_inexistentes": leer(
                "SELECT t.DEPARTAMENTO, t.CENTRO_COSTO, STRING_AGG(CAST(t.CONCEPTO AS nvarchar(max)), "
                "' | ') AS CONCEPTOS FROM CECO_CONCEPTO_TC t WHERE t.ACTIVO = 1 AND t.CENTRO_COSTO <> '0' "
                "AND NOT EXISTS (SELECT 1 FROM CENTROS_COSTOS_2027 c WHERE c.CENTRO_COSTO = t.CENTRO_COSTO) "
                "GROUP BY t.DEPARTAMENTO, t.CENTRO_COSTO ORDER BY 1, 2"),
            "datos_fuera": leer(
                "SELECT e.ORIGEN, e.HOJA_ORIGEN, e.CENTRO_COSTO, COUNT(*) AS FILAS, "
                "CASE WHEN c.CENTRO_COSTO IS NULL THEN 'No existe en el catálogo 2027' "
                "ELSE 'No está asignado al departamento' END AS PROBLEMA "
                "FROM DATOS_ENTRADA e LEFT JOIN CENTROS_COSTOS_2027 c ON c.CENTRO_COSTO = e.CENTRO_COSTO "
                "WHERE e.PRESUPUESTO = %s AND e.CENTRO_COSTO <> '0' "
                "AND e.ORIGEN IN (SELECT CODIGO FROM Departamentos) "
                "AND (c.CENTRO_COSTO IS NULL OR NOT EXISTS (SELECT 1 FROM CECOS_DEPARTAMENTO_2027 d "
                "     WHERE d.DEPARTAMENTO = e.ORIGEN AND d.CENTRO_COSTO = e.CENTRO_COSTO)) "
                # Los transversales del plan TC usan centros de otros departamentos
                # que vienen de su ficha: no son un error
                "AND NOT EXISTS (SELECT 1 FROM CECO_CONCEPTO_TC t WHERE t.DEPARTAMENTO = e.ORIGEN "
                "     AND t.CENTRO_COSTO = e.CENTRO_COSTO AND t.ACTIVO = 1) "
                "GROUP BY e.ORIGEN, e.HOJA_ORIGEN, e.CENTRO_COSTO, c.CENTRO_COSTO ORDER BY 1, 2, 3",
                (PRESUPUESTO,)),
            "deptos_sin_cecos": leer(
                "SELECT d.CODIGO AS DEPARTAMENTO FROM Departamentos d WHERE NOT EXISTS "
                "(SELECT 1 FROM CECOS_DEPARTAMENTO_2027 x WHERE x.DEPARTAMENTO = d.CODIGO) ORDER BY 1"),
            # Centros de otra facultad asignados a un departamento. Su facultad es
            # la que tiene más centros suyos. No cuentan las escuelas y programas
            # de pregrado (01.01.FF.03.*): ahí dictan cursos departamentos de otras
            # facultades. Lo dejó a la vista la división de FACI (19/11).
            "otra_facultad": leer(
                "WITH a AS (SELECT d.DEPARTAMENTO, c.CENTRO_COSTO, c.DESCRIPCION_CC, c.DIRECCION "
                "  FROM CECOS_DEPARTAMENTO_2027 d JOIN CENTROS_COSTOS_2027 c "
                "  ON c.CENTRO_COSTO = d.CENTRO_COSTO WHERE c.DIRECCION LIKE 'FACULTAD%%'), "
                "casa AS (SELECT DEPARTAMENTO, DIRECCION FROM (SELECT DEPARTAMENTO, DIRECCION, "
                "  ROW_NUMBER() OVER (PARTITION BY DEPARTAMENTO ORDER BY COUNT(*) DESC) AS N "
                "  FROM a GROUP BY DEPARTAMENTO, DIRECCION) x WHERE N = 1) "
                "SELECT a.DEPARTAMENTO, casa.DIRECCION AS SU_FACULTAD, a.CENTRO_COSTO, "
                "a.DESCRIPCION_CC, a.DIRECCION FROM a JOIN casa ON casa.DEPARTAMENTO = a.DEPARTAMENTO "
                "WHERE a.DIRECCION <> casa.DIRECCION AND SUBSTRING(a.CENTRO_COSTO, 10, 2) <> '03' "
                "ORDER BY 1, 3"),
            # Concepto de ficha con nombre de facultad distinto del centro (nombre
            # anterior a una recodificación), sin distinguir mayúsculas ni tildes
            "ficha_nombre_facultad": leer(
                "SELECT t.DEPARTAMENTO, t.CENTRO_COSTO, t.CONCEPTO, c.DESCRIPCION_CC "
                "FROM CECO_CONCEPTO_TC t JOIN CENTROS_COSTOS_2027 c ON c.CENTRO_COSTO = t.CENTRO_COSTO "
                "WHERE t.ACTIVO = 1 AND t.CONCEPTO COLLATE Latin1_General_CI_AI LIKE 'Facultad%%' "
                "AND LTRIM(RTRIM(t.CONCEPTO)) COLLATE Latin1_General_CI_AI "
                "    <> LTRIM(RTRIM(c.DESCRIPCION_CC)) COLLATE Latin1_General_CI_AI "
                "ORDER BY 1, 2, 3"),
            "permisos_bi_vacios": self._permisos_bi_vacios(),
        }

    def _permisos_bi_vacios(self) -> pd.DataFrame:
        """Permisos de Power BI que no dan acceso a ningún centro 2027: focos sin
        centros (se movieron o se quedaron sin centros) y prefijos que no
        coinciden con ningún código (recodificación). Vacío sin las tablas."""
        existe = self._leer("SELECT OBJECT_ID('dbo.USUARIOS_FOCOS_2027', 'U') AS F, "
                            "OBJECT_ID('dbo.USUARIOS_PREFIJOS_2027', 'U') AS P")
        partes = []
        if existe["F"].iloc[0] is not None:
            partes.append(
                "SELECT 'Foco' AS TIPO, u.FOCO AS VALOR, COUNT(*) AS CUENTAS "
                "FROM USUARIOS_FOCOS_2027 u WHERE NOT EXISTS (SELECT 1 FROM vw_CENTROS_2027_PROYECTO p "
                "JOIN CENTROS_COSTOS_2027 c ON c.CENTRO_COSTO = p.CENTRO_COSTO WHERE p.FOCO = u.FOCO) "
                "GROUP BY u.FOCO")
        if existe["P"].iloc[0] is not None:
            partes.append(
                "SELECT 'Prefijo', u.PREFIJO, COUNT(*) FROM USUARIOS_PREFIJOS_2027 u "
                "WHERE NOT EXISTS (SELECT 1 FROM CENTROS_COSTOS_2027 c "
                "WHERE c.CENTRO_COSTO LIKE u.PREFIJO + '%%') GROUP BY u.PREFIJO")
        if not partes:
            return pd.DataFrame(columns=["TIPO", "VALOR", "CUENTAS"])
        return self._leer_medio(" UNION ALL ".join(partes) + " ORDER BY 1, 2")

    def _auditar_ceco(self, cur, email, accion, detalle):
        cur.execute("INSERT INTO AUDITORIA_CECOS_2027 (FECHA, EMAIL, ACCION, DETALLE) "
                    "VALUES (%s, %s, %s, %s)", [_hora_lima(), email, accion, detalle])

    def _en_transaccion_cecos(self, trabajo):
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                resultado = trabajo(cur)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        self.limpiar_cache()   # catálogos: las planillas deben ver el cambio ya
        return resultado

    def guardar_cecos(self, filas: list[tuple], asignar_a: list[str], email: str) -> dict:
        """Alta o corrección de centros (código, descripción, dirección; la
        dirección vacía conserva la actual) y, si se pide, asignación a
        departamentos. Todo o nada."""
        def trabajo(cur):
            nuevos = cambiados = asignados = 0
            for codigo, desc, direccion in filas:
                cur.execute("SELECT DESCRIPCION_CC, DIRECCION FROM CENTROS_COSTOS_2027 "
                            "WHERE CENTRO_COSTO = %s", [codigo])
                actual = cur.fetchone()
                if actual is None:
                    cur.execute("INSERT INTO CENTROS_COSTOS_2027 (CENTRO_COSTO, DESCRIPCION_CC, "
                                "DIRECCION) VALUES (%s, %s, %s)", [codigo, desc, direccion])
                    nuevos += 1
                    self._auditar_ceco(cur, email, "CATALOGO ALTA",
                                       f"{codigo} · {desc} · {direccion}")
                elif (actual[0], actual[1]) != (desc, direccion or actual[1]):
                    cur.execute("UPDATE CENTROS_COSTOS_2027 SET DESCRIPCION_CC = %s, "
                                "DIRECCION = %s WHERE CENTRO_COSTO = %s",
                                [desc, direccion or actual[1], codigo])
                    cambiados += 1
                    self._auditar_ceco(cur, email, "CATALOGO CAMBIO",
                                       f"{codigo}: «{actual[0]} · {actual[1]}» → "
                                       f"«{desc} · {direccion or actual[1]}»")
                for depto in asignar_a:
                    cur.execute("INSERT INTO CECOS_DEPARTAMENTO_2027 (DEPARTAMENTO, CENTRO_COSTO) "
                                "SELECT %s, %s WHERE NOT EXISTS (SELECT 1 FROM "
                                "CECOS_DEPARTAMENTO_2027 WHERE DEPARTAMENTO = %s AND "
                                "CENTRO_COSTO = %s)", [depto, codigo, depto, codigo])
                    if cur.rowcount:
                        asignados += 1
                        self._auditar_ceco(cur, email, "ASIGNAR", f"{depto} ← {codigo}")
            return {"nuevos": nuevos, "cambiados": cambiados, "asignaciones": asignados}
        return self._en_transaccion_cecos(trabajo)

    def asignar_cecos(self, deptos: list[str], codigos: list[str], quitar: bool,
                      email: str) -> dict:
        """Asigna (o quita) centros a departamentos. No quita un centro en el
        que el departamento ya tiene datos 2027: lo devuelve en con_datos."""
        def trabajo(cur):
            hechos, con_datos = 0, []
            for depto in deptos:
                for codigo in codigos:
                    if quitar:
                        cur.execute("SELECT COUNT(*) FROM DATOS_ENTRADA WHERE PRESUPUESTO = %s "
                                    "AND ORIGEN = %s AND CENTRO_COSTO = %s",
                                    [PRESUPUESTO, depto, codigo])
                        if cur.fetchone()[0]:
                            con_datos.append(f"{depto} · {codigo}")
                            continue
                        cur.execute("DELETE FROM CECOS_DEPARTAMENTO_2027 WHERE DEPARTAMENTO = %s "
                                    "AND CENTRO_COSTO = %s", [depto, codigo])
                    else:
                        cur.execute("INSERT INTO CECOS_DEPARTAMENTO_2027 (DEPARTAMENTO, CENTRO_COSTO) "
                                    "SELECT %s, %s WHERE EXISTS (SELECT 1 FROM CENTROS_COSTOS_2027 "
                                    "WHERE CENTRO_COSTO = %s) AND NOT EXISTS (SELECT 1 FROM "
                                    "CECOS_DEPARTAMENTO_2027 WHERE DEPARTAMENTO = %s AND "
                                    "CENTRO_COSTO = %s)", [depto, codigo, codigo, depto, codigo])
                    if cur.rowcount:
                        hechos += 1
                        self._auditar_ceco(cur, email, "QUITAR" if quitar else "ASIGNAR",
                                           f"{depto} {'→' if quitar else '←'} {codigo}")
            return {"hechos": hechos, "con_datos": con_datos}
        return self._en_transaccion_cecos(trabajo)

    def agregar_ceco_ficha(self, depto: str, codigo: str, conceptos: list[str],
                           email: str) -> int:
        """Agrega (o reactiva) conceptos de un centro en la ficha TC del
        departamento; el centro queda asignado al departamento."""
        def trabajo(cur):
            n = 0
            cur.execute("INSERT INTO CECOS_DEPARTAMENTO_2027 (DEPARTAMENTO, CENTRO_COSTO) "
                        "SELECT %s, %s WHERE NOT EXISTS (SELECT 1 FROM CECOS_DEPARTAMENTO_2027 "
                        "WHERE DEPARTAMENTO = %s AND CENTRO_COSTO = %s)",
                        [depto, codigo, depto, codigo])
            for concepto in conceptos:
                cur.execute("UPDATE CECO_CONCEPTO_TC SET ACTIVO = 1 WHERE DEPARTAMENTO = %s AND "
                            "CENTRO_COSTO = %s AND CONCEPTO = %s AND ACTIVO = 0",
                            [depto, codigo, concepto])
                n += cur.rowcount
                cur.execute("INSERT INTO CECO_CONCEPTO_TC (DEPARTAMENTO, CENTRO_COSTO, CONCEPTO) "
                            "SELECT %s, %s, %s WHERE NOT EXISTS (SELECT 1 FROM CECO_CONCEPTO_TC "
                            "WHERE DEPARTAMENTO = %s AND CENTRO_COSTO = %s AND CONCEPTO = %s)",
                            [depto, codigo, concepto, depto, codigo, concepto])
                n += cur.rowcount
            if n:
                self._auditar_ceco(cur, email, "FICHA TC AGREGAR",
                                   f"{depto} · {codigo}: {' | '.join(conceptos)}")
            return n
        return self._en_transaccion_cecos(trabajo)

    def quitar_ceco_ficha(self, depto: str, codigo: str, email: str) -> int:
        """Desactiva el centro en la ficha TC (no borra). Si el plan TC 2027
        del departamento ya tiene horas ahí, no lo quita (devuelve -1)."""
        def trabajo(cur):
            cur.execute("SELECT COUNT(*) FROM DATOS_ENTRADA WHERE PRESUPUESTO = %s AND ORIGEN = %s "
                        "AND CENTRO_COSTO = %s AND HOJA_ORIGEN IN ('1. Plan TC-I', 'Plan TC-II', "
                        "'Plan TC Transversales')", [PRESUPUESTO, depto, codigo])
            if cur.fetchone()[0]:
                return -1
            cur.execute("UPDATE CECO_CONCEPTO_TC SET ACTIVO = 0 WHERE DEPARTAMENTO = %s AND "
                        "CENTRO_COSTO = %s AND ACTIVO = 1", [depto, codigo])
            n = cur.rowcount
            if n:
                self._auditar_ceco(cur, email, "FICHA TC QUITAR", f"{depto} · {codigo}")
            return n
        return self._en_transaccion_cecos(trabajo)

    def auditoria_cecos(self) -> pd.DataFrame:
        return self._leer_vivo("SELECT TOP 200 FECHA, EMAIL, ACCION, DETALLE "
                               "FROM AUDITORIA_CECOS_2027 ORDER BY ID DESC")

    # ------------------------------------------- Nombres de los focos 2027
    # sql/crear_nombres_focos_2027.sql: FOCOS_NOMBRES_2027 (nombre original →
    # nombre nuevo) que aplica vw_CENTROS_2027_PROYECTO. No toca 2026.

    def focos_disponible(self) -> bool:
        df = self._leer_vivo("SELECT OBJECT_ID('dbo.FOCOS_NOMBRES_2027', 'U') AS ID")
        return df["ID"].iloc[0] is not None

    def focos_2027(self) -> pd.DataFrame:
        """Focos de los centros del catálogo 2027: centros, cuentas con acceso
        por foco y nombres anteriores."""
        return self._leer_vivo(
            "SELECT p.FOCO, COUNT(*) AS CENTROS, "
            "(SELECT COUNT(*) FROM USUARIOS_FOCOS_2027 u WHERE u.FOCO = p.FOCO) AS CUENTAS, "
            "(SELECT STRING_AGG(n.FOCO_ORIGINAL, ' · ') FROM FOCOS_NOMBRES_2027 n "
            " WHERE n.FOCO_NOMBRE = p.FOCO) AS ANTES "
            "FROM vw_CENTROS_2027_PROYECTO p "
            "WHERE p.FOCO IS NOT NULL AND EXISTS (SELECT 1 FROM CENTROS_COSTOS_2027 c "
            " WHERE c.CENTRO_COSTO = p.CENTRO_COSTO) "
            "GROUP BY p.FOCO ORDER BY p.FOCO")

    def renombrar_foco(self, anterior: str, nuevo: str, email: str) -> dict:
        """Cambia el nombre que se ve de un foco 2027. Todos los nombres
        originales que hoy se ven como «anterior» pasan a verse como «nuevo»; si
        «nuevo» ya existe, los dos focos quedan juntos. Las cuentas con acceso
        por ese foco (USUARIOS_FOCOS_2027) pasan al nombre nuevo. Todo o nada."""
        def trabajo(cur):
            cur.execute("SELECT FOCO_ORIGINAL FROM FOCOS_NOMBRES_2027 WHERE FOCO_NOMBRE = %s",
                        [anterior])
            originales = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT COUNT(*) FROM FOCOS_NOMBRES_2027 WHERE FOCO_ORIGINAL = %s",
                        [anterior])
            if not cur.fetchone()[0]:
                originales.append(anterior)   # se ve con su nombre original
            for original in originales:
                if original == nuevo:          # vuelve a su nombre original
                    cur.execute("DELETE FROM FOCOS_NOMBRES_2027 WHERE FOCO_ORIGINAL = %s",
                                [original])
                    continue
                cur.execute("UPDATE FOCOS_NOMBRES_2027 SET FOCO_NOMBRE = %s "
                            "WHERE FOCO_ORIGINAL = %s", [nuevo, original])
                if not cur.rowcount:
                    cur.execute("INSERT INTO FOCOS_NOMBRES_2027 (FOCO_ORIGINAL, FOCO_NOMBRE) "
                                "VALUES (%s, %s)", [original, nuevo])
            # Cuentas: pasan al nombre nuevo; si ya lo tenían, sobra la fila vieja.
            # (La comparación no distingue mayúsculas: cambiar solo mayúsculas
            # actualiza la fila y no la borra.)
            cur.execute("UPDATE u SET FOCO = %s FROM USUARIOS_FOCOS_2027 u WHERE u.FOCO = %s "
                        "AND NOT EXISTS (SELECT 1 FROM USUARIOS_FOCOS_2027 x WHERE "
                        "x.CORREO_ELECTRONICO = u.CORREO_ELECTRONICO AND x.FOCO = %s "
                        "AND x.FOCO <> %s)", [nuevo, anterior, nuevo, anterior])
            cuentas = cur.rowcount
            cur.execute("DELETE FROM USUARIOS_FOCOS_2027 WHERE FOCO = %s AND FOCO <> %s",
                        [anterior, nuevo])
            cuentas += cur.rowcount
            self._auditar_ceco(cur, email, "FOCO NOMBRE",
                               f"«{anterior}» → «{nuevo}» ({cuentas} cuenta(s) con acceso)")
            return {"cuentas": cuentas}
        return self._en_transaccion_cecos(trabajo)

    def foco_centro_disponible(self) -> bool:
        """sql/crear_foco_por_centro_2027.sql: PROYECTO opcional y permiso de
        escritura de la app en CLASIFICACION_CECOS_2027."""
        df = self._leer_vivo(
            "SELECT CAST(ISNULL((SELECT is_nullable FROM sys.columns WHERE object_id = "
            "OBJECT_ID('dbo.CLASIFICACION_CECOS_2027') AND name = 'PROYECTO'), 0) AS int) "
            "* ISNULL(HAS_PERMS_BY_NAME('dbo.CLASIFICACION_CECOS_2027', 'OBJECT', 'INSERT'), 0) "
            "AS OK")
        return bool(df["OK"].iloc[0])

    def focos_centros_2027(self) -> pd.DataFrame:
        """Foco de cada centro del catálogo 2027 y de dónde sale (manual,
        heredado del centro antiguo o de su grupo)."""
        return self._leer_vivo(
            "SELECT c.CENTRO_COSTO, c.DESCRIPCION_CC, c.DIRECCION, p.FOCO, p.ORIGEN_FOCO "
            "FROM CENTROS_COSTOS_2027 c LEFT JOIN vw_CENTROS_2027_PROYECTO p "
            "ON p.CENTRO_COSTO = c.CENTRO_COSTO ORDER BY c.CENTRO_COSTO")

    def cambiar_foco_centro(self, codigo: str, foco: str | None, email: str) -> None:
        """Foco manual del centro (CLASIFICACION_CECOS_2027.FOCO). foco None:
        vuelve al heredado (si la fila no tiene proyecto manual, se borra)."""
        def trabajo(cur):
            cur.execute("SELECT FOCO FROM vw_CENTROS_2027_PROYECTO WHERE CENTRO_COSTO = %s",
                        [codigo])
            fila = cur.fetchone()
            antes = fila[0] if fila else None
            if foco:
                cur.execute("UPDATE CLASIFICACION_CECOS_2027 SET FOCO = %s "
                            "WHERE CENTRO_COSTO = %s", [foco, codigo])
                if not cur.rowcount:
                    cur.execute("INSERT INTO CLASIFICACION_CECOS_2027 (CENTRO_COSTO, PROYECTO, "
                                "COMENTARIO, FOCO) VALUES (%s, NULL, %s, %s)",
                                [codigo, "Foco cambiado en la app", foco])
            else:
                cur.execute("UPDATE CLASIFICACION_CECOS_2027 SET FOCO = NULL "
                            "WHERE CENTRO_COSTO = %s", [codigo])
                cur.execute("DELETE FROM CLASIFICACION_CECOS_2027 WHERE CENTRO_COSTO = %s "
                            "AND PROYECTO IS NULL AND FOCO IS NULL", [codigo])
            cur.execute("SELECT FOCO FROM vw_CENTROS_2027_PROYECTO WHERE CENTRO_COSTO = %s",
                        [codigo])
            fila = cur.fetchone()
            despues = fila[0] if fila else None
            self._auditar_ceco(cur, email, "FOCO CENTRO",
                               f"{codigo}: «{antes or '(sin foco)'}» → «{despues or '(sin foco)'}»"
                               + ("" if foco else " (vuelve al heredado)"))
        self._en_transaccion_cecos(trabajo)

    # ------------------------------------------- Permisos de Power BI 2027
    # sql/crear_permisos_powerbi_2027.sql. Lo que ve cada cuenta sale de
    # vw_USUARIOS_CECOS_2027: USUARIOS (solo se lee) + focos + prefijos.

    def permisos_bi_disponible(self) -> bool:
        df = self._leer_vivo(
            "SELECT ISNULL(HAS_PERMS_BY_NAME('dbo.USUARIOS_FOCOS_2027', 'OBJECT', 'INSERT'), 0) "
            "* ISNULL(HAS_PERMS_BY_NAME('dbo.USUARIOS_PREFIJOS_2027', 'OBJECT', 'INSERT'), 0) "
            "* ISNULL(HAS_PERMS_BY_NAME('dbo.vw_USUARIOS_CECOS_2027', 'OBJECT', 'SELECT'), 0) "
            "* ISNULL(HAS_PERMS_BY_NAME('dbo.USUARIOS', 'OBJECT', 'SELECT'), 0) AS OK")
        return bool(df["OK"].iloc[0])

    def cuentas_bi_2027(self) -> pd.DataFrame:
        """Una fila por cuenta: centros 2027 que ve con cada rol de Power BI,
        focos y prefijos dados."""
        return self._leer_vivo(
            "WITH v AS (SELECT CORREO_ELECTRONICO AS CORREO, "
            " COUNT(DISTINCT CASE WHEN TIPO = 'DEPARTAMENTO' THEN CENTRO_COSTO_2027 END) AS DEPTO, "
            " COUNT(DISTINCT CASE WHEN TIPO = 'CENTRO' THEN CENTRO_COSTO_2027 END) AS CENTRO "
            " FROM vw_USUARIOS_CECOS_2027 GROUP BY CORREO_ELECTRONICO), "
            "f AS (SELECT LOWER(LTRIM(RTRIM(CORREO_ELECTRONICO))) AS CORREO, "
            " STRING_AGG(FOCO, ' · ') WITHIN GROUP (ORDER BY FOCO) AS FOCOS "
            " FROM USUARIOS_FOCOS_2027 GROUP BY LOWER(LTRIM(RTRIM(CORREO_ELECTRONICO)))), "
            "p AS (SELECT LOWER(LTRIM(RTRIM(CORREO_ELECTRONICO))) AS CORREO, "
            " STRING_AGG(PREFIJO, ' · ') WITHIN GROUP (ORDER BY PREFIJO) AS PREFIJOS "
            " FROM USUARIOS_PREFIJOS_2027 GROUP BY LOWER(LTRIM(RTRIM(CORREO_ELECTRONICO)))), "
            "c AS (SELECT CORREO FROM v UNION SELECT CORREO FROM f UNION SELECT CORREO FROM p) "
            "SELECT c.CORREO, ISNULL(v.DEPTO, 0) AS DEPTO, ISNULL(v.CENTRO, 0) AS CENTRO, "
            "f.FOCOS, p.PREFIJOS FROM c LEFT JOIN v ON v.CORREO = c.CORREO "
            "LEFT JOIN f ON f.CORREO = c.CORREO LEFT JOIN p ON p.CORREO = c.CORREO "
            "ORDER BY c.CORREO")

    def permisos_bi_cuenta(self, correo: str) -> dict:
        """Lo que ve una cuenta: centros 2027 (con qué rol), su acceso base en
        USUARIOS (solo lectura), focos y prefijos."""
        correo = correo.strip().lower()
        centros = self._leer_vivo(
            "SELECT v.CENTRO_COSTO_2027 AS CENTRO_COSTO, cc.DESCRIPCION_CC, p.FOCO, "
            "MAX(CASE WHEN v.TIPO = 'DEPARTAMENTO' THEN 1 ELSE 0 END) AS USUARIOS, "
            "MAX(CASE WHEN v.TIPO = 'CENTRO' THEN 1 ELSE 0 END) AS USUARIO_CENTRO "
            "FROM vw_USUARIOS_CECOS_2027 v "
            "LEFT JOIN CENTROS_COSTOS_2027 cc ON cc.CENTRO_COSTO = v.CENTRO_COSTO_2027 "
            "LEFT JOIN vw_CENTROS_2027_PROYECTO p ON p.CENTRO_COSTO = v.CENTRO_COSTO_2027 "
            "WHERE v.CORREO_ELECTRONICO = %s "
            "GROUP BY v.CENTRO_COSTO_2027, cc.DESCRIPCION_CC, p.FOCO ORDER BY v.CENTRO_COSTO_2027",
            (correo,))
        base = self._leer_vivo(
            "SELECT NULLIF(LTRIM(RTRIM(CENTRO_COSTO)), '') AS CENTRO_COSTO, "
            "NULLIF(LTRIM(RTRIM(DESCRIPCION)), '') AS DEPARTAMENTO FROM USUARIOS "
            "WHERE LOWER(LTRIM(RTRIM(CORREO_ELECTRONICO))) = %s ORDER BY 1, 2", (correo,))
        focos = self._leer_vivo(
            "SELECT FOCO FROM USUARIOS_FOCOS_2027 "
            "WHERE LOWER(LTRIM(RTRIM(CORREO_ELECTRONICO))) = %s ORDER BY FOCO", (correo,))
        prefijos = self._leer_vivo(
            "SELECT PREFIJO, MOTIVO FROM USUARIOS_PREFIJOS_2027 "
            "WHERE LOWER(LTRIM(RTRIM(CORREO_ELECTRONICO))) = %s ORDER BY PREFIJO", (correo,))
        return {"centros": centros, "base": base, "focos": focos, "prefijos": prefijos}

    def dar_permiso_bi(self, correo: str, tipo: str, valor: str, email: str,
                       motivo: str | None = None) -> int:
        """tipo FOCO (USUARIOS_FOCOS_2027) o PREFIJO (USUARIOS_PREFIJOS_2027).
        Devuelve 0 si la cuenta ya lo tenía."""
        correo = correo.strip().lower()
        tabla, col = _TABLA_PERMISO_BI[tipo]

        def trabajo(cur):
            cur.execute(f"SELECT COUNT(*) FROM {tabla} WHERE LOWER(LTRIM(RTRIM("
                        f"CORREO_ELECTRONICO))) = %s AND {col} = %s", [correo, valor])
            if cur.fetchone()[0]:
                return 0
            if tipo == "PREFIJO":
                cur.execute(f"INSERT INTO {tabla} (CORREO_ELECTRONICO, {col}, MOTIVO) "
                            "VALUES (%s, %s, %s)", [correo, valor, motivo or None])
            else:
                cur.execute(f"INSERT INTO {tabla} (CORREO_ELECTRONICO, {col}) VALUES (%s, %s)",
                            [correo, valor])
            self._auditar_ceco(cur, email, "PERMISO BI",
                               f"{correo}: + {tipo.lower()} «{valor}»"
                               + (f" ({motivo})" if motivo else ""))
            return 1
        return self._en_transaccion_cecos(trabajo)

    def quitar_permiso_bi(self, correo: str, tipo: str, valor: str, email: str) -> int:
        correo = correo.strip().lower()
        tabla, col = _TABLA_PERMISO_BI[tipo]

        def trabajo(cur):
            cur.execute(f"DELETE FROM {tabla} WHERE LOWER(LTRIM(RTRIM(CORREO_ELECTRONICO))) = %s "
                        f"AND {col} = %s", [correo, valor])
            n = cur.rowcount
            if n:
                self._auditar_ceco(cur, email, "PERMISO BI",
                                   f"{correo}: − {tipo.lower()} «{valor}»")
            return n
        return self._en_transaccion_cecos(trabajo)

    def permisos_usuario(self, email: str) -> pd.DataFrame:
        """Roles activos del correo (ver sql/crear_usuarios_planillas.sql).
        Se lee en cada clic: caché de 5 minutos, vaciada al cambiar accesos."""
        return self._leer_medio(
            "SELECT ROL, DEPARTAMENTO FROM USUARIOS_PLANILLAS "
            "WHERE LOWER(EMAIL) = %s AND ACTIVO = 1", (email.lower(),))

    def listar_usuarios(self) -> pd.DataFrame:
        return self._leer_vivo(
            "SELECT EMAIL, ROL, DEPARTAMENTO, ACTIVO FROM USUARIOS_PLANILLAS "
            "ORDER BY EMAIL, ROL, DEPARTAMENTO")

    def _hay_bitacora(self) -> bool:
        """¿Existe BITACORA_GUARDADOS_2027 (sql/crear_bitacora_guardados_2027.sql)?"""
        df = self._leer("SELECT OBJECT_ID('dbo.BITACORA_GUARDADOS_2027', 'U') AS ID")
        return df["ID"].iloc[0] is not None

    def historial_guardados(self, origenes=None, limite: int = 500) -> pd.DataFrame | None:
        """Últimos guardados (más recientes primero). None si falta la tabla."""
        if not self._hay_bitacora():
            return None
        filtro, params = "", [PRESUPUESTO]
        if origenes is not None:
            if not origenes:
                return pd.DataFrame(columns=COLS_BITACORA)
            filtro = f" AND ORIGEN IN ({', '.join(['%s'] * len(origenes))})"
            params += list(origenes)
        df = self._leer_vivo(
            f"SELECT TOP {int(limite)} {', '.join(COLS_BITACORA)} FROM BITACORA_GUARDADOS_2027 "
            f"WHERE PRESUPUESTO = %s{filtro} ORDER BY FECHA DESC, ID DESC", tuple(params))
        df["VALORIZADO"] = df["VALORIZADO"].astype(bool)
        return df

    def seguimiento(self) -> dict:
        """Datos del panel de seguimiento, para todos los departamentos a la vez:
        planillas guardadas (filas por planilla), docentes TC del padrón con
        horas y con sus horas completas por semestre, y monto valorizado 2027.
        Solo conteos y totales: nada de nombres ni salarios."""
        planillas = self._leer_vivo(
            "SELECT ORIGEN, HOJA_ORIGEN, COUNT(*) AS FILAS FROM DATOS_ENTRADA "
            "WHERE PRESUPUESTO = %s GROUP BY ORIGEN, HOJA_ORIGEN", (PRESUPUESTO,))
        # Mismas reglas que la ficha: cuenta todo menos las horas académicas de
        # dictado (ya entran convertidas) y la meta es la del padrón (40 si no hay)
        docentes = self._leer_vivo(
            "WITH padron AS (SELECT DPTO, DNI, MAX(HORAS) AS META FROM HORAS_DOCENTES "
            "                GROUP BY DPTO, DNI), "
            "hojas AS (SELECT '1. Plan TC-I' AS HOJA UNION ALL SELECT 'Plan TC-II'), "
            "horas_plan AS (SELECT ORIGEN, HOJA_ORIGEN, DNI, SUM(HORAS) AS H FROM DATOS_ENTRADA "
            "         WHERE PRESUPUESTO = %s AND HOJA_ORIGEN IN ('1. Plan TC-I', 'Plan TC-II') "
            "         AND LTRIM(RTRIM(CONCEPTO)) <> %s GROUP BY ORIGEN, HOJA_ORIGEN, DNI) "
            "SELECT p.DPTO, h.HOJA, COUNT(*) AS PADRON, "
            "SUM(CASE WHEN ISNULL(pl.H, 0) > 0 THEN 1 ELSE 0 END) AS CON_HORAS, "
            "SUM(CASE WHEN ABS(ISNULL(pl.H, 0) - CASE WHEN p.META > 0 THEN p.META "
            "         ELSE %s END) <= %s THEN 1 ELSE 0 END) AS COMPLETOS "
            "FROM padron p CROSS JOIN hojas h "
            "LEFT JOIN horas_plan pl ON pl.ORIGEN = p.DPTO AND pl.HOJA_ORIGEN = h.HOJA "
            "AND pl.DNI = p.DNI GROUP BY p.DPTO, h.HOJA",
            (PRESUPUESTO, CONCEPTO_ACADEMICAS, float(HORAS_PLAN_TC), float(TOLERANCIA_HORAS)))
        # AÑO es varchar: comparar con texto deja usar IX_PLANILLA_ANIO
        montos = self._leer_vivo(
            "SELECT ORIGEN_2 AS DEPTO, CAST(SUM(IMPORTE) AS float) AS IMPORTE FROM PLANILLA "
            "WHERE AÑO = '2027' GROUP BY ORIGEN_2")
        return {"planillas": planillas, "docentes": docentes, "montos": montos}

    def gestores_investigacion(self, depto: str) -> list[str]:
        """Correos con rol INVESTIGACION activo en el departamento: si hay
        alguno, la planilla de Investigación la registran ellos y el
        departamento solo la ve y la valoriza."""
        df = self._leer_vivo(
            "SELECT EMAIL FROM USUARIOS_PLANILLAS WHERE ROL = 'INVESTIGACION' "
            "AND DEPARTAMENTO = %s AND ACTIVO = 1 ORDER BY EMAIL", (depto,))
        return list(df["EMAIL"])

    def ultimo_guardado(self, hoja: str, origen: str):
        """(correo, fecha) del último guardado de la planilla, o None."""
        if not self._control_versiones():
            return None
        df = self._leer_vivo("SELECT EMAIL, FECHA FROM GUARDADOS_2027 WHERE PRESUPUESTO = %s "
                             "AND HOJA_ORIGEN = %s AND ORIGEN = %s", (PRESUPUESTO, hoja, origen))
        return (df["EMAIL"].iloc[0], df["FECHA"].iloc[0]) if not df.empty else None

    _SQL_USUARIO = (
        "MERGE USUARIOS_PLANILLAS AS t "
        "USING (SELECT %s AS EMAIL, %s AS ROL, %s AS DEPARTAMENTO) AS s "
        "ON LOWER(t.EMAIL) = LOWER(s.EMAIL) AND t.ROL = s.ROL "
        "AND ISNULL(t.DEPARTAMENTO, '') = ISNULL(s.DEPARTAMENTO, '') "
        "WHEN MATCHED THEN UPDATE SET t.ACTIVO = %s "
        "WHEN NOT MATCHED THEN INSERT (EMAIL, ROL, DEPARTAMENTO, ACTIVO) "
        "VALUES (s.EMAIL, s.ROL, s.DEPARTAMENTO, %s);")

    def guardar_usuario(self, email: str, rol: str, departamento, activo: bool = True):
        """Alta o cambio de un acceso (EMAIL, ROL, DEPARTAMENTO)."""
        self._escribir(self._SQL_USUARIO, [email.lower(), rol, departamento, activo, activo])

    def guardar_usuarios(self, accesos: list[tuple], activo: bool = True) -> int:
        """Varios accesos (email, rol, departamento) en una sola transacción:
        quedan todos o ninguno."""
        with self._conn() as conn:
            cur = conn.cursor()
            try:
                cur.executemany(self._SQL_USUARIO, [[e.lower(), r, d, activo, activo]
                                                    for e, r, d in accesos])
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        _leer_corto.clear()
        _leer_medio.clear()
        return len(accesos)

    def fijar_fecha_bloqueo(self, fecha):
        self._escribir(
            "UPDATE CONFIG_PRESUPUESTO SET FECHA_BLOQUEO = %s, ACTUALIZADO = SYSDATETIME() "
            "WHERE PRESUPUESTO = %s", [fecha, PRESUPUESTO])

    def guardar(self, hoja: str, origen: str, filas: list[list], cols: list[str],
                sps: list[tuple], email: str | None = None,
                version: int | None = None, al_confirmar=None) -> tuple[int, int | None]:
        """DELETE + INSERT parametrizado + EXEC, en una sola transacción.
        El DELETE solo alcanza las filas del PRESUPUESTO de la app.
        Si algo falla, rollback: nunca quedan datos borrados a medio cargar.
        Con GUARDADOS_2027: si la versión guardada no es la que vio esta sesión
        (otra persona guardó mientras tanto), no guarda y lanza
        ConflictoGuardado; si guarda, sube la versión y anota quién.
        al_confirmar(nueva versión) se llama justo después del COMMIT, sin
        nada de Streamlit en medio (ver borrador.versiones).
        Devuelve (filas, nueva versión o None)."""
        control = self._control_versiones()
        bitacora = self._hay_bitacora()
        print(f"[guardar] {PRESUPUESTO} · {hoja} · {origen}: {len(filas)} fila(s)", flush=True)
        etapas, t0 = {}, time.perf_counter()
        marca = [t0]

        def etapa(nombre):   # tiempo desde la etapa anterior
            ahora = time.perf_counter()
            etapas[nombre] = etapas.get(nombre, 0) + ahora - marca[0]
            marca[0] = ahora

        # Cada viaje a Azure (Brasil) cuesta ~0,2 s desde Streamlit Cloud: lo
        # previo al INSERT va en un solo lote de T-SQL.
        #  - ARITHABORT ON: los índices únicos filtrados de DATOS_ENTRADA
        #    (sql/crear_indices_2027.sql) lo exigen a quien escribe; pytds lo
        #    deja en OFF.
        #  - Un solo guardado a la vez por planilla y departamento: dos
        #    guardados cruzados (doble clic, dos pestañas) hacían DELETE,
        #    DELETE, INSERT, INSERT y dejaban las filas duplicadas.
        #  - Con GUARDADOS_2027, si otra persona guardó después de que esta
        #    sesión abrió la planilla, no se borra nada (BORRADAS queda NULL).
        previo = (
            "SET ARITHABORT ON; "
            "DECLARE @r int; EXEC @r = sp_getapplock @Resource = %s, "
            "@LockMode = 'Exclusive', @LockOwner = 'Transaction', @LockTimeout = 30000; "
            "IF @r < 0 THROW 50020, "
            "'Otro guardado de esta planilla está en curso; intenta de nuevo.', 1; "
            "DECLARE @v int, @e nvarchar(400), @f datetime2, @borradas int; ")
        params = [f"DATOS_ENTRADA|{PRESUPUESTO}|{hoja}|{origen}"]
        if control:
            previo += ("SELECT @v = VERSION, @e = EMAIL, @f = FECHA FROM GUARDADOS_2027 "
                       "WHERE PRESUPUESTO = %s AND HOJA_ORIGEN = %s AND ORIGEN = %s; "
                       "IF %s IS NULL OR ISNULL(@v, 0) = %s BEGIN ")
            params += [PRESUPUESTO, hoja, origen, version, version]
        previo += ("DELETE FROM DATOS_ENTRADA "
                   "WHERE HOJA_ORIGEN = %s AND ORIGEN = %s AND PRESUPUESTO = %s; "
                   "SET @borradas = @@ROWCOUNT; ")
        params += [hoja, origen, PRESUPUESTO]
        if control:
            previo += "END "
        previo += "SELECT ISNULL(@v, 0), @e, @f, @borradas;"

        with self._conn_escritura() as abrir:
            for intento in (1, 2):
                conn, reusada = abrir(nueva=intento == 2)
                etapa("conexión")
                cur = conn.cursor()
                try:
                    cur.execute(previo, params)
                    while cur.description is None and cur.nextset():
                        pass
                    actual, quien, cuando, borradas = cur.fetchone()
                    break
                except Exception as e:
                    # Azure cierra las conexiones inactivas: si la reutilizada
                    # ya no sirve, se abre otra una vez (aún no se escribió nada)
                    if not reusada or not _conexion_caida(e):
                        print(f"[guardar] ROLLBACK por error: {e!r}", flush=True)
                        raise   # _conn_escritura revierte
                    print(f"[guardar] la conexión guardada ya no servía ({e!r}); "
                          "se abre otra", flush=True)
            try:
                actual = int(actual)
                if borradas is None:
                    raise ConflictoGuardado(quien, cuando)
                print(f"[guardar] DELETE previo: {borradas} fila(s)", flush=True)
                etapa("bloqueo y delete")
                insertar_por_lotes(cur, "DATOS_ENTRADA", cols, filas)
                print("[guardar] INSERT ok", flush=True)
                etapa("insert")
                for sp, lleva_origen in sps:
                    if lleva_origen:
                        cur.execute(f"EXEC {sp} @OrigenEntrada = %s", [origen])
                    else:
                        cur.execute(f"EXEC {sp}")
                    print(f"[guardar] EXEC {sp} ok", flush=True)
                    etapa("valorizar")
                nueva = actual + 1 if control else None
                lima = _hora_lima()
                posterior, params = [], []
                if control:
                    posterior.append(
                        "MERGE GUARDADOS_2027 AS t USING (SELECT %s AS P, %s AS H, %s AS O) AS s "
                        "ON t.PRESUPUESTO = s.P AND t.HOJA_ORIGEN = s.H AND t.ORIGEN = s.O "
                        "WHEN MATCHED THEN UPDATE SET VERSION = %s, EMAIL = %s, FECHA = %s "
                        "WHEN NOT MATCHED THEN INSERT (PRESUPUESTO, HOJA_ORIGEN, ORIGEN, VERSION, "
                        "EMAIL, FECHA) VALUES (s.P, s.H, s.O, %s, %s, %s);")
                    params += [PRESUPUESTO, hoja, origen, nueva, email or "", lima,
                               nueva, email or "", lima]
                if bitacora:
                    posterior.append(
                        "INSERT INTO BITACORA_GUARDADOS_2027 (PRESUPUESTO, HOJA_ORIGEN, ORIGEN, "
                        "EMAIL, FECHA, FILAS, VERSION, VALORIZADO) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s);")
                    params += [PRESUPUESTO, hoja, origen, email, lima, len(filas), nueva,
                               bool(sps)]
                if posterior:
                    cur.execute(" ".join(posterior), params)
                etapa("versión y bitácora")
                conn.commit()
                etapa("commit")
            except Exception as e:
                print(f"[guardar] ROLLBACK por error: {e!r}", flush=True)
                raise   # _conn_escritura revierte
        if al_confirmar:
            al_confirmar(nueva)
        total = time.perf_counter() - t0
        detalle = ", ".join(f"{k} {v:.1f}s" for k, v in etapas.items())
        print(f"[guardar] COMMIT · total {total:.1f}s ({detalle})"
              f"{' LENTO' if total >= 3 else ''}", flush=True)
        return len(filas), nueva

    @contextmanager
    def _conn_escritura(self):
        """Presta una conexión de escritura del grupo (ver _grupo_escritura).
        Entrega abrir(nueva=False) -> (conexión, reusada). Si algo queda a
        medias (error al revertir), la conexión se descarta en vez de volver
        al grupo."""
        grupo = _grupo_escritura(self._server, self._port, self._database, self._user)
        espacio = grupo.get()
        actual = {"conn": None}

        def abrir(nueva=False):
            if nueva or espacio["conn"] is None:
                _cerrar(espacio["conn"])
                espacio["conn"] = None
                actual["conn"] = _conectar_con_timeout(
                    self._server, self._port, self._database, self._user, self._password)
                espacio["conn"] = actual["conn"]
                return actual["conn"], False
            actual["conn"] = espacio["conn"]
            return actual["conn"], True

        try:
            yield abrir
        except BaseException:
            # Tras un error, solo vuelve al grupo si quedó sin transacción abierta
            try:
                if actual["conn"] is not None:
                    actual["conn"].rollback()
            except Exception:
                _cerrar(espacio["conn"])
                espacio["conn"] = None
            raise
        finally:
            grupo.put(espacio)

@st.cache_resource
def crear_repositorio():
    """Devuelve el repositorio adecuado. Sin secrets de SQL → modo demo."""
    try:
        if "sql" in st.secrets:
            print("[sql] secrets['sql'] encontrado, modo SQL (no conecta todavía; "
                  "la conexión real se abre en el primer query)", flush=True)
            return RepositorioSQL(st.secrets)
    except Exception as e:
        print(f"[sql] error leyendo secrets, cae a modo demo: {e!r}", flush=True)
    print("[sql] sin secrets['sql'], modo demo", flush=True)
    return RepositorioDemo()


def matriz_desde_entrada(hoja: str, filas: pd.DataFrame) -> pd.DataFrame:
    """Lo inverso de preparar_filas(): filas guardadas de una planilla ->
    matriz con una columna por mes (y las columnas info / TARIFA). Filas con
    las mismas dimensiones se suman en una sola."""
    cfg = cfg_de(hoja)
    dims = dims_fila(cfg)
    destino = cfg.get("columna_destino", cfg["metrica"])
    info = cfg.get("info_destino", {})
    extra = ["TARIFA"] if cfg.get("tarifa_editable") else []
    claves = list(info) + dims + extra
    f = filas.copy()
    for col, origen_col in info.items():
        f[col] = f[origen_col]
    mes = pd.to_numeric(f["MES"], errors="coerce")
    f = f[mes.between(1, 12)]
    if f.empty:
        return pd.DataFrame(columns=claves + MESES)
    f["MES"] = mes[f.index].astype(int).map(lambda m: MESES[m - 1])
    f["_valor"] = pd.to_numeric(f[destino], errors="coerce").fillna(0.0)
    # Ficha TC: una fila por (docente, CECO, concepto); si hubiera repetidas son
    # copias del mismo valor. En las grillas, filas iguales sí se suman.
    agg = "max" if cfg["usa_roster"] else "sum"
    ancho = (f.groupby(claves + ["MES"], dropna=False, sort=False)["_valor"].agg(agg)
              .unstack("MES").reset_index())
    for m in MESES:
        if m not in ancho:
            ancho[m] = float("nan")
    ancho[MESES] = ancho[MESES].where(ancho[MESES] != 0)
    ancho.columns.name = None
    return ancho[claves + MESES]


def sps_por_tarifa(cambios: list[tuple]) -> list[str]:
    """Procedimientos que hay que volver a ejecutar (para todos los departamentos)
    al cambiar tarifas: los de las pestañas propias (prácticas, puestos nuevos),
    que valorizan con la tarifa vigente. Las demás planillas guardan la tarifa en
    la fila o la toman al valorizar el departamento."""
    sps = []
    for hoja in dict.fromkeys(c[0] for c in cambios):
        cfg = PLANILLAS.get(hoja, {})
        if cfg.get("pestaña_propia"):
            sps += [sp for sp, _ in cfg["sps"] if sp not in sps]
    return sps


def sps_departamento() -> list[tuple]:
    """Procedimientos que valorizan un departamento: los de todas sus
    planillas, sin repetir, sin la carga académica (la valoriza la DGA)."""
    vistos, sps = set(), []
    for cfg in PLANILLAS.values():
        for sp, lleva in cfg["sps"]:
            if sp not in vistos and sp not in dict(CARGA_ACADEMICA["sps"]):
                vistos.add(sp)
                sps.append((sp, lleva))
    return sps


def _horas_tc_en_centesimas(largo: pd.DataFrame) -> pd.DataFrame:
    """Plan TC: HORAS va a decimal(10,2). Por docente y mes, las horas que
    suman al total (todas menos las académicas) se redondean de modo que su
    suma siga siendo la exacta (40:00 -> 40.00, no 40.01)."""
    from .config import CONCEPTO_ACADEMICAS, centesimas_que_suman, es_concepto
    largo = largo.copy()
    academicas = largo["CONCEPTO"].map(lambda c: es_concepto(c, CONCEPTO_ACADEMICAS))
    largo.loc[academicas, "HORAS"] = largo.loc[academicas, "HORAS"].round(2)
    resto = largo[~academicas]
    for _, idx in resto.groupby(["DNI", "MES"]).groups.items():
        largo.loc[idx, "HORAS"] = centesimas_que_suman(largo.loc[idx, "HORAS"])
    return largo[largo["HORAS"] > 0]


def preparar_filas(hoja: str, origen: str, df: pd.DataFrame, repo) -> tuple[list, list]:
    """Derrite la matriz (meses en columnas) a formato largo para DATOS_ENTRADA:
    un registro por cada celda mensual con valor > 0. Aplica la tarifa desde el
    catálogo (server-side) cuando corresponde; el usuario nunca la teclea.
    MES sale como número ("1".."12") y la métrica cae en cfg["columna_destino"]
    si está definida (ver config.py)."""
    from .config import MESES, dims_fila, meses_de, tarifa_fija
    cfg = cfg_de(hoja)
    dims = dims_fila(cfg)
    metrica = cfg["metrica"]
    destino = cfg.get("columna_destino", metrica)
    meses = [m for m in meses_de(cfg) if m in df.columns]

    # La tarifa editable viaja como columna propia de la fila
    ids = dims + (["TARIFA"] if cfg.get("tarifa_editable") and "TARIFA" in df else [])
    ids += [c for c in cfg.get("info_destino", {}) if c in df]
    largo = df.melt(id_vars=ids, value_vars=meses,
                    var_name="MES", value_name=metrica)
    largo[metrica] = pd.to_numeric(largo[metrica], errors="coerce").fillna(0.0)
    largo = largo[largo[metrica] > 0]              # solo celdas con valor
    largo["MES"] = largo["MES"].map(lambda m: str(MESES.index(m) + 1))
    if cfg.get("mes_carga") and metrica == "HORAS" and "DNI" in largo:
        largo = _horas_tc_en_centesimas(largo)

    cols = ["PRESUPUESTO", "HOJA_ORIGEN", "ORIGEN"] + cfg["dimensiones"] + [destino]
    if cfg.get("guardar_importe"):
        cols.append("IMPORTE")
    info_destino = cfg.get("info_destino", {})
    cols += list(info_destino.values())
    tarifas = {}
    if cfg["tarifa"] in ("catalogo", "fija"):
        cols.append("TARIFA")
        tarifas = repo.tarifas(hoja)

    filas = []
    for _, r in largo.iterrows():
        reg = {"PRESUPUESTO": PRESUPUESTO, "HOJA_ORIGEN": hoja, "ORIGEN": origen}
        for dim in cfg["dimensiones"]:               # incluye MES
            reg[dim] = r[dim]
        reg[destino] = float(r[metrica])
        for col, col_destino in info_destino.items():
            reg[col_destino] = r[col] if col in largo and pd.notna(r[col]) else None
        if cfg["tarifa"] == "catalogo":
            reg["TARIFA"] = float(tarifas[r[cfg["catalogo_key"]]])
            propia = pd.to_numeric(r.get("TARIFA"), errors="coerce") \
                if cfg.get("tarifa_editable") else None
            if propia is not None and pd.notna(propia) and propia > 0:
                reg["TARIFA"] = float(propia)
        elif cfg["tarifa"] == "fija":
            reg["TARIFA"] = tarifa_fija(tarifas)
        if cfg.get("guardar_importe"):
            reg["IMPORTE"] = round(reg[destino] * reg["TARIFA"], 2)
        filas.append([reg[c] for c in cols])
    return filas, cols
