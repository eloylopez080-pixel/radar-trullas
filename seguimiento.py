# -*- coding: utf-8 -*-
"""
SEGUIMIENTO DE SEÑALES · RADAR TRULLÁS (Fase 1)

Qué hace este módulo (y qué NO hace):
- Anota cada señal que el bot envía (y las que detecta pero NO envía: señales "en sombra").
- Mide después qué pasó con cada una: rentabilidad a 1, 3, 6, 12 y 24 velas, recorrido máximo a favor
  y en contra, y si tocó antes el stop o el objetivo.
- Genera un informe semanal para Discord.
- NO cambia la detección, los umbrales, las medias móviles ni los filtros del bot. Solo observa y registra.

Almacenamiento (carpeta de datos, por defecto "datos/" junto a bot.py):
- senales.jsonl     una línea por señal (no se modifica nunca; solo se añaden líneas nuevas)
- resultados.jsonl  una línea por hecho medido (horizonte alcanzado, cierre de la ventana de 24 velas, caducidad)
- informes.jsonl    una línea por parte de informe semanal ya enviada (para no repetir)
Todas las líneas llevan una clave única: si una ronda se repite, no se duplica nada.
Escrituras protegidas con bloqueo de fichero y lectura incremental (varios procesos no se pisan).
NUNCA se guardan claves, tokens ni webhooks: solo datos de mercado y de las señales.

Stop y objetivo: cada señal guarda dos niveles (precio -/+ 1,5 y 3 ATR). Si el aviso de Discord los publicó
(cortes, volumen inusual y COMPRAS enviadas) se guardan ESOS niveles y la señal queda con niveles_publicados=true.
En el resto (pre-avisos, rebotes y señales en sombra, que no se publicaron) son niveles TEÓRICOS calculados igual,
con niveles_publicados=false. El informe los cuenta por separado. Nunca son operaciones ejecutadas: solo se
mira, sobre las velas, cuál de los dos niveles se habría tocado antes.

Informe semanal sin duplicados (ver informe_semanal_si_toca): se anota el INTENTO antes de enviar cada parte y
la confirmación justo después, en dos sitios (informes.jsonl y la memoria que da el bot). Si una ejecución
muere con una parte en el aire (¿llegó a Discord o no?) esa parte NO se reenvía sola.
LIMITACIÓN: Discord no permite comprobar si un mensaje ya llegó (los webhooks no tienen clave de idempotencia
ni se puede leer el canal). Por eso, ante la duda, se prefiere perder una parte del informe a duplicarla.
"""
import json
import math
import os
import statistics
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

try:
    import fcntl          # Linux / macOS
except ImportError:       # pragma: no cover
    fcntl = None
try:
    import msvcrt         # Windows
except ImportError:
    msvcrt = None

import numpy as np
import pandas as pd

ESQUEMA = 1
HORIZONTES = (1, 3, 6, 12, 24)            # en velas, contadas desde la vela SIGUIENTE a la señal
VENTANA_MAX = max(HORIZONTES)
CADUCIDAD_DIAS = 21                       # una señal sin datos suficientes tras estos días se da por "expirada"
VENTANA_REFERENCIA = 300                  # velas previas del mismo activo para la referencia
MIN_REFERENCIA = 30                       # mínimo de muestras para calcular la referencia
MUESTRA_PEQUENA = 30                      # por debajo de esto el informe avisa de que no es concluyente
DIA_INFORME = 6                           # 0 = lunes ... 6 = domingo
HORA_INFORME = 20                         # a partir de esta hora (Madrid)
RECUPERACION_INFORME_H = 36               # si el domingo no se pudo enviar, se sigue intentando hasta 36 h después
MAX_INTENTOS_PARTE = 3                    # rechazos seguros de Discord tras los que se abandona una parte del informe

# Tipo interno del bot -> tipo que se guarda (BALLENA se llama ahora VOLUMEN_INUSUAL)
TIPO_SEG = {"CORTE_UP": "CORTE_UP", "CORTE_DOWN": "CORTE_DOWN", "BALLENA": "VOLUMEN_INUSUAL",
            "PRE_UP": "PRE_UP", "PRE_DOWN": "PRE_DOWN"}
DIRECCION = {"CORTE_UP": 1, "CORTE_DOWN": -1, "VOLUMEN_INUSUAL": 1, "PRE_UP": 1, "PRE_DOWN": -1,
             "COMPRA": 1, "REBOTE": 1}
ORDEN_TIPOS = ["CORTE_UP", "CORTE_DOWN", "VOLUMEN_INUSUAL", "PRE_UP", "PRE_DOWN", "COMPRA", "REBOTE"]
ETIQUETA = {"CORTE_UP": "Corte alcista", "CORTE_DOWN": "Corte bajista", "VOLUMEN_INUSUAL": "Volumen inusual",
            "PRE_UP": "Pre-aviso alcista", "PRE_DOWN": "Pre-aviso bajista", "COMPRA": "Compra a considerar",
            "REBOTE": "Posible rebote"}
EMOJI = {"CORTE_UP": "🟢", "CORTE_DOWN": "🔴", "VOLUMEN_INUSUAL": "🔊", "PRE_UP": "🟡", "PRE_DOWN": "🟠",
         "COMPRA": "🛒", "REBOTE": "🔄"}
MOTIVOS = {"filtro_diario": "filtro diario", "cooldown": "cooldown", "criterios_compras": "criterios de compras",
           "limite_por_ronda": "límite por ronda", "envio_fallido": "envío fallido"}

# Condiciones que definen cada tipo de señal (solo documentan lo que el bot ya exigía; no deciden nada)
_ESTRUCTURA_UP = ["precio_sobre_ema200", "ema70_sobre_ema200", "ema70_sube", "ema200_sube"]
_ESTRUCTURA_DOWN = ["precio_bajo_ema200", "ema70_bajo_ema200", "ema70_baja", "ema200_baja"]
REQUISITOS = {
    "CORTE_UP": _ESTRUCTURA_UP + ["cruce_alcista"],
    "CORTE_DOWN": _ESTRUCTURA_DOWN + ["cruce_bajista"],
    "VOLUMEN_INUSUAL": _ESTRUCTURA_UP + ["volumen_inusual", "vela_alcista", "cierre_en_mitad_alta"],
    "PRE_UP": _ESTRUCTURA_UP + ["ema6_bajo_ema70", "cerca_ema70", "se_acercan", "ema6_sube"],
    "PRE_DOWN": _ESTRUCTURA_DOWN + ["ema6_sobre_ema70", "cerca_ema70", "se_acercan", "ema6_baja"],
}


# ------------------------------------------------------------------------------
# Utilidades
# ------------------------------------------------------------------------------
def _flt(x, defecto=float("nan")):
    try:
        x = float(x)
        return x if math.isfinite(x) else defecto
    except Exception:
        return defecto


def _num(x, cifras=8):
    """Número JSON válido (None si no es finito) con cifras significativas, también para precios minúsculos."""
    try:
        x = float(x)
    except Exception:
        return None
    if not math.isfinite(x):
        return None
    return float(f"{x:.{cifras}g}")


def _iso_utc(dt=None):
    dt = dt or datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(texto):
    return datetime.strptime(texto, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _hora_madrid(ahora_utc):
    try:
        from zoneinfo import ZoneInfo
        return ahora_utc.astimezone(ZoneInfo("Europe/Madrid"))
    except Exception:
        return ahora_utc.astimezone()      # hora local del equipo si no hay base de zonas horarias


def _toca_informe(loc):
    """Último domingo a las HORA_INFORME (hora de Madrid) que ya pasó, con 'loc' = ahora en hora de Madrid."""
    dias = (loc.weekday() - DIA_INFORME) % 7
    d = (loc - timedelta(days=dias)).replace(hour=HORA_INFORME, minute=0, second=0, microsecond=0)
    if d > loc:
        d -= timedelta(days=7)
    return d


def wilson(k, n, z=1.96):
    """Intervalo de Wilson al 95 % para una proporción k/n. None si n = 0."""
    if n <= 0:
        return None
    p = k / n
    den = 1 + z * z / n
    centro = (p + z * z / (2 * n)) / den
    mitad = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return max(0.0, centro - mitad), min(1.0, centro + mitad)


def condiciones(df, params):
    """Condiciones booleanas de la última vela cerrada (df con indicadores). Replica, SOLO PARA REGISTRO,
    las comprobaciones de detectar_senal con los mismos umbrales del bot (params)."""
    u, a, h3 = df.iloc[-1], df.iloc[-2], df.iloc[-4]
    precio = _flt(u["Close"])
    ema6, ema70, ema200 = _flt(u["EMA6"]), _flt(u["EMA70"]), _flt(u["EMA200"])
    ema6_p, ema70_p = _flt(a["EMA6"]), _flt(a["EMA70"])
    ema70_a, ema200_a = _flt(h3["EMA70"]), _flt(h3["EMA200"])
    vol_ratio = _flt(u["VOL_RATIO"])
    rango = _flt(u["High"]) - _flt(u["Low"])
    dist = abs(ema6 - ema70) / precio * 100 if precio > 0 else float("nan")
    return {
        "precio_sobre_ema200": bool(precio > ema200),
        "ema70_sobre_ema200": bool(ema70 > ema200),
        "ema70_sube": bool(ema70 > ema70_a),
        "ema200_sube": bool(ema200 > ema200_a),
        "precio_bajo_ema200": bool(precio < ema200),
        "ema70_bajo_ema200": bool(ema70 < ema200),
        "ema70_baja": bool(ema70 < ema70_a),
        "ema200_baja": bool(ema200 < ema200_a),
        "cruce_alcista": bool(ema6_p <= ema70_p and ema6 > ema70 and ema6 > ema6_p),
        "cruce_bajista": bool(ema6_p >= ema70_p and ema6 < ema70 and ema6 < ema6_p),
        "volumen_inusual": bool(vol_ratio >= params.get("mult_volumen", 3.0)),
        "vela_alcista": bool(precio > _flt(u["Open"])),
        "cierre_en_mitad_alta": bool(rango > 0 and (precio - _flt(u["Low"])) >= 0.5 * rango),
        "ema6_bajo_ema70": bool(ema6 < ema70),
        "ema6_sobre_ema70": bool(ema6 > ema70),
        "cerca_ema70": bool(dist <= params.get("umbral_proximidad", 0.75)),
        "se_acercan": bool(abs(ema6 - ema70) < abs(ema6_p - ema70_p)),
        "ema6_sube": bool(ema6 > ema6_p),
        "ema6_baja": bool(ema6 < ema6_p),
    }


# ------------------------------------------------------------------------------
# Evaluación de una señal (función pura: no toca ficheros ni red)
# ------------------------------------------------------------------------------
def _referencia(opens, closes, pos, h, direccion):
    """Rentabilidad direccional media (%) de entrar en la apertura de una vela y salir en el cierre h velas
    después, en las VENTANA_REFERENCIA velas ANTERIORES a la señal (solo usa velas ya cerradas al emitirla).
    Sirve para no atribuir a la señal lo que el activo ya hacía por su cuenta."""
    lo = max(0, pos - VENTANA_REFERENCIA)
    hi = pos - h + 1                       # la salida (j + h - 1) no pasa de la vela de la señal
    if hi < lo:
        return None
    j = np.arange(lo, hi + 1)
    ent, sal = opens[j], closes[j + h - 1]
    ok = np.isfinite(ent) & np.isfinite(sal) & (ent > 0)
    if ok.sum() < MIN_REFERENCIA:
        return None
    return float(np.mean(direccion * (sal[ok] / ent[ok] - 1) * 100))


def evaluar(reg, df, ahora_utc=None):
    """Mide lo ocurrido tras una señal con las velas CERRADAS en df (columnas Open/High/Low/Close).
    Devuelve la lista de eventos que se pueden calcular ya (el llamador descarta los ya guardados).
    Reglas:
    - Entrada de referencia = apertura de la vela siguiente a la señal.
    - Rentabilidad a h velas = cierre de la vela h (contada desde la siguiente) frente a esa entrada,
      con el signo de la señal (en bajistas, positivo = el precio bajó).
    - Recorrido a favor/en contra: extremos de las 24 velas siguientes frente a la entrada.
    - Stop/objetivo: los niveles guardados con la señal. Si en una misma vela caben ambos, cuenta el stop."""
    eventos = []
    try:
        vela = pd.Timestamp(reg["vela"])
    except Exception:
        return eventos
    if df is None or len(df) == 0 or vela not in df.index:
        return eventos
    pos = df.index.get_loc(vela)
    if not isinstance(pos, (int, np.integer)):       # índice duplicado: no se puede situar la vela con seguridad
        return eventos
    pos = int(pos)
    d = 1 if reg.get("direccion") == "UP" else -1
    post = df.iloc[pos + 1: pos + 1 + VENTANA_MAX]
    n = len(post)
    if n == 0:
        return eventos
    opens, closes = df["Open"].to_numpy(dtype=float), df["Close"].to_numpy(dtype=float)
    entrada = _flt(post["Open"].iloc[0])
    if not (entrada > 0):
        return eventos
    ahora = _iso_utc(ahora_utc)
    for h in HORIZONTES:
        if n >= h:
            cierre = _flt(post["Close"].iloc[h - 1])
            if not (cierre > 0):
                continue
            ref = _referencia(opens, closes, pos, h, d)
            eventos.append({"v": ESQUEMA, "ev": "h", "id": reg["id"], "h": h,
                            "ret_pct": _num(d * (cierre / entrada - 1) * 100, 6),
                            "ref_pct": _num(ref, 6) if ref is not None else None,
                            "entrada": _num(entrada), "cierre": _num(cierre),
                            "vela_h": post.index[h - 1].isoformat(), "evaluada_utc": ahora})
    if n >= VENTANA_MAX:
        altos, bajos = post["High"].to_numpy(dtype=float), post["Low"].to_numpy(dtype=float)
        if d == 1:
            mfe = (np.nanmax(altos) / entrada - 1) * 100
            mae = (np.nanmin(bajos) / entrada - 1) * 100
        else:
            mfe = (1 - np.nanmin(bajos) / entrada) * 100
            mae = -(np.nanmax(altos) / entrada - 1) * 100
        stop, obj = _flt(reg.get("stop")), _flt(reg.get("objetivo"))
        primero, velas_hasta, ambigua = "ninguno", None, False
        if math.isfinite(stop) and math.isfinite(obj):
            for k in range(VENTANA_MAX):
                if d == 1:
                    toca_stop, toca_obj = bajos[k] <= stop, altos[k] >= obj
                else:
                    toca_stop, toca_obj = altos[k] >= stop, bajos[k] <= obj
                if toca_stop or toca_obj:
                    primero = "stop" if toca_stop else "objetivo"      # si caben ambos, cuenta el stop
                    ambigua = bool(toca_stop and toca_obj)
                    velas_hasta = k + 1
                    break
        else:
            primero = "sin_niveles"
        eventos.append({"v": ESQUEMA, "ev": "final", "id": reg["id"], "mfe_pct": _num(mfe, 6),
                        "mae_pct": _num(mae, 6), "primero": primero, "velas_hasta": velas_hasta,
                        "ambigua": ambigua, "entrada": _num(entrada), "evaluada_utc": ahora})
    return eventos


# ------------------------------------------------------------------------------
# Almacenamiento y registro
# ------------------------------------------------------------------------------
class Seguimiento:
    def __init__(self, carpeta, log=None, version_bot=""):
        self.dir = carpeta
        self.log = log or (lambda m: None)
        self.version_bot = version_bot
        os.makedirs(self.dir, exist_ok=True)
        self.f_senales = os.path.join(self.dir, "senales.jsonl")
        self.f_result = os.path.join(self.dir, "resultados.jsonl")
        self.f_informes = os.path.join(self.dir, "informes.jsonl")
        self.f_lock = os.path.join(self.dir, ".lock")
        self._offsets = {}
        self._senales = {}       # id -> registro
        self._res = {}           # clave -> evento
        self._inf = {}           # clave -> línea de informe
        self.lineas_corruptas = 0
        with self._bloqueo():
            self._sincronizar()

    # ---- bajo nivel ----
    @contextmanager
    def _bloqueo(self):
        f = open(self.f_lock, "a+")
        bloqueado = False
        try:
            try:
                if fcntl:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                    bloqueado = True
                elif msvcrt:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                    bloqueado = True
            except Exception as e:     # sin bloqueo seguimos, pero lo decimos
                self.log(f"Seguimiento: no se pudo bloquear {self.f_lock}: {e}")
            yield
        finally:
            try:
                if bloqueado and fcntl:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                elif bloqueado and msvcrt:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
            f.close()

    def _leer_nuevas(self, ruta):
        """Líneas completas añadidas desde la última lectura (otro proceso puede haber escrito)."""
        try:
            tam = os.path.getsize(ruta)
        except FileNotFoundError:
            return []
        off = self._offsets.get(ruta, 0)
        if tam < off:                     # el fichero se ha reemplazado: se relee entero
            off = 0
        if tam == off:
            return []
        with open(ruta, "rb") as f:
            f.seek(off)
            datos = f.read()
        fin = datos.rfind(b"\n")
        if fin < 0:
            return []                     # línea a medias: se ignora hasta que se complete
        self._offsets[ruta] = off + fin + 1
        salida = []
        for linea in datos[:fin + 1].split(b"\n"):
            if not linea.strip():
                continue
            try:
                salida.append(json.loads(linea.decode("utf-8")))
            except Exception:
                self.lineas_corruptas += 1
        return salida

    def _indexar(self, ruta, obj):
        if ruta == self.f_senales:
            if isinstance(obj, dict) and obj.get("id") and obj["id"] not in self._senales:
                self._senales[obj["id"]] = obj
        elif ruta == self.f_result:
            k = self._clave_res(obj)
            if k and k not in self._res:
                self._res[k] = obj
        elif ruta == self.f_informes:
            k = obj.get("clave") if isinstance(obj, dict) else None
            if k and k not in self._inf:
                self._inf[k] = obj

    def _sincronizar(self):
        for ruta in (self.f_senales, self.f_result, self.f_informes):
            for obj in self._leer_nuevas(ruta):
                self._indexar(ruta, obj)

    @staticmethod
    def _clave_res(ev):
        if not isinstance(ev, dict) or not ev.get("id"):
            return None
        if ev.get("ev") == "h":
            return f"{ev['id']}|h{ev.get('h')}"
        if ev.get("ev") in ("final", "expirada"):
            return f"{ev['id']}|{ev['ev']}"
        return None

    @staticmethod
    def _clave_de(ruta_tipo, obj):
        if ruta_tipo == "senales":
            return obj.get("id")
        if ruta_tipo == "resultados":
            return Seguimiento._clave_res(obj)
        return obj.get("clave")

    def _anadir(self, tipo, objetos):
        """Añade solo las líneas cuya clave no exista ya (en memoria ni en el fichero). Devuelve las nuevas."""
        ruta = {"senales": self.f_senales, "resultados": self.f_result, "informes": self.f_informes}[tipo]
        nuevos = []
        with self._bloqueo():
            self._sincronizar()                      # incorpora lo que haya escrito otro proceso
            tabla = {"senales": self._senales, "resultados": self._res, "informes": self._inf}[tipo]
            for o in objetos:
                k = self._clave_de(tipo, o)
                if not k or k in tabla:
                    continue
                nuevos.append(o)
                tabla[k] = o
            if nuevos:
                if os.path.exists(ruta) and os.path.getsize(ruta) > 0:
                    with open(ruta, "rb") as f:
                        f.seek(-1, os.SEEK_END)
                        if f.read(1) != b"\n":       # una escritura anterior se cortó: se cierra la línea
                            with open(ruta, "ab") as g:
                                g.write(b"\n")
                texto = "".join(json.dumps(o, ensure_ascii=False, separators=(",", ":")) + "\n" for o in nuevos)
                with open(ruta, "ab") as f:
                    f.write(texto.encode("utf-8"))
                    f.flush()
                    os.fsync(f.fileno())
                self._offsets[ruta] = os.path.getsize(ruta)
        return nuevos

    # ---- registro de señales ----
    def _base(self, tipo, ticker, info, vela, estado, motivo, params, zona=None):
        info = info or {}
        vela_iso = pd.Timestamp(vela).isoformat()
        reg = {
            "v": ESQUEMA, "id": f"{ticker}|{tipo}|{vela_iso}", "estado": estado, "motivo": motivo,
            "ticker": ticker, "nombre": info.get("nombre"), "grupo": info.get("grupo"),
            "fuente": info.get("fuente"), "tipo": tipo,
            "direccion": "UP" if DIRECCION[tipo] == 1 else "DOWN",
            "vela": vela_iso, "zona": zona or ("UTC" if info.get("fuente") == "binance" else None),
            "registrada_utc": _iso_utc(), "bot": self.version_bot, "params": params or {},
        }
        return reg

    def _rellenar(self, reg, datos, df, niveles, params):
        """niveles = (stop, objetivo) publicados en Discord, o None. Sin ellos se guardan los TEÓRICOS (ATR)."""
        d = DIRECCION[reg["tipo"]]
        precio, atr = _flt(datos.get("precio")), _flt(datos.get("atr"))
        reg.update({
            "precio": _num(precio), "ema6": _num(datos.get("ema6")), "ema70": _num(datos.get("ema70")),
            "ema200": _num(datos.get("ema200")), "rsi": _num(datos.get("rsi"), 5), "atr": _num(atr),
            "vol_ratio": _num(datos.get("vol_ratio"), 5), "dist_200_pct": _num(datos.get("dist_200"), 5),
            "dist_6_70_pct": _num(datos.get("dist_6_70"), 5), "stoch": _num(datos.get("stoch"), 5),
        })
        publicados = (isinstance(niveles, (tuple, list)) and len(niveles) == 2 and all(math.isfinite(_flt(x)) for x in niveles))
        stop_atr, obj_atr = params.get("stop_atr"), params.get("objetivo_atr")
        if publicados:
            reg["stop"], reg["objetivo"] = _num(niveles[0]), _num(niveles[1])
        elif math.isfinite(precio) and math.isfinite(atr) and stop_atr and obj_atr:
            reg["stop"] = _num(precio - d * stop_atr * atr)
            reg["objetivo"] = _num(precio + d * obj_atr * atr)
        else:
            reg["stop"] = reg["objetivo"] = None
        reg["niveles_publicados"] = bool(publicados)

    def registrar_senal(self, tipo_bot, ticker, info, datos, df, estado="enviada", motivo=None,
                        filtro_diario=None, niveles=None, params=None, zona=None):
        """Anota una señal de detectar_senal. estado = 'enviada' o 'sombra' (con motivo). True si es nueva.
        niveles = (stop, objetivo) tal y como se publicaron en Discord; None si no se publicaron (stop/objetivo teóricos)."""
        params = params or {}
        tipo = TIPO_SEG[tipo_bot]
        reg = self._base(tipo, ticker, info, df.index[-1], estado, motivo, params, zona)
        self._rellenar(reg, datos, df, niveles, params)
        cond = condiciones(df, params)
        reg["condiciones"] = {k: cond[k] for k in REQUISITOS[tipo]}
        reg["filtro_diario"] = filtro_diario or {"estado": "no_aplica"}
        return bool(self._anadir("senales", [reg]))

    def registrar_compra(self, s, estado, motivo, criterios, puntos, params=None, filtro_diario=None, zona=None,
                         criterio7_sin_comprobar=False, niveles=None):
        """Anota la evaluación de COMPRAS de un corte alcista ya enviado (s = señal del bot).
        criterio7_sin_comprobar: el bot descartó la compra antes de consultar los resultados de la empresa,
        así que el criterio 7 (sin resultados cerca) se dio por cumplido sin comprobarlo."""
        params = params or {}
        reg = self._base("COMPRA", s["ticker"], s["info"], s["df"].index[-1], estado, motivo, params, zona)
        self._rellenar(reg, s["datos"], s["df"], niveles if estado == "enviada" else None, params)
        reg["criterios"] = [{"n": i + 1, "texto": t, "ok": bool(ok)} for i, (t, ok) in enumerate(criterios)]
        reg["puntos"] = int(puntos)
        reg["criterio_7_sin_comprobar"] = bool(criterio7_sin_comprobar)
        reg["puntos_min"] = params.get("puntos_min_compra")
        reg["filtro_diario"] = filtro_diario or {"estado": "no_aplica"}
        return bool(self._anadir("senales", [reg]))

    def registrar_rebote(self, ticker, info, datos, df, estado="enviada", motivo=None, params=None, zona=None):
        params = params or {}
        reg = self._base("REBOTE", ticker, info, df.index[-1], estado, motivo, params, zona)
        self._rellenar(reg, datos, df, None, params)       # el aviso de rebote no publica stop ni objetivo
        reg["caida_30d_pct"] = _num(datos.get("caida"), 5)
        reg["rsi_min"] = _num(datos.get("rsi_min"), 5)
        reg["rebote_desde_minimo_pct"] = _num(datos.get("rebote_min"), 5)
        return bool(self._anadir("senales", [reg]))

    # ---- evaluación ----
    def pendientes(self):
        return [r for i, r in self._senales.items()
                if f"{i}|final" not in self._res and f"{i}|expirada" not in self._res]

    def evaluar_pendientes(self, proveedor, ahora_utc=None, min_edad_min=0):
        """proveedor(ticker, fuente) -> DataFrame de velas cerradas (o None).
        Escribe solo los hechos nuevos. Devuelve cuántos eventos nuevos se anotaron."""
        ahora = ahora_utc or datetime.now(timezone.utc)
        self._sincronizar()
        cache, nuevos = {}, []
        for reg in self.pendientes():
            try:
                edad = ahora - _parse_utc(reg["registrada_utc"])
                if edad < timedelta(minutes=min_edad_min):
                    continue
                clave_df = (reg["ticker"], reg.get("fuente"))
                if clave_df not in cache:
                    try:
                        cache[clave_df] = proveedor(*clave_df)
                    except Exception as e:
                        self.log(f"Seguimiento: sin velas de {reg['ticker']}: {e}")
                        cache[clave_df] = None
                df = cache[clave_df]
                evs = evaluar(reg, df, ahora) if df is not None else []
                hay_final = False
                for e in evs:
                    k = self._clave_res(e)
                    if e["ev"] == "final":
                        hay_final = True
                    if k not in self._res:
                        nuevos.append(e)
                if not hay_final and edad > timedelta(days=CADUCIDAD_DIAS):
                    nuevos.append({"v": ESQUEMA, "ev": "expirada", "id": reg["id"],
                                   "motivo": "sin_datos" if df is None else "datos_insuficientes",
                                   "evaluada_utc": _iso_utc(ahora)})
            except Exception as e:
                self.log(f"Seguimiento: error evaluando {reg.get('id')}: {e}")
        return len(self._anadir("resultados", nuevos)) if nuevos else 0

    # ---- estadísticas e informe ----
    @staticmethod
    def _clave_grupo(reg):
        return (reg["tipo"], reg["estado"], reg.get("motivo") if reg["estado"] == "sombra" else None)

    def _grupos(self):
        grupos = {}
        for reg in self._senales.values():
            g = grupos.setdefault(self._clave_grupo(reg), {
                "ids": 0, "h": {h: {"ret": [], "ex": []} for h in HORIZONTES}, "finales": []})
            g["ids"] += 1
        for ev in self._res.values():
            reg = self._senales.get(ev.get("id"))
            if not reg:
                continue
            g = grupos[self._clave_grupo(reg)]
            if ev["ev"] == "h" and ev.get("h") in g["h"] and ev.get("ret_pct") is not None:
                g["h"][ev["h"]]["ret"].append(ev["ret_pct"])
                if ev.get("ref_pct") is not None:
                    g["h"][ev["h"]]["ex"].append(ev["ret_pct"] - ev["ref_pct"])
            elif ev["ev"] == "final":
                g["finales"].append((ev, bool(reg.get("niveles_publicados"))))
        return grupos

    @staticmethod
    def _fnum(x, nd=1):
        return "—" if x is None else f"{x:+.{nd}f}"

    def _campo_grupo(self, clave, g):
        tipo, estado, motivo = clave
        etq = f"{EMOJI[tipo]} {ETIQUETA[tipo]} · " + ("enviadas" if estado == "enviada"
                                                     else f"sombra ({MOTIVOS.get(motivo, motivo)})")
        nombre = f"{etq} — {g['ids']} señal" + ("" if g["ids"] == 1 else "es")
        filas = {"n": [], "mediana": [], "positiv": [], "vs ref": []}
        mayor_n, ics = 0, []
        for h in HORIZONTES:
            r, ex = g["h"][h]["ret"], g["h"][h]["ex"]
            filas["n"].append(f"{len(r)}")
            filas["mediana"].append(self._fnum(statistics.median(r)) if r else "—")
            if r:
                pos = sum(1 for x in r if x > 0)
                filas["positiv"].append(f"{100 * pos / len(r):.0f}%")
                mayor_n = max(mayor_n, len(r))
                lo, hi = wilson(pos, len(r))
                ics.append(f"{h}v {100 * lo:.0f}–{100 * hi:.0f}%")
            else:
                filas["positiv"].append("—")
            filas["vs ref"].append(self._fnum(statistics.median(ex)) if ex else "—")
        tabla = ["         " + "".join(f"{str(h) + 'v':>7}" for h in HORIZONTES)]
        for etiqueta, celdas in filas.items():
            tabla.append(f"{etiqueta:<9}" + "".join(f"{c:>7}" for c in celdas))
        lineas = ["```", *tabla, "```"]
        if ics:
            lineas.append("IC95 del % de positivas: " + " · ".join(ics))
        fin = [e for e, _ in g["finales"]]
        if fin:
            mfe = [e["mfe_pct"] for e in fin if e.get("mfe_pct") is not None]
            mae = [e["mae_pct"] for e in fin if e.get("mae_pct") is not None]
            lineas.append(f"Recorrido en 24v (n={len(fin)}): a favor {self._fnum(statistics.median(mfe))}% · "
                          f"en contra {self._fnum(statistics.median(mae))}% (medianas)")
            for publicados, texto in ((True, "🎯 Stop/objetivo PUBLICADOS en Discord"),
                                      (False, "🧪 Stop/objetivo TEÓRICOS (no se publicaron)")):
                sub = [e for e, p in g["finales"] if p == publicados]
                if sub:
                    cuenta = {k: sum(1 for e in sub if e.get("primero") == k) for k in ("stop", "objetivo", "ninguno")}
                    lineas.append(f"{texto} (n={len(sub)}): toca antes stop {cuenta['stop']} · objetivo {cuenta['objetivo']} · "
                                  f"ninguno {cuenta['ninguno']}")
        else:
            lineas.append("Recorrido y stop/objetivo: aún sin ninguna señal con 24 velas medidas.")
        if mayor_n < MUESTRA_PEQUENA:
            lineas.append(f"⚠️ Muestra pequeña (n<{MUESTRA_PEQUENA}): no concluyente.")
        return {"name": nombre[:250], "value": "\n".join(lineas)[:1020], "inline": False}

    def _recuento(self):
        """Recuentos SEPARADOS por (grupo, estado). Las evaluaciones de COMPRAS van en su propio grupo porque
        se derivan de cortes alcistas ya contados como señales. Cada valor: [registradas, medidas, en espera, caducadas]."""
        rec = {}
        for i, reg in self._senales.items():
            c = rec.setdefault(("compras" if reg["tipo"] == "COMPRA" else "senales", reg["estado"]), [0, 0, 0, 0])
            c[0] += 1
            if f"{i}|final" in self._res:
                c[1] += 1
            elif f"{i}|expirada" in self._res:
                c[3] += 1
            else:
                c[2] += 1
        return rec

    @staticmethod
    def _linea_recuento(titulo, c):
        c = c or [0, 0, 0, 0]
        return f"{titulo}: **{c[0]}** registradas · **{c[1]}** medidas a 24 velas · {c[2]} en espera · {c[3]} caducadas"

    @staticmethod
    def _linea_compras(rec):
        e, n = rec.get(("compras", "enviada"), [0] * 4), rec.get(("compras", "sombra"), [0] * 4)
        return (f"**COMPRAS** (se derivan de cortes alcistas enviados; no se suman a lo anterior): "
                f"**{e[0]}** publicadas · **{n[0]}** no publicadas")

    def construir_informe(self, ahora_utc=None):
        """Devuelve la lista de embeds (cada uno es un mensaje de Discord) del informe semanal."""
        ahora = ahora_utc or datetime.now(timezone.utc)
        loc = _hora_madrid(ahora)
        dom = _toca_informe(loc)                  # el domingo al que corresponde el informe
        semana = dom.isocalendar()
        desde = dom.astimezone(timezone.utc) - timedelta(days=7)
        regs = list(self._senales.values())
        sem = [r for r in regs if _parse_utc(r["registrada_utc"]) > desde]
        inicio = min((r["registrada_utc"] for r in regs), default=None)
        rec = self._recuento()

        # --- parte 1: recuento de la semana ---
        cont = {t: [0, 0] for t in ORDEN_TIPOS}
        motivos = {}
        for r in sem:
            cont[r["tipo"]][0 if r["estado"] == "enviada" else 1] += 1
            if r["estado"] == "sombra":
                motivos[r.get("motivo")] = motivos.get(r.get("motivo"), 0) + 1
        tabla = [f"{'Tipo':<21}{'Env':>4}{'Sombra':>8}"]
        for t in ORDEN_TIPOS:
            tabla.append(f"{ETIQUETA[t]:<21}{cont[t][0]:>4}{cont[t][1]:>8}")
        f_ini = (_parse_utc(inicio).astimezone(loc.tzinfo).strftime("%d/%m/%Y") if inicio else "—")
        d1, d2 = (dom - timedelta(days=7)).strftime("%d/%m"), dom.strftime("%d/%m/%Y")
        desc = [f"Periodo: {d1} → {d2} (7 días hasta el domingo a las {HORA_INFORME}:00, hora de Madrid)",
                f"Seguimiento activo desde el {f_ini}. Las enviadas y las de sombra se cuentan y se miden por separado:",
                self._linea_recuento("**Enviadas** (avisos que llegaron a Discord)", rec.get(("senales", "enviada"))),
                self._linea_recuento("**Sombra** (detectadas pero NO enviadas)", rec.get(("senales", "sombra"))),
                self._linea_compras(rec),
                "", "**Señales de esta semana**", "```", *tabla, "```"]
        if motivos:
            desc.append("En sombra por: " + " · ".join(f"{MOTIVOS.get(k, k)} {v}" for k, v in sorted(motivos.items(), key=lambda x: -x[1])))
        desc += ["", "• **Enviadas**: los avisos que llegaron a Discord.",
                 "• **Sombra**: señales que el bot detectó pero NO envió (filtro diario, cooldown o criterios de COMPRAS). "
                 "Se miden igual para comprobar si esos filtros ayudan o no, pero sus resultados NUNCA se suman a los de las enviadas.",
                 "• **Stop/objetivo**: «PUBLICADOS» = los niveles que salieron en el aviso de Discord (cortes, volumen inusual y COMPRAS enviadas). "
                 "«TEÓRICOS» = los mismos cálculos por ATR para señales que no los publicaron (pre-avisos, rebotes y señales en sombra). "
                 "En ambos casos es una simulación sobre velas (cuál se habría tocado antes): no son operaciones ejecutadas."]
        partes = [{"title": f"📊 Informe semanal de seguimiento · semana {semana[1]} de {semana[0]}",
                   "description": "\n".join(desc)[:4000], "color": 0x6366F1}]

        # --- partes siguientes: resultados medidos por grupo ---
        grupos = self._grupos()
        claves = sorted(grupos, key=lambda k: (k[1] != "enviada", ORDEN_TIPOS.index(k[0]), str(k[2])))
        claves = [k for k in claves if grupos[k]["ids"] > 0]
        campos = [self._campo_grupo(k, grupos[k]) for k in claves]
        pie = ("Resultados ACUMULADOS desde el inicio del seguimiento. Rentabilidad direccional (en bajistas, positivo = bajó el precio) "
               "desde la apertura de la vela siguiente a la señal, sin comisiones ni deslizamiento. "
               "'vs ref' = diferencia con la media del mismo activo en las ~300 velas previas. "
               "v = velas de la temporalidad del bot. IC95 = intervalo de confianza de Wilson; las señales seguidas de un mismo activo no son "
               "independientes, así que los intervalos son optimistas. Stop/objetivo: simulación sobre velas, no operaciones ejecutadas. "
               "Describe lo ocurrido; no predice ni es asesoramiento financiero.")
        if not campos:
            partes[0]["description"] += "\n\n_Todavía no hay señales registradas._"
        actual, tam = [], 0
        for c in campos:
            t = len(c["name"]) + len(c["value"])
            if actual and (len(actual) >= 6 or tam + t > 4800):
                partes.append({"title": "📈 Resultados medidos", "color": 0x6366F1, "fields": actual})
                actual, tam = [], 0
            actual.append(c)
            tam += t
        if actual:
            partes.append({"title": "📈 Resultados medidos", "color": 0x6366F1, "fields": actual})
        partes[-1]["footer"] = {"text": pie[:2000]}
        return partes

    # ---- informe semanal sin duplicados ----
    def _claves_informe(self, semana, memoria):
        claves = {k for k in self._inf if k.startswith(f"{semana}|")}
        if memoria is not None:
            claves |= set(memoria.get(semana, []))
        return claves

    @staticmethod
    def _estado_parte(claves, semana, i):
        """hecho · incierto (hay un intento sin resultado: puede haber llegado) · agotado · pendiente."""
        base = f"{semana}|{i}|"
        if base + "enviado" in claves:
            return "hecho", 0
        intentos = sum(1 for c in claves if c.startswith(base + "intento"))
        rechazos = sum(1 for c in claves if c.startswith(base + "rechazado"))
        if intentos > rechazos:
            return "incierto", intentos
        if intentos >= MAX_INTENTOS_PARTE:
            return "agotado", intentos
        return "pendiente", intentos

    def _marcar(self, clave, semana, memoria, guardar):
        """Anota un hecho del informe en informes.jsonl (con fsync) y en la memoria del bot. Si no se puede anotar
        en informes.jsonl lanza error: en ese caso NO se envía nada."""
        self._anadir("informes", [{"v": ESQUEMA, "clave": clave, "semana": semana, "registrada_utc": _iso_utc()}])
        if memoria is not None:
            lista = memoria.setdefault(semana, [])
            if clave not in lista:
                lista.append(clave)
            if guardar:
                guardar()

    def informe_semanal_si_toca(self, enviar, ahora_utc=None, forzar=False, semana_hecha=None, memoria=None, guardar=None):
        """Envía el informe una vez por semana (domingo desde las 20:00, hora de Madrid; si ese día no se pudo
        enviar entero, se sigue intentando hasta 36 h después).

        enviar(embed) debe devolver True (Discord lo aceptó), False (lo rechazó: seguro que no llegó) o None
        (sin confirmación: puede haber llegado).

        Protección contra duplicados, por cada parte:
          1. se anota el INTENTO (fsync) ANTES de enviar; si no se puede anotar, no se envía;
          2. justo después se anota 'enviado' o 'rechazado';
          3. todo se guarda en dos sitios: informes.jsonl y 'memoria' (el estado del bot, que se guarda aparte);
             se lee la unión de los dos, así que basta con que sobreviva uno;
          4. un intento sin resultado (el proceso murió, o no hubo confirmación) se considera INCIERTO y esa parte
             NO se reenvía sola: se prefiere perder una parte del informe a duplicarla. Se avisa en el log.
        Limitación: si se pierden a la vez los dos sitios (p. ej. el ejecutor desaparece antes de guardar nada),
        o si Discord acepta el mensaje y el proceso muere en los milisegundos entre la aceptación y el apunte local,
        no hay forma de saberlo: Discord no permite consultar si un mensaje de webhook ya llegó.

        Devuelve la clave de la semana cuando todas las partes están resueltas (enviadas, inciertas o abandonadas
        tras MAX_INTENTOS_PARTE rechazos), o None si falta alguna por enviar. Deja el detalle en self.estado_informe."""
        self.estado_informe = None
        ahora = ahora_utc or datetime.now(timezone.utc)
        loc = _hora_madrid(ahora)
        dom = _toca_informe(loc)
        iso = dom.isocalendar()
        semana = f"{iso[0]}-W{iso[1]:02d}"
        if not forzar and (loc - dom) > timedelta(hours=RECUPERACION_INFORME_H):
            return None
        if semana_hecha == semana:
            return semana
        with self._bloqueo():
            self._sincronizar()
        if memoria is not None:
            for otra in [k for k in memoria if k != semana]:
                memoria.pop(otra, None)
        partes = self.construir_informe(ahora)
        self.estado_informe = {"semana": semana, "partes": len(partes), "enviadas": [], "inciertas": [], "agotadas": []}
        for i, embed in enumerate(partes):
            est, intentos = self._estado_parte(self._claves_informe(semana, memoria), semana, i)
            if est == "hecho":
                self.estado_informe["enviadas"].append(i)
                continue
            if est in ("incierto", "agotado"):
                self.estado_informe["inciertas" if est == "incierto" else "agotadas"].append(i)
                continue
            n = intentos + 1
            self._marcar(f"{semana}|{i}|intento{n}", semana, memoria, guardar)       # ANTES de enviar
            try:
                res = enviar(embed)
            except Exception as e:
                self.log(f"Seguimiento: error al enviar la parte {i + 1} del informe {semana}: {type(e).__name__}")
                res = None
            if res is None:
                self.log(f"Seguimiento: parte {i + 1} del informe {semana} SIN confirmación de Discord; no se reenviará sola")
                self.estado_informe["inciertas"].append(i)
                return None
            if res:
                self._marcar(f"{semana}|{i}|enviado", semana, memoria, guardar)
                self.estado_informe["enviadas"].append(i)
                continue
            self._marcar(f"{semana}|{i}|rechazado{n}", semana, memoria, guardar)
            self.log(f"Seguimiento: Discord rechazó la parte {i + 1} del informe {semana} (intento {n}/{MAX_INTENTOS_PARTE})")
            return None
        return semana


if __name__ == "__main__":      # python seguimiento.py [carpeta_de_datos]: resumen rápido por pantalla
    import sys
    carpeta = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "datos")
    seg = Seguimiento(carpeta, log=print)
    rec = seg._recuento()      # [registradas, medidas, en espera, caducadas]; enviadas y sombra SIEMPRE por separado
    for nombre, clave in (("Enviadas", ("senales", "enviada")), ("Sombra", ("senales", "sombra")),
                          ("COMPRAS publicadas", ("compras", "enviada")), ("COMPRAS no publicadas", ("compras", "sombra"))):
        c = rec.get(clave, [0, 0, 0, 0])
        print(f"{nombre}: {c[0]} registradas · {c[1]} medidas a 24 velas · {c[2]} en espera · {c[3]} caducadas")
    print(f"Líneas corruptas ignoradas: {seg.lineas_corruptas}")
