# -*- coding: utf-8 -*-
"""
RADAR TRULLÁS v2
Escanea bolsa y cripto con el método de triple SMA (6 / 70 / 200) y avisa por Discord.

Novedades respecto a la v1:
- Criptos desde Binance (velas de 4h reales y volumen real), elegidas solas por liquidez.
- Acciones filtradas por dinero negociado al día (fuera los valores poco líquidos).
- Velas de 4h alineadas con la apertura de cada bolsa (como en TradingView).
- RSI y ATR calculados como en TradingView (método Wilder).
- Volumen comparado con la misma franja horaria de días anteriores.
- No repite avisos al reiniciar (guarda estado en estado_radar.json).
- Los pre-avisos no se repiten cada 4 horas (enfriamiento).
- Precios de memecoins con los decimales correctos.
- Las señales importantes pasan primero por la IA.
- Descarga incremental: tras la primera ronda solo baja los últimos días.
- Resumen diario y avisos de salud del bot en el canal ESTADO.
"""
import io
import json
import math
import os
import socket
import sys
import time
import traceback
import logging
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

import matplotlib
matplotlib.use("Agg")  # necesario para generar gráficos sin pantalla

import pandas as pd
import requests
import yfinance as yf
import mplfinance as mpf

try:
    from google import genai
    from google.genai import types
except Exception:
    genai = None
    types = None

logging.getLogger("yfinance").setLevel(logging.CRITICAL)
pd.options.mode.chained_assignment = None

CARPETA = os.path.dirname(os.path.abspath(__file__))
RUTA_LOG = os.path.join(CARPETA, "radar.log")
RUTA_ESTADO = os.path.join(CARPETA, "estado_radar.json")
RUTA_SP500 = os.path.join(CARPETA, "sp500_cache.csv")
RUTA_UNIVERSO = os.path.join(CARPETA, "universo_cache.json")
UNA_VEZ = os.environ.get("RADAR_UNA_VEZ") == "1" or "--una-vez" in sys.argv   # GitHub Actions: una ronda y salir
RUTA_DATOS = os.environ.get("RADAR_DATOS") or os.path.join(CARPETA, "datos")   # seguimiento de señales (seguimiento.py)
VERSION_BOT = "2026-12-16-fase1-academy"     # se guarda con cada señal para saber con qué versión salió
_e_seg = None
try:
    import seguimiento as _seg        # opcional: si falta o falla, el radar funciona igual que antes
except Exception as _e:
    _seg, _e_seg = None, _e


def log(msg):
    linea = f"[{datetime.now():%d/%m %H:%M:%S}] {msg}"
    try:
        print(linea, flush=True)
    except UnicodeEncodeError:
        print(linea.encode("ascii", "replace").decode(), flush=True)
    try:
        if os.path.exists(RUTA_LOG) and os.path.getsize(RUTA_LOG) > 2_000_000:
            os.replace(RUTA_LOG, RUTA_LOG + ".old")
        with open(RUTA_LOG, "a", encoding="utf-8") as f:
            f.write(linea + "\n")
    except Exception:
        pass


# ==============================================================================
# 1. CLAVES (archivo claves.txt, no hace falta tocar este archivo)
# ==============================================================================
CANALES = ["GENERAL", "ALCISTAS", "BAJISTAS", "PREAVISOS", "BALLENAS", "SENTIMIENTO", "ESTADO",
           "COMPRAS", "REBOTES", "NOTICIAS", "INFORMACION", "SEGUIMIENTO", "ACADEMY"]


def _leer_claves():
    """Lee claves.txt con lineas NOMBRE=valor (sin comillas).
    En GitHub Actions no hay archivo: se usa el secreto CLAVES (mismo contenido que claves.txt)."""
    ruta = os.path.join(CARPETA, "claves.txt")
    datos = {}
    lineas = []
    try:
        with open(ruta, encoding="utf-8-sig") as f:
            lineas = f.read().splitlines()
    except FileNotFoundError:
        texto = os.environ.get("CLAVES", "")
        if texto.strip():
            lineas = texto.splitlines()
        else:
            log("⚠️ No encuentro claves.txt (ni el secreto CLAVES)")
    for linea in lineas:
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        k, v = linea.split("=", 1)
        datos[k.strip().upper()] = v.strip().strip('"').strip("'").strip()
    return datos


_claves = _leer_claves()
if not _claves.get("GENERAL") and _claves.get("ALERTAS"):
    _claves["GENERAL"] = _claves["ALERTAS"]
GEMINI_API_KEY = str(_claves.get("GEMINI") or os.environ.get("GEMINI_API_KEY") or "")
WEBHOOKS = {c: _claves.get(c, "") for c in CANALES}
ROL_CORTES = "".join(ch for ch in _claves.get("ROL_CORTES", "") if ch.isdigit())  # ID del rol a mencionar en los cortes


def _es_webhook(v):
    return v.startswith("https://discord.com/api/webhooks/") or v.startswith("https://discordapp.com/api/webhooks/")


def webhook_de(canal):
    """Devuelve el webhook del canal; si no existe, usa GENERAL."""
    for c in (canal, "GENERAL"):
        if _es_webhook(WEBHOOKS.get(c, "")):
            return WEBHOOKS[c]
    return ""


# ==============================================================================
# 2. AJUSTES DEL RADAR (MÉTODO DAVID TRULLÁS)
# ==============================================================================
TEMPORALIDAD = "4h"                 # Velas principales: "1h", "4h" o "1d"
UMBRAL_PROXIMIDAD = 0.75            # Distancia (%) entre SMA 6 y SMA 70 para pre-aviso
FILTRO_DIARIO_1D = True             # Exige que el precio diario esté del lado correcto de la SMA 200 diaria
MULTIPLICADOR_VOLUMEN = 3.0         # Volumen inusual: X veces la media de su misma franja horaria
STOP_ATR = 1.5                      # Stop orientativo = precio -/+ 1,5 ATR
OBJETIVO_ATR = 3.0                  # Objetivo orientativo = precio +/- 3 ATR

# Para no repetir el mismo aviso una y otra vez
ENFRIAMIENTO_PREAVISO_HORAS = 24    # un pre-aviso del mismo activo como mucho cada 24 h
ENFRIAMIENTO_VOLUMEN_HORAS = 12     # un aviso de volumen del mismo activo como mucho cada 12 h

# Inteligencia artificial
MODELO_IA = _claves.get("MODELO") or "gemini-3.5-flash-lite"  # se cambia en claves.txt con MODELO=...
MAX_IA_POR_RONDA = 8                # análisis IA por ronda (las señales fuertes van primero)
IA_EN_PREAVISOS = False             # los pre-avisos aún no son señal: no gastan IA

# Qué activos vigilar
TOP_CRIPTOS = 80                    # las N criptos con más volumen en Binance (frente a USDT)
MIN_VOLUMEN_CRIPTO_24H = 5_000_000  # mínimo negociado en 24 h (USDT) para entrar en la lista
MIN_VOLUMEN_MEMECOIN_24H = 2_000_000  # las memecoins conocidas entran con menos volumen
VERSION_UNIVERSO = 2                # súbela para obligar a rehacer la lista de activos
MEMECOINS = {"DOGE", "SHIB", "PEPE", "BONK", "WIF", "FLOKI", "TRUMP", "PENGU", "FARTCOIN", "MEME", "NEIRO", "TURBO", "POPCAT", "MOODENG", "PNUT", "BOME", "ACT", "GOAT", "1000SATS", "1000CAT", "CHEEMS", "DOGS", "PEOPLE", "BRETT", "MEW", "SPX", "GIGA", "MOG", "PUMP", "USELESS"}
INCLUIR_SP500 = True                # añadir empresas del S&P 500
MAX_EMPRESAS_SP500 = 250            # solo las N más negociadas del S&P 500 (None = las ~500)
MIN_EFECTIVO_DIARIO = 5_000_000     # acciones: dinero medio negociado al día (USD/EUR)

# Ritmo
SEGUNDOS_ENTRE_RONDAS = 300         # 5 minutos (cada ronda solo descarga lo nuevo)
VELAS_MINIMAS = 210
MARGEN_RETRASO_MIN = 20             # Yahoo va con ~15 min de retraso en algunas bolsas
TAM_LOTE = 50
PAUSA_ENTRE_LOTES = 1.5

MINUTOS_TF = {"1h": 60, "4h": 240, "1d": 1440}[TEMPORALIDAD]
INTERVALO_YAHOO = "1h" if MINUTOS_TF < 1440 else "1d"
PERIODO_LARGO = "700d" if INTERVALO_YAHOO == "1h" else "5y"   # Yahoo da 1h hasta 730 días atrás
PERIODO_CORTO = "5d" if INTERVALO_YAHOO == "1h" else "1mo"
MAX_FILAS = 6000
BINANCE_BASES = ["https://data-api.binance.vision", "https://api.binance.com"]

client_ia = None
if genai and GEMINI_API_KEY and not GEMINI_API_KEY.startswith("PEGA"):
    try:
        client_ia = genai.Client(api_key=GEMINI_API_KEY)
    except Exception as e:
        log(f"No se pudo iniciar Gemini: {e}")

# Estado en memoria
cache_velas = {}        # ticker -> velas brutas
cache_diario = {}       # ticker -> (momento, (precio_diario, ema200_diaria) o None)
ultima_evaluada = {}    # ticker -> última vela ya analizada
estado = {}             # se guarda en estado_radar.json


# ==============================================================================
# 3. ESTADO PERSISTENTE (para no repetir avisos al reiniciar)
# ==============================================================================
def cargar_estado():
    base = {"vistas": {}, "ultimo": {}, "fng": {}, "contadores": {}, "resumen": "", "aviso_datos": 0, "noticias": "", "info_version": "", "informe_semana": "", "informe_progreso": {}, "academia": {}}
    try:
        with open(RUTA_ESTADO, encoding="utf-8") as f:
            datos = json.load(f)
        for k in base:
            if k in datos:
                base[k] = datos[k]
    except Exception:
        pass
    return base


def guardar_estado():
    limite = time.time() - 10 * 86400
    estado["vistas"] = {k: v for k, v in estado["vistas"].items() if v >= limite}
    estado["ultimo"] = {k: v for k, v in estado["ultimo"].items() if v >= limite}
    try:
        tmp = RUTA_ESTADO + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(estado, f, ensure_ascii=False)
        os.replace(tmp, RUTA_ESTADO)
    except Exception as e:
        log(f"No se pudo guardar el estado: {e}")


def contar(canal):
    hoy = datetime.now().strftime("%Y-%m-%d")
    if estado["contadores"].get("fecha") != hoy:
        estado["contadores"] = {"fecha": hoy}
    estado["contadores"][canal] = estado["contadores"].get(canal, 0) + 1


# ==============================================================================
# 4. UNIVERSO DE ACTIVOS
# ==============================================================================
INDICES_Y_MATERIAS = {
    "^GSPC": "S&P 500", "^NDX": "Nasdaq 100", "^DJI": "Dow Jones", "^RUT": "Russell 2000",
    "^IBEX": "IBEX 35", "^GDAXI": "DAX Alemán", "^STOXX50E": "Euro Stoxx 50", "^FCHI": "CAC 40",
    "^FTSE": "FTSE 100", "^N225": "Nikkei 225", "GC=F": "Oro", "SI=F": "Plata",
    "HG=F": "Cobre", "CL=F": "Petróleo WTI", "NG=F": "Gas Natural", "ZC=F": "Maíz",
    "ARKK": "ETF Innovación (ARK)", "SOXX": "ETF Semiconductores", "TAN": "ETF Energía Solar",
    "URA": "ETF Uranio/Nuclear", "BOTZ": "ETF Robótica e IA", "IBIT": "ETF Bitcoin BlackRock",
}

EMERGENTES = {
    "PLTR": "Palantir", "SMCI": "Super Micro Computer", "ARM": "Arm Holdings",
    "IONQ": "IonQ (Cuántica)", "RGTI": "Rigetti (Cuántica)", "QBTS": "D-Wave (Cuántica)",
    "RKLB": "Rocket Lab (Espacio)", "ASTS": "AST SpaceMobile", "LUNR": "Intuitive Machines",
    "SOFI": "SoFi Technologies", "HOOD": "Robinhood", "AFRM": "Affirm", "UPST": "Upstart",
    "MARA": "MARA Holdings", "RIOT": "Riot Platforms", "CLSK": "CleanSpark", "MSTR": "Strategy",
    "HIMS": "Hims & Hers Health", "DUOL": "Duolingo", "RDDT": "Reddit", "SNAP": "Snap",
    "PINS": "Pinterest", "ROKU": "Roku", "SPOT": "Spotify", "SHOP": "Shopify",
    "MELI": "MercadoLibre", "NU": "Nu Holdings", "SE": "Sea Limited",
    "RIVN": "Rivian", "LCID": "Lucid Motors", "NIO": "NIO", "XPEV": "XPeng", "LI": "Li Auto",
    "ENPH": "Enphase Energy", "FSLR": "First Solar", "OKLO": "Oklo (Nuclear IA)",
    "SMR": "NuScale Power", "CCJ": "Cameco (Uranio)", "APP": "AppLovin", "CVNA": "Carvana",
    "CELH": "Celsius Holdings", "ELF": "e.l.f. Beauty", "CAVA": "CAVA Group", "GRAB": "Grab",
}

EUROPA = {
    "ITX.MC": "Inditex", "SAN.MC": "Santander", "BBVA.MC": "BBVA", "IBE.MC": "Iberdrola",
    "CABK.MC": "CaixaBank", "REP.MC": "Repsol", "TEF.MC": "Telefónica", "FER.MC": "Ferrovial",
    "AENA.MC": "Aena", "ELE.MC": "Endesa", "NTGY.MC": "Naturgy", "AMS.MC": "Amadeus",
    "CLNX.MC": "Cellnex", "ACS.MC": "ACS", "SAB.MC": "Sabadell", "BKT.MC": "Bankinter",
    "GRF.MC": "Grifols", "IAG.MC": "IAG", "MAP.MC": "Mapfre", "LOG.MC": "Logista",
    "SOL.MC": "Solaria", "ANE.MC": "Acciona Energía", "ROVI.MC": "Laboratorios Rovi",
    "IDR.MC": "Indra Sistemas", "PUIG.MC": "Puig Brands",
    "ASML.AS": "ASML", "MC.PA": "LVMH", "RMS.PA": "Hermès", "TTE.PA": "TotalEnergies",
    "AIR.PA": "Airbus", "SAP.DE": "SAP", "SIE.DE": "Siemens", "RHM.DE": "Rheinmetall",
    "NOVO-B.CO": "Novo Nordisk", "RACE": "Ferrari",
}

# Si Binance no responde, se usan estas criptos grandes desde Yahoo
CRIPTOS_RESERVA = ["BTC", "ETH", "SOL", "XRP", "BNB", "ADA", "DOGE", "TRX", "AVAX", "LINK",
                   "DOT", "BCH", "LTC", "XLM", "HBAR", "ATOM", "ETC"]

# Monedas estables, envoltorios y tokens de oro: no tienen sentido para el método
NO_CRIPTO = {"USDT", "USDC", "FDUSD", "TUSD", "DAI", "USDP", "BUSD", "USDE", "USD1", "EUR", "EURI",
             "PYUSD", "AEUR", "XUSD", "BFUSD", "USDS", "RLUSD", "PAXG", "XAUT", "WBTC", "WBETH",
             "BETH", "STETH", "WETH", "GBP", "TRY", "BRL", "JPY", "UST", "USTC", "SUSD"}


def es_estable(base):
    """Estables y envoltorios: no tienen sentido para el método (RWUSD, USDG, ...)."""
    return base in NO_CRIPTO or base.endswith("USD") or base.startswith("USD") or base.endswith("EUR")


def _binance_get(ruta, params=None):
    for base in BINANCE_BASES:
        try:
            r = requests.get(base + ruta, params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
        except Exception:
            continue
    return None


def criptos_binance():
    """Las criptos más negociadas en Binance frente a USDT, sin estables."""
    datos = _binance_get("/api/v3/ticker/24hr")
    if not isinstance(datos, list):
        return []
    ahora_ms = time.time() * 1000
    filas = []
    for x in datos:
        s = x.get("symbol", "")
        if not s.endswith("USDT"):
            continue
        base = s[:-4]
        if not base or es_estable(base):
            continue
        try:
            vol = float(x.get("quoteVolume", 0))
            if ahora_ms - float(x.get("closeTime", 0)) > 6 * 3600 * 1000:
                continue  # par sin actividad (retirado)
        except Exception:
            continue
        if vol >= MIN_VOLUMEN_CRIPTO_24H or (base in MEMECOINS and vol >= MIN_VOLUMEN_MEMECOIN_24H):
            filas.append((base, vol))
    filas.sort(key=lambda f: f[1], reverse=True)
    elegidas = filas[:TOP_CRIPTOS]
    nombres = {b for b, _ in elegidas}
    elegidas += [f for f in filas[TOP_CRIPTOS:] if f[0] in MEMECOINS and f[0] not in nombres]
    return elegidas


def lista_sp500():
    url = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
    try:
        tabla = pd.read_csv(url)
        tabla.to_csv(RUTA_SP500, index=False)
    except Exception as e:
        log(f"Aviso cargando lista S&P 500 ({e}); uso la copia guardada")
        try:
            tabla = pd.read_csv(RUTA_SP500)
        except Exception:
            return {}
    return {str(f["Symbol"]).replace(".", "-"): str(f["Security"]) for _, f in tabla.iterrows()}


def efectivo_diario(tickers):
    """Dinero medio negociado al día (precio x volumen, últimas ~20 sesiones)."""
    res = {}
    for i in range(0, len(tickers), 100):
        lote = tickers[i:i + 100]
        try:
            d = yf.download(lote, period="1mo", interval="1d", group_by="ticker",
                            progress=False, threads=True, auto_adjust=True)
        except Exception as e:
            log(f"Error midiendo liquidez: {e}")
            continue
        if d is None or d.empty:
            continue
        for t in lote:
            try:
                sub = d[t] if isinstance(d.columns, pd.MultiIndex) else d
                v = (sub["Close"] * sub["Volume"]).dropna().tail(20).mean()
                if pd.notna(v):
                    res[t] = float(v)
            except Exception:
                continue
        time.sleep(PAUSA_ENTRE_LOTES)
    return res


def construir_universo():
    """Devuelve {ticker: {nombre, fuente, grupo}} y un resumen por grupos."""
    universo = {}

    criptos = criptos_binance()
    if criptos:
        for base, _ in criptos:
            universo[f"{base}USDT"] = {"nombre": f"{base} (Cripto)", "fuente": "binance", "grupo": "Cripto"}
    else:
        log("⚠️ Binance no responde: uso criptos de reserva desde Yahoo")
        for c in CRIPTOS_RESERVA:
            universo[f"{c}-USD"] = {"nombre": f"{c} (Cripto)", "fuente": "yahoo", "grupo": "Cripto"}

    for t, n in INDICES_Y_MATERIAS.items():
        universo[t] = {"nombre": n, "fuente": "yahoo", "grupo": "Índices/Materias/ETF"}

    con_filtro = {}
    for grupo, lista in (("Emergentes EE. UU.", EMERGENTES), ("Europa", EUROPA)):
        for t, n in lista.items():
            con_filtro.setdefault(t, {"nombre": n, "fuente": "yahoo", "grupo": grupo})
    sp = lista_sp500() if INCLUIR_SP500 else {}
    for t, n in sp.items():
        con_filtro.setdefault(t, {"nombre": n, "fuente": "yahoo", "grupo": "S&P 500"})

    liquidez = efectivo_diario(list(con_filtro))
    if len(liquidez) < len(con_filtro) * 0.3:
        log("⚠️ No pude medir la liquidez de la mayoría: no filtro por liquidez esta vez")
        liquidez = None

    sp_ok = []
    for t, info in con_filtro.items():
        if liquidez is not None and liquidez.get(t, 0) < MIN_EFECTIVO_DIARIO:
            continue
        if info["grupo"] == "S&P 500":
            sp_ok.append(t)
        else:
            universo[t] = info
    if MAX_EMPRESAS_SP500 and liquidez is not None:
        sp_ok.sort(key=lambda t: liquidez.get(t, 0), reverse=True)
        sp_ok = sp_ok[:MAX_EMPRESAS_SP500]
    for t in sp_ok:
        universo[t] = con_filtro[t]

    resumen = {}
    for info in universo.values():
        resumen[info["grupo"]] = resumen.get(info["grupo"], 0) + 1
    return universo, resumen


# ==============================================================================
# 5. DESCARGA DE VELAS (incremental)
# ==============================================================================
COLUMNAS = ["Open", "High", "Low", "Close", "Volume"]


def _fusionar(viejo, nuevo):
    if viejo is None or viejo.empty:
        return nuevo.tail(MAX_FILAS)
    df = pd.concat([viejo, nuevo])
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df.tail(MAX_FILAS)


def _descargar_yahoo(tickers, periodo):
    resultado = {}
    for i in range(0, len(tickers), TAM_LOTE):
        lote = tickers[i:i + TAM_LOTE]
        datos = None
        for intento in range(2):
            try:
                datos = yf.download(lote, period=periodo, interval=INTERVALO_YAHOO, group_by="ticker",
                                    progress=False, threads=True, auto_adjust=True)
                break
            except Exception as e:
                log(f"Yahoo falló en un lote ({e}); reintento en 20 s")
                time.sleep(20)
        if datos is None or datos.empty:
            continue
        for t in lote:
            try:
                if isinstance(datos.columns, pd.MultiIndex):
                    if t not in datos.columns.get_level_values(0):
                        continue
                    df = datos[t].copy()
                elif len(lote) == 1:
                    df = datos.copy()
                else:
                    continue
                if "Volume" not in df.columns:
                    df["Volume"] = 0.0
                df = df[COLUMNAS].dropna(subset=["Open", "High", "Low", "Close"])
                if df.empty:
                    continue
                df["Volume"] = df["Volume"].fillna(0)
                idx = pd.DatetimeIndex(df.index)
                df.index = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
                resultado[t] = df
            except Exception:
                continue
        time.sleep(PAUSA_ENTRE_LOTES)
    return resultado


def velas_binance(simbolo, intervalo, limite):
    data = _binance_get("/api/v3/klines", {"symbol": simbolo, "interval": intervalo, "limit": limite})
    if not isinstance(data, list) or not data:
        return None
    df = pd.DataFrame([fila[:7] for fila in data],
                      columns=["t", "Open", "High", "Low", "Close", "Volume", "close_time"])
    df.index = pd.to_datetime(df["t"].astype("int64"), unit="ms", utc=True)
    return df[COLUMNAS + ["close_time"]].astype(float)


def actualizar_datos(universo, completo):
    """Descarga velas nuevas. Devuelve cuántos activos de Yahoo respondieron."""
    yahoo = [t for t, i in universo.items() if i["fuente"] == "yahoo"]
    binance = [t for t, i in universo.items() if i["fuente"] == "binance"]

    for t in list(cache_velas):
        if t not in universo:
            cache_velas.pop(t, None)

    largos = [t for t in yahoo if completo or t not in cache_velas]
    cortos = [t for t in yahoo if t not in largos]
    recibidos = 0
    if largos:
        for t, df in _descargar_yahoo(largos, PERIODO_LARGO).items():
            cache_velas[t] = df.tail(MAX_FILAS)
            recibidos += 1
    if cortos:
        for t, df in _descargar_yahoo(cortos, PERIODO_CORTO).items():
            cache_velas[t] = _fusionar(cache_velas.get(t), df)
            recibidos += 1

    for s in binance:
        nuevo = completo or s not in cache_velas
        df = velas_binance(s, TEMPORALIDAD, 1000 if nuevo else 10)
        if df is not None:
            cache_velas[s] = df if nuevo else _fusionar(cache_velas.get(s), df)
        time.sleep(0.1)
    return recibidos, len(yahoo)


# ==============================================================================
# 6. VELAS CERRADAS (4h alineadas con la apertura de cada bolsa)
# ==============================================================================
ZONAS = {"^IBEX": "Europe/Madrid", "^GDAXI": "Europe/Berlin", "^STOXX50E": "Europe/Berlin",
         "^FCHI": "Europe/Paris", "^FTSE": "Europe/London", "^N225": "Asia/Tokyo"}
SUFIJOS_ZONA = {".MC": "Europe/Madrid", ".PA": "Europe/Paris", ".DE": "Europe/Berlin",
                ".AS": "Europe/Amsterdam", ".CO": "Europe/Copenhagen", ".L": "Europe/London"}


def zona_horaria(ticker):
    if ticker.endswith("-USD"):
        return "UTC"
    if ticker in ZONAS:
        return ZONAS[ticker]
    for suf, tz in SUFIJOS_ZONA.items():
        if ticker.endswith(suf):
            return tz
    return "America/New_York"


def _desfase_sesion(idx):
    """Minutos de desfase para que la primera vela del día empiece con la apertura (9:30 en EE. UU., 9:00 en Madrid…)."""
    recientes = idx[idx >= idx[-1] - pd.Timedelta(days=40)]
    if len(recientes) == 0:
        return pd.Timedelta(0)
    s = pd.Series(recientes, index=recientes.normalize())
    primeras = s.groupby(level=0).min()
    minutos = (primeras.dt.hour * 60 + primeras.dt.minute).mode()
    if minutos.empty:
        return pd.Timedelta(0)
    return pd.Timedelta(minutes=int(minutos.iloc[0]) % MINUTOS_TF)


AGREGAR = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}


def velas_cerradas(ticker, info):
    raw = cache_velas.get(ticker)
    if raw is None or raw.empty:
        return None

    if info["fuente"] == "binance":
        df = raw[raw["close_time"] < time.time() * 1000].drop(columns="close_time")
        df.index = df.index.tz_localize(None)
        return df

    if MINUTOS_TF >= 1440:
        df = raw.copy()
        df.index = df.index.tz_localize(None)
        hoy = pd.Timestamp.now(tz=zona_horaria(ticker)).date()
        return df[df.index.date < hoy]

    tz = zona_horaria(ticker)
    local = raw.copy()
    local.index = local.index.tz_convert(tz).tz_localize(None)  # hora de pared de la bolsa (evita líos con el cambio de hora)
    ahora = pd.Timestamp.now(tz=tz).tz_localize(None)
    df = local.resample(f"{MINUTOS_TF}min", offset=_desfase_sesion(local.index)).agg(AGREGAR)
    df = df.dropna(subset=["Close"])
    if df.empty:
        return df
    fin_ultima = df.index[-1] + pd.Timedelta(minutes=MINUTOS_TF + MARGEN_RETRASO_MIN)
    mercado_parado = (ahora - local.index[-1]) >= pd.Timedelta(minutes=90)
    if not (fin_ultima <= ahora or mercado_parado):
        df = df.iloc[:-1]  # la última vela aún se está formando
    return df


# ==============================================================================
# 7. INDICADORES Y SEÑALES
# ==============================================================================
def calcular_indicadores(df):
    df = df.copy()
    c = df["Close"]
    # Medias móviles SIMPLES (SMA) de 6, 70 y 200 velas. Las columnas se siguen llamando EMA6/EMA70/EMA200 por compatibilidad
    # con los datos ya guardados, pero desde 2026-12-20 son SMA (media aritmética), no exponenciales.
    df["EMA6"] = c.rolling(6).mean()
    df["EMA70"] = c.rolling(70).mean()
    df["EMA200"] = c.rolling(200).mean()

    # Estocástico %K(14,3)
    low_14 = df["Low"].rolling(14).min()
    high_14 = df["High"].rolling(14).max()
    rango = (high_14 - low_14).where(lambda x: x > 0)
    df["STOCH_K"] = (100 * (c - low_14) / rango).rolling(3).mean()

    # RSI 14 (Wilder, igual que TradingView)
    delta = c.diff()
    gan = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    per = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    rsi = 100 - 100 / (1 + gan / per)
    df["RSI"] = rsi.where(per != 0, 100.0)

    # ATR 14 (Wilder)
    tr = pd.concat([df["High"] - df["Low"],
                    (df["High"] - c.shift()).abs(),
                    (df["Low"] - c.shift()).abs()], axis=1).max(axis=1)
    df["ATR"] = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()

    # Volumen frente a la media de la MISMA franja horaria (sin contar la vela actual)
    franja = df.index.strftime("%H:%M") if MINUTOS_TF < 1440 else ["d"] * len(df)
    media = df["Volume"].groupby(franja).transform(lambda s: s.shift(1).rolling(20, min_periods=5).mean())
    df["VOL_RATIO"] = df["Volume"] / media.where(media > 0)
    return df


TIPOS = {
    "CORTE_UP": dict(canal="ALCISTAS", color=0x22C55E, emoji="🟢🚀", prioridad=0, direccion="UP",
                     titulo="CORTE ALCISTA (SMA 6 cruza por encima de la SMA 70)", enfriamiento_h=0, niveles=True, ia=True),
    "CORTE_DOWN": dict(canal="BAJISTAS", color=0xEF4444, emoji="🔴📉", prioridad=0, direccion="DOWN",
                       titulo="CORTE BAJISTA (SMA 6 cruza por debajo de la SMA 70)", enfriamiento_h=0, niveles=True, ia=True),
    "BALLENA": dict(canal="BALLENAS", color=0x38BDF8, emoji="🔊📈", prioridad=1, direccion="UP",
                    titulo="VOLUMEN INUSUAL", enfriamiento_h=ENFRIAMIENTO_VOLUMEN_HORAS, niveles=True, ia=True),
    "PRE_UP": dict(canal="PREAVISOS", color=0xFACC15, emoji="🟡📈", prioridad=2, direccion="UP",
                   titulo="PRE-AVISO ALCISTA: a punto de cortar hacia ARRIBA", enfriamiento_h=ENFRIAMIENTO_PREAVISO_HORAS,
                   niveles=False, ia=IA_EN_PREAVISOS),
    "PRE_DOWN": dict(canal="PREAVISOS", color=0xF97316, emoji="🟠📉", prioridad=2, direccion="DOWN",
                     titulo="PRE-AVISO BAJISTA: a punto de cortar hacia ABAJO", enfriamiento_h=ENFRIAMIENTO_PREAVISO_HORAS,
                     niveles=False, ia=IA_EN_PREAVISOS),
}


def _f(x, defecto=float("nan")):
    try:
        x = float(x)
        return x if math.isfinite(x) else defecto
    except Exception:
        return defecto


def detectar_senal(df):
    """Devuelve (tipo, datos) de la última vela cerrada, o (None, None)."""
    u, a, h3 = df.iloc[-1], df.iloc[-2], df.iloc[-4]
    precio = _f(u["Close"])
    ema6, ema70, ema200 = _f(u["EMA6"]), _f(u["EMA70"]), _f(u["EMA200"])
    ema6_prev, ema70_prev = _f(a["EMA6"]), _f(a["EMA70"])
    ema70_antes, ema200_antes = _f(h3["EMA70"]), _f(h3["EMA200"])
    if not (precio > 0):
        return None, None

    estructura_up = precio > ema200 and ema70 > ema200 and ema70 > ema70_antes and ema200 > ema200_antes
    estructura_down = precio < ema200 and ema70 < ema200 and ema70 < ema70_antes and ema200 < ema200_antes

    dist_6_70 = abs(ema6 - ema70) / precio * 100
    se_acercan = abs(ema6 - ema70) < abs(ema6_prev - ema70_prev)
    vol_ratio = _f(u["VOL_RATIO"])
    rango_vela = _f(u["High"]) - _f(u["Low"])
    cierre_alto = rango_vela > 0 and (precio - _f(u["Low"])) >= 0.5 * rango_vela

    tipo = None
    if estructura_up and ema6_prev <= ema70_prev and ema6 > ema70 and ema6 > ema6_prev:
        tipo = "CORTE_UP"
    elif estructura_down and ema6_prev >= ema70_prev and ema6 < ema70 and ema6 < ema6_prev:
        tipo = "CORTE_DOWN"
    elif estructura_up and vol_ratio >= MULTIPLICADOR_VOLUMEN and precio > _f(u["Open"]) and cierre_alto:
        tipo = "BALLENA"
    elif estructura_up and ema6 < ema70 and dist_6_70 <= UMBRAL_PROXIMIDAD and se_acercan and ema6 > ema6_prev:
        tipo = "PRE_UP"
    elif estructura_down and ema6 > ema70 and dist_6_70 <= UMBRAL_PROXIMIDAD and se_acercan and ema6 < ema6_prev:
        tipo = "PRE_DOWN"
    if not tipo:
        return None, None

    atr = _f(u["ATR"], precio * 0.02)
    datos = dict(precio=precio, ema6=ema6, ema70=ema70, ema200=ema200, dist_6_70=dist_6_70,
                 rsi=_f(u["RSI"], 50.0), stoch=_f(u["STOCH_K"]), vol_ratio=vol_ratio, atr=atr,
                 dist_200=(precio - ema200) / ema200 * 100)
    return tipo, datos


# ==============================================================================
# 8. FILTRO DIARIO (SMA 200 en velas de 1 día)
# ==============================================================================
def tendencia_diaria(ticker, info):
    c = cache_diario.get(ticker)
    if c and time.time() - c[0] < 3600:
        return c[1]
    res = None
    try:
        if info["fuente"] == "binance":
            df = velas_binance(ticker, "1d", 500)
            if df is not None:
                df = df[df["close_time"] < time.time() * 1000]
        else:
            df = yf.download(ticker, period="3y", interval="1d", progress=False, auto_adjust=True)
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
        if df is not None and not df.empty:
            cierre = df["Close"].dropna()
            if len(cierre) >= 200:
                res = (float(cierre.iloc[-1]), float(cierre.rolling(200).mean().iloc[-1]))
    except Exception as e:
        log(f"Error filtro diario {ticker}: {e}")
    cache_diario[ticker] = (time.time(), res)
    return res


# ==============================================================================
# 9. FORMATO, GRÁFICO Y DISCORD
# ==============================================================================
def moneda(ticker, info):
    if info["fuente"] == "binance":
        return "USDT"
    if ticker.startswith("^"):
        return "pts"
    for suf in (".MC", ".PA", ".DE", ".AS"):
        if ticker.endswith(suf):
            return "€"
    if ticker.endswith(".CO"):
        return "DKK"
    return "$"


def fmt_precio(p):
    """2 decimales para precios normales y los que hagan falta para memecoins (0.00001234)."""
    if not (p and math.isfinite(p)):
        return "N/A"
    ap = abs(p)
    if ap >= 1000:
        return f"{p:,.2f}"
    if ap >= 1:
        return f"{p:.2f}" if ap >= 10 else f"{p:.3f}"
    dec = min(12, max(4, -int(math.floor(math.log10(ap))) + 3))
    return f"{p:.{dec}f}"


TV_INDICES = {"^GSPC": "SP:SPX", "^NDX": "NASDAQ:NDX", "^DJI": "DJ:DJI", "^RUT": "TVC:RUT", "^IBEX": "BME:IBC",
              "^GDAXI": "XETR:DAX", "^STOXX50E": "TVC:SX5E", "^FCHI": "TVC:CAC40", "^FTSE": "TVC:UKX",
              "^N225": "TVC:NI225", "GC=F": "COMEX:GC1!", "SI=F": "COMEX:SI1!", "HG=F": "COMEX:HG1!",
              "CL=F": "NYMEX:CL1!", "NG=F": "NYMEX:NG1!", "ZC=F": "CBOT:ZC1!"}
TV_BOLSAS = {".MC": "BME", ".PA": "EURONEXT", ".AS": "EURONEXT", ".BR": "EURONEXT", ".LS": "EURONEXT",
             ".DE": "XETR", ".CO": "OMXCOP", ".ST": "OMXSTO", ".HE": "OMXHEX", ".L": "LSE", ".MI": "MIL",
             ".SW": "SIX", ".VI": "VIE"}


def simbolo_tradingview(ticker, info):
    """Convierte el simbolo de Yahoo/Binance al de TradingView (gratis, solo es un enlace)."""
    if info["fuente"] == "binance":
        return f"BINANCE:{ticker}"
    if ticker in TV_INDICES:
        return TV_INDICES[ticker]
    if ticker.endswith("-USD") or ticker.endswith("-EUR"):
        return f"BINANCE:{ticker.rsplit('-', 1)[0]}USDT"
    for suf, bolsa in TV_BOLSAS.items():
        if ticker.endswith(suf):
            return f"{bolsa}:{ticker[:-len(suf)].replace('-', '_')}"
    return ticker.replace("-", ".")   # acciones de EE. UU.: TradingView elige la bolsa principal (BRK-B -> BRK.B)


def enlace_grafico(ticker, info):
    """Enlace al grafico en TradingView: se abre con tu cuenta y tu diseño con las medias."""
    return "https://www.tradingview.com/chart/?symbol=" + quote(simbolo_tradingview(ticker, info), safe=":!")


TR_NAVEGAR = "https://app.traderepublic.com/browse/stock"
_cache_isin = {}


def isin_de(ticker, info):
    """ISIN para buscar el valor en Trade Republic. Solo acciones/ETF de Yahoo; si no se obtiene, None."""
    if info["fuente"] != "yahoo" or ticker.startswith("^") or "=F" in ticker or ticker.endswith(("-USD", "-EUR")):
        return None
    if ticker not in _cache_isin:
        try:
            v = str(yf.Ticker(ticker).isin or "").strip()
            _cache_isin[ticker] = v if len(v) == 12 and v[:2].isalpha() else None
        except Exception:
            _cache_isin[ticker] = None
    return _cache_isin[ticker]


def campo_enlaces(ticker, info):
    """Campo del embed con los accesos directos (TradingView + Trade Republic)."""
    tv = enlace_grafico(ticker, info)
    partes = [f"[📈 TradingView]({tv})"]
    isin = isin_de(ticker, info)
    if info["fuente"] == "binance" or ticker.endswith(("-USD", "-EUR")):
        partes.append(f"[🏦 Trade Republic]({TR_NAVEGAR}) (cripto: búscala por nombre)")
    elif isin:
        partes.append(f"[🏦 Trade Republic]({TR_NAVEGAR}) · ISIN `{isin}`")
    else:
        partes.append(f"[🏦 Trade Republic]({TR_NAVEGAR})")
    return {"name": "🔗 Abrir en", "value": " · ".join(partes), "inline": False}


def generar_grafico_png(df, nombre, ticker, niveles=None):
    try:
        df_plot = df.tail(100).copy()
        adds = [
            mpf.make_addplot(df_plot["EMA6"], color="#facc15", width=1.4),
            mpf.make_addplot(df_plot["EMA70"], color="#38bdf8", width=1.7),
            mpf.make_addplot(df_plot["EMA200"], color="#f43f5e", width=2.0),
        ]
        estilo = mpf.make_mpf_style(base_mpf_style="nightclouds", rc={"font.size": 8, "axes.labelsize": 8})
        extra = {}
        if niveles:
            extra["hlines"] = dict(hlines=list(niveles), colors=["#ef4444", "#22c55e"], linestyle="-.", linewidths=1.5, alpha=0.95)
        extra["vlines"] = dict(vlines=[df_plot.index[-1]], colors="#ffffff", alpha=0.12, linewidths=6)
        buf = io.BytesIO()
        mpf.plot(
            df_plot, type="candle", style=estilo, addplot=adds,
            title=f"\n{nombre} ({ticker}) - {TEMPORALIDAD} | SMA 6 (amarilla) / 70 (azul) / 200 (roja)",
            volume=bool(df_plot["Volume"].sum() > 0), figsize=(9, 5), closefig=True,
            ylabel="Precio", ylabel_lower="Volumen",
            savefig=dict(fname=buf, dpi=110, bbox_inches="tight"), **extra,
        )
        buf.seek(0)
        return buf
    except Exception as e:
        log(f"Error gráfico {ticker}: {e}")
        return None


def enviar_discord(canal, contenido="", embed=None, imagen_buf=None):
    """Devuelve True si Discord aceptó el mensaje."""
    url = webhook_de(canal)
    if not url:
        log(f"⚠️ No hay webhook para el canal {canal} ni GENERAL en claves.txt")
        return False
    payload = {"username": "Radar Trullás", "allowed_mentions": {"parse": []}}
    if contenido:
        payload["content"] = contenido[:1990]
        if ROL_CORTES and f"<@&{ROL_CORTES}>" in contenido:
            payload["allowed_mentions"] = {"parse": [], "roles": [ROL_CORTES]}
    if embed:
        if imagen_buf:
            embed["image"] = {"url": "attachment://grafico.png"}
        payload["embeds"] = [embed]
    for intento in range(4):
        try:
            if imagen_buf:
                imagen_buf.seek(0)
                files = {"files[0]": ("grafico.png", imagen_buf, "image/png")}
                r = requests.post(url, data={"payload_json": json.dumps(payload)}, files=files, timeout=25)
            else:
                r = requests.post(url, json=payload, timeout=15)
            if r.status_code == 429:
                try:
                    espera = float(r.json().get("retry_after", 2))
                except Exception:
                    espera = 2
                time.sleep(espera + 0.5)
                continue
            if r.status_code >= 400:
                log(f"Discord ({canal}) respondió {r.status_code}: {r.text[:200]}")
                return False
            time.sleep(1.2)
            return True
        except Exception as e:
            log(f"Error Discord ({canal}), intento {intento + 1}: {e}")
            time.sleep(3)
    return False


# ==============================================================================
# 10. TERMÓMETRO DE MIEDO Y CODICIA (CRIPTO)
# ==============================================================================
def revisar_sentimiento_mercado():
    try:
        r = requests.get("https://api.alternative.me/fng/?limit=1", timeout=10).json()
        valor = int(r["data"][0]["value"])
        clase = r["data"][0]["value_classification"]
    except Exception as e:
        log(f"Error termómetro: {e}")
        return
    zona = "miedo" if valor <= 25 else "codicia" if valor >= 75 else "normal"
    hoy = datetime.now().strftime("%Y-%m-%d")
    previo = estado["fng"]
    # Avisa al entrar en zona extrema y, mientras siga ahí, como mucho una vez al día
    if zona == "normal":
        estado["fng"] = {"zona": "normal"}
        return
    if previo.get("zona") == zona and previo.get("fecha") == hoy:
        return
    consejo = (
        "😱 **PÁNICO EXTREMO:** la gente vende por miedo. El miedo puede durar semanas "
        "y por sí solo no indica un cambio de tendencia."
        if zona == "miedo" else
        "🤑 **CODICIA EXTREMA:** euforia de compra. Cuidado con entrar tarde."
    )
    if enviar_discord("SENTIMIENTO", embed={
        "title": f"🌡️ Miedo y Codicia: {valor}/100 — {clase}",
        "description": consejo,
        "color": 0xEF4444 if zona == "miedo" else 0x22C55E,
        "footer": {"text": "Índice Crypto Fear & Greed (alternative.me) · informativo"},
    }):
        estado["fng"] = {"zona": zona, "fecha": hoy}


# ==============================================================================
# 11. ANÁLISIS IA (bancos + directivos + fundamentales + opiniones con fuente)
# ==============================================================================
def extraer_fuentes(res):
    out = []
    try:
        gm = res.candidates[0].grounding_metadata
        for ch in (gm.grounding_chunks or []):
            if ch.web and ch.web.uri:
                out.append((ch.web.title or "fuente", ch.web.uri))
    except Exception:
        pass
    return out[:3]


def _datos_fundamentales(ticker, precio):
    """Datos de Yahoo para acciones. Devuelve (texto, aviso_resultados)."""
    t = yf.Ticker(ticker)
    info = t.info or {}
    rec = str(info.get("recommendationKey") or "sin datos").upper()
    num = info.get("numberOfAnalystOpinions") or 0
    obj = info.get("targetMeanPrice")
    potencial = f"{(obj - precio) / precio * 100:+.1f}%" if (obj and precio > 0) else "N/A"
    obj_txt = fmt_precio(obj) if obj else "N/A"
    per = round(info["trailingPE"], 1) if info.get("trailingPE") else "N/A"
    crec = f"{info['revenueGrowth'] * 100:+.1f}%" if info.get("revenueGrowth") is not None else "N/A"
    corto = f"{info['shortPercentOfFloat'] * 100:.1f}%" if info.get("shortPercentOfFloat") else "N/A"

    bancos = "Sin cambios recientes de bancos (últimos 90 días)."
    try:
        ud = t.upgrades_downgrades
        if ud is not None and not ud.empty:
            ud = ud.sort_index(ascending=False)
            try:
                ud = ud[pd.to_datetime(ud.index) >= pd.Timestamp.now() - pd.Timedelta(days=90)]
            except Exception:
                pass
            notas = [f"- {r.get('Firm', 'Banco')}: {r.get('Action', '')} a '{r.get('ToGrade', '')}'"
                     for _, r in ud.head(3).iterrows()]
            if notas:
                bancos = "\n".join(notas)
    except Exception:
        pass

    directivos = "Sin compras recientes de directivos."
    try:
        ins = t.insider_transactions
        if ins is not None and not ins.empty and "Text" in ins.columns:
            compras = ins[ins["Text"].str.contains("Purchase", case=False, na=False)]
            if "Start Date" in compras.columns:
                compras = compras[pd.to_datetime(compras["Start Date"], errors="coerce")
                                  >= pd.Timestamp.now() - pd.Timedelta(days=90)]
            if not compras.empty:
                directivos = f"{len(compras)} compras de directivos en los últimos 90 días (dato SEC)."
    except Exception:
        pass

    aviso = ""
    try:
        cal = t.calendar
        if isinstance(cal, dict) and cal.get("Earnings Date"):
            f = cal["Earnings Date"][0]
            if isinstance(f, datetime):
                f = f.date()
            dias = (f - datetime.now().date()).days
            if 0 <= dias <= 7:
                aviso = f"⚠️ Presenta resultados en {dias} días ({f:%d/%m}). Las velas pueden saltar."
    except Exception:
        pass

    texto = (f"Consenso ({num} analistas): {rec} | Objetivo medio: {obj_txt} ({potencial}) | PER: {per} | "
             f"Crecimiento ingresos: {crec} | Posiciones en corto: {corto}.\n"
             f"BANCOS:\n{bancos}\nDIRECTIVOS: {directivos}\n{aviso}\n")
    return texto, aviso


def analizar_con_ia(s):
    """Devuelve (texto, fuentes)."""
    if not client_ia:
        return "*(Señal técnica confirmada — añade tu clave de Gemini en claves.txt para el análisis)*", []
    ticker, info, d = s["ticker"], s["info"], s["datos"]
    nombre = info["nombre"]
    motivo = TIPOS[s["tipo"]]["titulo"]
    aviso = ""
    try:
        extra = ""
        es_accion = info["fuente"] == "yahoo" and not ticker.startswith("^") and "=F" not in ticker \
            and not ticker.endswith("-USD")
        if es_accion:
            try:
                extra, aviso = _datos_fundamentales(ticker, d["precio"])
            except Exception as e:
                log(f"Sin fundamentales de {ticker}: {e}")
        datos = (f"Fecha de hoy: {datetime.now():%d/%m/%Y}. Tipo de activo: {info['grupo']}.\n"
                 f"DATOS TÉCNICOS ({TEMPORALIDAD}): precio {fmt_precio(d['precio'])} | volumen {d['vol_ratio']:.1f}x "
                 f"su media | RSI {d['rsi']:.0f} | distancia a la SMA 200: {d['dist_200']:+.1f}%.\n{extra}")

        if s["tipo"] == "BALLENA":
            datos += ("NOTA: la señal solo indica volumen inusual con vela alcista; no demuestra quién compra. "
                      "No afirmes compras institucionales ni acumulación; si propones una explicación, preséntala como hipótesis.\n")
        prompt_web = (
            f"Eres un analista independiente, escéptico y enemigo de los vendehúmos. "
            f"El activo {nombre} ({ticker}) acaba de dar esta señal técnica: '{motivo}'.\n{datos}\n"
            f"Busca en la web comentarios RECIENTES (últimas 4 semanas) de analistas, bancos de inversión, "
            f"gestores o inversores reconocidos sobre este activo, y noticias que expliquen el movimiento.\n"
            f"REGLAS ESTRICTAS: solo cita opiniones que hayas encontrado de verdad, indicando QUIÉN, DÓNDE y CUÁNDO. "
            f"Nunca inventes citas, cifras ni nombres. Si no hay opiniones verificables escribe 'Sin opiniones "
            f"verificables recientes'. Ignora hype de redes, foros de pumpeo y titulares sensacionalistas. "
            f"No des órdenes de compra o venta.\n"
            f"Responde en español, máximo 6 líneas, con este formato:\n"
            f"🗣️ Qué dicen (con nombres, fuente y fecha)\n⚖️ Argumento en contra\n"
            f"🧭 Riesgo: qué tendría que pasar para que la señal falle, y postura prudente "
            f"(cauta / neutral / favorable) con una razón."
        )
        prompt_sin_web = (
            f"Eres un analista independiente, escéptico y enemigo de los vendehúmos. "
            f"El activo {nombre} ({ticker}) acaba de dar esta señal técnica: '{motivo}'.\n{datos}\n"
            f"Usa SOLO estos datos, no inventes nada. Responde en español, máximo 4 líneas: qué dicen bancos, "
            f"directivos y fundamentales (si los hay), y el riesgo real de entrar hoy. No des órdenes de compra o venta."
        )

        fuentes = []
        try:
            cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
            res = client_ia.models.generate_content(model=MODELO_IA, contents=prompt_web, config=cfg)
            fuentes = extraer_fuentes(res)
        except Exception as e:
            log(f"Búsqueda web de Gemini no disponible ({ticker}): {e}")
            res = client_ia.models.generate_content(model=MODELO_IA, contents=prompt_sin_web)

        salida = (res.text or "").strip() or "*(Sin respuesta de la IA)*"
        if aviso:
            salida = f"{aviso}\n{salida}"
        return salida, fuentes
    except Exception as e:
        log(f"Error IA {ticker}: {e}")
        return (f"{aviso}\n" if aviso else "") + "*(Análisis no disponible en este instante)*", []


# ==============================================================================
# 11b. CANALES NUEVOS: COMPRAS, REBOTES, NOTICIAS e INFORMACION
# ==============================================================================
BUSQUEDA_WEB = _claves.get("BUSQUEDA_WEB", "SI").strip().upper() != "NO"   # BUSQUEDA_WEB=NO en claves.txt la desactiva
MAX_COMPRAS_POR_RONDA = 4
MAX_REBOTES_POR_RONDA = 4
PUNTOS_MINIMOS_COMPRA = 6           # de 7 criterios: solo salen en COMPRAS las señales realmente limpias
CAIDA_REBOTE_CRIPTO = 25.0          # % de caída desde el máximo de 30 días para vigilar un rebote
CAIDA_REBOTE_ACCION = 18.0
ENFRIAMIENTO_REBOTE_HORAS = 72
HORAS_NOTICIAS = (9, 15, 21)        # horas del día (hora de tu PC) a las que se publican noticias
INFO_VERSION = "3"                  # súbelo si cambias el texto de INFORMACION y quieres que se vuelva a publicar
AVISO_LEGAL = "Informativo · no es asesoramiento financiero. Decide tú y no arriesgues dinero que no puedas perder."

_web_pausada_hasta = 0.0
_ultimo_intento_noticias = 0.0


def llamar_ia(prompt, web=True):
    """Gemini con búsqueda web si se puede; si no, sin ella. Devuelve (texto, fuentes)."""
    global _web_pausada_hasta
    if not client_ia:
        return "", []
    if web and BUSQUEDA_WEB and time.time() >= _web_pausada_hasta:
        try:
            cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
            res = client_ia.models.generate_content(model=MODELO_IA, contents=prompt, config=cfg)
            return (res.text or "").strip(), extraer_fuentes(res)
        except Exception as e:
            log(f"Búsqueda web de Gemini no disponible: {str(e)[:160]}")
            txt = str(e)
            if "429" in txt or "RESOURCE_EXHAUSTED" in txt or "quota" in txt.lower():
                _web_pausada_hasta = time.time() + 1800   # 30 min sin insistir
    try:
        res = client_ia.models.generate_content(model=MODELO_IA, contents=prompt)
        return (res.text or "").strip(), []
    except Exception as e:
        log(f"Error IA: {str(e)[:200]}")
        return "", []


# ---------- Titulares reales (RSS gratuito) ----------
def _leer_rss(url, n):
    import xml.etree.ElementTree as ET
    out = []
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        for it in ET.fromstring(r.content).iter("item"):
            t = (it.findtext("title") or "").strip()
            l = (it.findtext("link") or "").strip()
            if t and l:
                out.append(dict(titulo=t, enlace=l, fuente=(it.findtext("source") or "").strip(),
                                fecha=(it.findtext("pubDate") or "").strip()))
            if len(out) >= n:
                break
    except Exception as e:
        log(f"No se pudieron leer titulares ({url[:60]}...): {str(e)[:120]}")
    return out


def titulares(consulta, n=5, dias=7):
    url = f"https://news.google.com/rss/search?q={quote(f'{consulta} when:{dias}d')}&hl=es&gl=ES&ceid=ES:es"
    return _leer_rss(url, n)


def _texto_titulares(lista):
    if not lista:
        return "(sin titulares disponibles)"
    return "\n".join(f"- {t['titulo']} ({t['fecha'][:16]})" for t in lista)


def _es_accion(ticker, info):
    return info["fuente"] == "yahoo" and not ticker.startswith("^") and "=F" not in ticker and not ticker.endswith("-USD")


# ---------- COMPRAS ----------
def criterios_compra(d, filtro_txt, hay_resultados):
    """Los 7 criterios que deben cumplirse para considerar una compra 'de verdad'."""
    return [
        ("Precio por encima de la SMA 200", d["precio"] > d["ema200"]),
        ("SMA 70 por encima de la SMA 200", d["ema70"] > d["ema200"]),
        ("No está estirado (a menos de un 15% de la SMA 200)", 0 <= d["dist_200"] <= 15),
        ("RSI sano (45-68): hay recorrido y no hay sobrecompra", 45 <= d["rsi"] <= 68),
        ("Volumen igual o superior a su media", math.isfinite(d["vol_ratio"]) and d["vol_ratio"] >= 1.0),
        ("Tendencia diaria confirmada (SMA 200 diaria)", filtro_txt.startswith("✅")),
        ("Sin resultados de la empresa en los próximos 7 días", not hay_resultados),
    ]


def procesar_compra(s, filtro_txt, niveles):
    """Si el corte alcista es realmente limpio, publica un análisis largo en COMPRAS. True si se envió."""
    ticker, info, d = s["ticker"], s["info"], s["datos"]
    previos = criterios_compra(d, filtro_txt, False)
    if sum(1 for _, ok in previos if ok) < PUNTOS_MINIMOS_COMPRA - 1:
        s["_compra"] = dict(enviada=False, motivo="criterios_compras", criterios=previos,
                            puntos=sum(1 for _, ok in previos if ok), parcial=True)
        return False   # ni con el último criterio llegaría: no merece el canal

    extra, aviso = "", ""
    if _es_accion(ticker, info):
        try:
            extra, aviso = _datos_fundamentales(ticker, d["precio"])
        except Exception as e:
            log(f"Sin fundamentales de {ticker} (compras): {e}")
    criterios = criterios_compra(d, filtro_txt, bool(aviso))
    puntos = sum(1 for _, ok in criterios if ok)
    if puntos < PUNTOS_MINIMOS_COMPRA:
        log(f"Compra descartada {ticker}: {puntos}/{len(criterios)} criterios")
        s["_compra"] = dict(enviada=False, motivo="criterios_compras", criterios=criterios, puntos=puntos)
        return False

    nombre = info["nombre"]
    stop, obj = niveles if niveles else (None, None)
    titulos = _texto_titulares(titulares(nombre, 6, 10))
    texto, fuentes = "", []
    if client_ia:
        prompt = (
            f"Eres un analista independiente, escéptico y enemigo de los vendehúmos. Redacta en español un análisis "
            f"EXTENSO y honesto sobre si tiene sentido comprar {nombre} ({ticker}) ahora, tras un corte alcista confirmado "
            f"de medias (SMA 6 cruza por encima de SMA 70) en velas de {TEMPORALIDAD}.\n"
            f"Fecha: {datetime.now():%d/%m/%Y}. Tipo de activo: {info['grupo']}.\n"
            f"DATOS TÉCNICOS: precio {fmt_precio(d['precio'])} | SMA6 {fmt_precio(d['ema6'])} | SMA70 {fmt_precio(d['ema70'])} | "
            f"SMA200 {fmt_precio(d['ema200'])} | distancia a SMA200 {d['dist_200']:+.1f}% | RSI {d['rsi']:.0f} | "
            f"volumen {d['vol_ratio']:.1f}x su media | ATR {fmt_precio(d['atr'])}.\n"
            f"NIVELES ORIENTATIVOS (por ATR): stop {fmt_precio(stop) if stop else 'N/A'}, objetivo {fmt_precio(obj) if obj else 'N/A'}.\n"
            f"CRITERIOS CUMPLIDOS: {puntos}/{len(criterios)}.\n{extra}\n"
            f"TITULARES RECIENTES (reales):\n{titulos}\n\n"
            f"Si puedes buscar en la web, busca opiniones RECIENTES (últimas 4 semanas) de analistas, bancos o inversores reconocidos.\n"
            f"REGLAS ESTRICTAS: solo cita opiniones o datos que tengas de verdad, con QUIÉN, DÓNDE y CUÁNDO. Nunca inventes citas, "
            f"cifras, fechas ni nombres. Si no hay opiniones verificables escribe 'Sin opiniones verificables recientes'. "
            f"Ignora hype de redes y titulares sensacionalistas. Nada de 'to the moon' ni promesas de ganancias.\n"
            f"Estructura (máximo 2800 caracteres):\n"
            f"📐 **Por qué las medias apoyan la compra** (explica con los números la posición de las SMA 6/70/200, la pendiente y qué significa)\n"
            f"🏦 **Qué dicen analistas y bancos** (nombres, fuente, fecha)\n"
            f"📰 **Contexto reciente** (solo lo que digan los titulares o fuentes reales)\n"
            f"⚖️ **Argumentos en contra y riesgos**\n"
            f"🎯 **Plan orientativo**: zona de entrada, stop, objetivo y qué invalidaría la señal\n"
            f"🧭 **Postura**: favorable / neutral / cauta, con una razón."
        )
        texto, fuentes = llamar_ia(prompt, web=True)
    if not texto:
        texto = "*(Análisis de IA no disponible en este momento; las medias y filtros de abajo sí están calculados.)*"

    lista = "\n".join(f"{'✅' if ok else '❌'} {t}" for t, ok in criterios)
    campos = [
        {"name": "💰 Precio", "value": f"`{fmt_precio(d['precio'])} {moneda(ticker, info)}`", "inline": True},
        {"name": "📊 RSI", "value": f"`{d['rsi']:.0f}`", "inline": True},
        {"name": "🔊 Volumen", "value": f"`{d['vol_ratio']:.1f}x`" if math.isfinite(d["vol_ratio"]) else "`sin dato`", "inline": True},
    ]
    if niveles:
        campos += [
            {"name": "🛑 Stop orientativo", "value": f"`{fmt_precio(stop)}` ({(stop - d['precio']) / d['precio'] * 100:+.1f}%)", "inline": True},
            {"name": "🎯 Objetivo orientativo", "value": f"`{fmt_precio(obj)}` ({(obj - d['precio']) / d['precio'] * 100:+.1f}%)", "inline": True},
            {"name": "⚖️ Riesgo/beneficio", "value": f"`1 : {OBJETIVO_ATR / STOP_ATR:.1f}`", "inline": True},
        ]
    campos.append({"name": f"✔️ Checklist de medias y filtros ({puntos}/{len(criterios)})", "value": lista[:1020], "inline": False})
    try:
        campos.append(campo_enlaces(ticker, info))
    except Exception:
        pass
    if fuentes:
        campos.append({"name": "🔗 Fuentes", "value": "\n".join(f"[{t_[:45]}]({u_})" for t_, u_ in fuentes)[:1020], "inline": False})

    embed = {
        "title": f"🛒 COMPRA A CONSIDERAR: {nombre} ({ticker})"[:250],
        "url": enlace_grafico(ticker, info),
        "description": texto[:3900],
        "color": 0x16A34A,
        "fields": campos,
        "footer": {"text": AVISO_LEGAL},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    imagen = generar_grafico_png(s["df"], nombre, ticker, niveles)
    if enviar_discord("COMPRAS", embed=embed, imagen_buf=imagen):
        contar("COMPRAS")
        log(f"Compra publicada: {ticker} ({puntos}/{len(criterios)})")
        s["_compra"] = dict(enviada=True, criterios=criterios, puntos=puntos)
        return True
    s["_compra"] = dict(enviada=False, motivo="envio_fallido", criterios=criterios, puntos=puntos)
    return False


# ---------- REBOTES ----------
def detectar_rebote(ticker, info, df):
    """Caída fuerte en 30 días + primeras señales de giro. Devuelve datos o None."""
    ventana = df[df.index >= df.index[-1] - pd.Timedelta(days=30)]
    if len(ventana) < 20 or len(df) < 30:
        return None
    u = df.iloc[-1]
    precio, maximo = _f(u["Close"]), _f(ventana["High"].max())
    if not (precio > 0 and maximo > 0):
        return None
    es_cripto = info["fuente"] == "binance" or ticker.endswith("-USD")
    umbral = CAIDA_REBOTE_CRIPTO if es_cripto else CAIDA_REBOTE_ACCION
    caida = (maximo - precio) / maximo * 100
    if caida < umbral:
        return None
    ultimas = df.tail(12)
    rsi_min = _f(ultimas["RSI"].min(), 50.0)
    rsi = _f(u["RSI"], 50.0)
    minimo = _f(ultimas["Low"].min())
    if not (minimo > 0):
        return None
    rebote_min = (precio - minimo) / minimo * 100
    sobreventa = rsi_min <= 32
    giro = rsi >= rsi_min + 4 and _f(u["Close"]) > _f(u["Open"]) and precio > _f(u["EMA6"]) and 1.5 <= rebote_min <= 15
    if not (sobreventa and giro):
        return None
    return dict(precio=precio, maximo=maximo, minimo=minimo, caida=caida, rsi=rsi, rsi_min=rsi_min,
                rebote_min=rebote_min, ema6=_f(u["EMA6"]), ema70=_f(u["EMA70"]), ema200=_f(u["EMA200"]),
                vol_ratio=_f(u["VOL_RATIO"]), atr=_f(u["ATR"], precio * 0.03), es_cripto=es_cripto)


def procesar_rebotes(rebotes):
    rebotes.sort(key=lambda r: -r["datos"]["caida"])
    enviados = 0
    for r in rebotes:
        ticker, info, d = r["ticker"], r["info"], r["datos"]
        if enviados >= MAX_REBOTES_POR_RONDA:
            ultima_evaluada.pop(ticker, None)   # se reintenta en la próxima ronda
            continue
        try:
            nombre = info["nombre"]
            extra = ""
            if _es_accion(ticker, info):
                try:
                    extra, _ = _datos_fundamentales(ticker, d["precio"])
                except Exception:
                    pass
            titulos = _texto_titulares(titulares(nombre, 8, 14))
            texto, fuentes = "", []
            if client_ia:
                prompt = (
                    f"Eres un analista independiente, escéptico y enemigo de los vendehúmos. Fecha: {datetime.now():%d/%m/%Y}.\n"
                    f"{nombre} ({ticker}, {info['grupo']}) ha caído un {d['caida']:.0f}% desde su máximo de 30 días "
                    f"({fmt_precio(d['maximo'])} → {fmt_precio(d['precio'])}) y ahora muestra señales técnicas de posible rebote: "
                    f"RSI llegó a {d['rsi_min']:.0f} (sobreventa) y ahora está en {d['rsi']:.0f}, última vela alcista, el precio "
                    f"recupera la SMA 6 y ha subido un {d['rebote_min']:.1f}% desde el mínimo reciente ({fmt_precio(d['minimo'])}). "
                    f"SMA70 {fmt_precio(d['ema70'])}, SMA200 {fmt_precio(d['ema200'])}.\n{extra}\n"
                    f"TITULARES RECIENTES (reales):\n{titulos}\n\n"
                    f"Si puedes buscar en la web, busca de las últimas 2 semanas: por qué ha caído, qué eventos próximos pueden "
                    f"mover el precio (reuniones de bancos centrales, decisiones regulatorias, resultados, ETFs, desbloqueos de "
                    f"tokens, actualizaciones del proyecto) y qué dicen analistas reconocidos sobre un posible rebote.\n"
                    f"REGLAS ESTRICTAS: solo hechos y opiniones que tengas de verdad, con fuente y fecha. Nunca inventes fechas de "
                    f"reuniones ni eventos: si no están verificados, escribe 'Sin fecha verificada'. Nada de hype ni promesas. "
                    f"Una caída fuerte NO implica rebote: explica el riesgo de 'cuchillo cayendo'.\n"
                    f"Estructura (máximo 2500 caracteres):\n"
                    f"📉 **Qué ha pasado** (causa de la caída)\n🔄 **Por qué podría rebotar**\n"
                    f"📅 **Próximos catalizadores** (con fecha y fuente)\n⚠️ **Por qué podría NO rebotar**\n"
                    f"🧭 **Observación**: 'posible compra' / 'esperar confirmación' / 'mejor no entrar', con el nivel que "
                    f"confirmaría el rebote y el que lo invalidaría."
                )
                texto, fuentes = llamar_ia(prompt, web=True)
            if not texto:
                texto = "*(Análisis de IA no disponible ahora; el aviso técnico de abajo sí es real.)*"
            campos = [
                {"name": "💰 Precio", "value": f"`{fmt_precio(d['precio'])} {moneda(ticker, info)}`", "inline": True},
                {"name": "📉 Caída 30 días", "value": f"`-{d['caida']:.0f}%`", "inline": True},
                {"name": "↗️ Desde el mínimo", "value": f"`+{d['rebote_min']:.1f}%`", "inline": True},
                {"name": "📊 RSI (mín → ahora)", "value": f"`{d['rsi_min']:.0f} → {d['rsi']:.0f}`", "inline": True},
                {"name": "🔊 Volumen", "value": f"`{d['vol_ratio']:.1f}x`" if math.isfinite(d["vol_ratio"]) else "`sin dato`", "inline": True},
                {"name": "〰️ Medias (SMA)",
                 "value": f"6: `{fmt_precio(d['ema6'])}` · 70: `{fmt_precio(d['ema70'])}` · 200: `{fmt_precio(d['ema200'])}`",
                 "inline": False},
            ]
            try:
                campos.append(campo_enlaces(ticker, info))
            except Exception:
                pass
            if fuentes:
                campos.append({"name": "🔗 Fuentes", "value": "\n".join(f"[{t_[:45]}]({u_})" for t_, u_ in fuentes)[:1020], "inline": False})
            embed = {
                "title": f"🔄 POSIBLE REBOTE: {nombre} ({ticker})"[:250],
                "url": enlace_grafico(ticker, info),
                "description": texto[:3900],
                "color": 0xA855F7,
                "fields": campos,
                "footer": {"text": AVISO_LEGAL + " Un rebote técnico puede fallar."},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            imagen = generar_grafico_png(r["df"], nombre, ticker, None)
            if enviar_discord("REBOTES", embed=embed, imagen_buf=imagen):
                estado["vistas"][r["clave"]] = time.time()
                estado["ultimo"][f"{ticker}|REBOTE"] = time.time()
                contar("REBOTES")
                enviados += 1
                log(f"Rebote publicado: {ticker} (caída {d['caida']:.0f}%)")
                seg_rebote(ticker, info, d, r["df"], "enviada")
                academy_nota("REBOTE", ticker, info, d, None, "", texto)
            else:
                ultima_evaluada.pop(ticker, None)
            guardar_estado()
        except Exception as e:
            log(f"Error en rebote {ticker}: {e}")
            ultima_evaluada.pop(ticker, None)


# ---------- NOTICIAS ----------
FEEDS_NOTICIAS = [
    ("Yahoo Finance", "https://finance.yahoo.com/news/rssindex"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
]
CONSULTAS_NOTICIAS = ["Bitcoin", "Ethereum", "S&P 500", "Nasdaq", "IBEX 35", "Reserva Federal tipos de interés",
                      "BCE tipos de interés", "precio del oro", "petróleo Brent", "Nvidia", "Apple", "Tesla",
                      "Microsoft", "Santander", "Inditex"]


def _reunir_noticias():
    vistos, out = set(), []
    for nombre, url in FEEDS_NOTICIAS:
        for t in _leer_rss(url, 8):
            t["fuente"] = t["fuente"] or nombre
            if t["titulo"] not in vistos:
                vistos.add(t["titulo"])
                out.append(t)
    for q in CONSULTAS_NOTICIAS:
        for t in titulares(q, 3, 1):
            if t["titulo"] not in vistos:
                vistos.add(t["titulo"])
                out.append(t)
    return out[:60]


def _extraer_json(texto):
    ini, fin = texto.find("["), texto.rfind("]")
    if ini < 0 or fin <= ini:
        return []
    try:
        return json.loads(texto[ini:fin + 1])
    except Exception:
        return []


def revisar_noticias():
    global _ultimo_intento_noticias
    ahora = datetime.now()
    if ahora.hour not in HORAS_NOTICIAS:
        return
    marca = f"{ahora:%Y-%m-%d}-{ahora.hour}"
    if estado.get("noticias") == marca or time.time() - _ultimo_intento_noticias < 1200:
        return
    _ultimo_intento_noticias = time.time()
    lista = _reunir_noticias()
    if not lista:
        log("Noticias: no se pudo leer ningún titular ahora; se reintenta luego")
        return
    elegidas = []
    if client_ia:
        numeradas = "\n".join(f"{i}. {t['titulo']} [{t['fuente']}]" for i, t in enumerate(lista))
        prompt = (
            f"Eres editor de un boletín financiero serio. De esta lista de titulares REALES elige entre 5 y 8 de los más "
            f"importantes para un inversor sobre mercados FAMOSOS y grandes (Bitcoin, Ethereum, grandes índices, bancos "
            f"centrales, materias primas, grandes empresas). Descarta lo irrelevante, repetido, sensacionalista o de "
            f"proyectos desconocidos.\n{numeradas}\n\n"
            f"Responde SOLO con una lista JSON, sin texto extra: "
            f'[{{"n": numero_del_titular, "mercado": "Bitcoin", "resumen": "1-2 frases en español, solo con lo que dice el '
            f'titular, sin inventar nada ni dar opinión", "impacto": "alcista|bajista|neutral|incierto"}}]'
        )
        texto, _ = llamar_ia(prompt, web=False)
        for it in _extraer_json(texto):
            try:
                n = int(it["n"])
                if 0 <= n < len(lista):
                    elegidas.append((lista[n], str(it.get("mercado", ""))[:40], str(it.get("resumen", ""))[:400],
                                     str(it.get("impacto", "")).lower()))
            except Exception:
                continue
    campos = []
    emoji = {"alcista": "🟢", "bajista": "🔴", "neutral": "⚪", "incierto": "🟡"}
    if elegidas:
        for t, mercado, resumen, impacto in elegidas[:8]:
            campos.append({"name": f"{emoji.get(impacto, '📰')} {mercado or 'Mercado'} — {t['fuente'] or 'fuente'}"[:250],
                           "value": f"{resumen}\n[Leer la noticia]({t['enlace']})"[:1020], "inline": False})
        desc = "Resumen de lo más relevante en mercados famosos. Solo titulares reales con enlace a la fuente."
    else:
        for t in lista[:8]:
            campos.append({"name": f"📰 {t['fuente'] or 'fuente'}"[:250],
                           "value": f"{t['titulo']}\n[Leer la noticia]({t['enlace']})"[:1020], "inline": False})
        desc = "Titulares recientes (sin resumen de IA en esta ocasión)."
    if enviar_discord("NOTICIAS", embed={
        "title": f"🗞️ Noticias de mercado · {ahora:%d/%m %H:%M}",
        "description": desc,
        "color": 0x3B82F6,
        "fields": campos,
        "footer": {"text": "Fuentes: Google News, Yahoo Finance, Cointelegraph · " + AVISO_LEGAL[:60]},
    }):
        estado["noticias"] = marca
        contar("NOTICIAS")
        guardar_estado()
        log("Noticias publicadas")


# ---------- INFORMACION ----------
def enviar_info_canales():
    if estado.get("info_version") == INFO_VERSION:
        return
    if not _es_webhook(WEBHOOKS.get("INFORMACION", "")):
        return   # solo se publica si existe el canal INFORMACION (no se mezcla con GENERAL)
    campos = [
        {"name": "🟢 #alcistas / 🔴 #bajistas", "value": "Cortes de la SMA 6 sobre la SMA 70 con la tendencia a favor (método Trullás). Cada aviso trae gráfico, stop/objetivo por ATR y análisis.", "inline": False},
        {"name": "🛒 #compras", "value": "Solo los cortes alcistas más limpios: cumplen al menos 6 de 7 criterios (precio y SMA70 sobre SMA200, no estirado, RSI sano, volumen, tendencia diaria, sin resultados cerca). Análisis largo con riesgos incluidos. No es una orden: es una idea para estudiar.", "inline": False},
        {"name": "🔄 #rebotes", "value": "Activos que han caído mucho en 30 días (cripto ≥25%, acciones ≥18%) y empiezan a girar. Explica por qué podría rebotar, qué catalizadores hay y por qué podría fallar.", "inline": False},
        {"name": "🗞️ #noticias", "value": "Tres veces al día, las noticias de mercados famosos (Bitcoin, Ethereum, índices, bancos centrales, grandes empresas) con enlace a la fuente.", "inline": False},
        {"name": "🟡 #preavisos · 🔊 volumen inusual · 🌡️ #sentimiento · 📋 #estado", "value": "Medias a punto de cortar, volumen muy superior al habitual con vela alcista (no indica quién compra ni por qué), índice de miedo y codicia, y salud del bot.", "inline": False},
        {"name": "📊 Seguimiento", "value": "El radar anota cada señal (también las que no envía) y mide qué ocurre después: rentabilidad a 1, 3, 6, 12 y 24 velas, recorrido máximo y si toca antes el stop o el objetivo. Cada domingo publica un informe con los resultados y el número de casos. Es un registro de lo ocurrido, no una promesa.", "inline": False},
        {"name": "🔗 Enlaces", "value": "Cada aviso abre el gráfico en TradingView y trae el acceso a Trade Republic.", "inline": False},
        {"name": "⚠️ Importante", "value": "Nada de esto es asesoramiento financiero ni garantiza ganancias. Las señales fallan. Usa siempre stop y no arriesgues dinero que no puedas perder.", "inline": False},
    ]
    if enviar_discord("INFORMACION", embed={
        "title": "ℹ️ Cómo funciona el Radar Trullás",
        "description": "Guía rápida de cada canal.",
        "color": 0x94A3B8,
        "fields": campos,
    }):
        estado["info_version"] = INFO_VERSION
        guardar_estado()


# ==============================================================================
# 11c. SEGUIMIENTO DE SEÑALES (seguimiento.py): solo observa y registra, nunca cambia un aviso
# ==============================================================================
SEG = None
MAX_CONSULTAS_EXTRA_SEGUIMIENTO = 10    # activos que ya no están en la lista pero tienen señales por medir


def _params_seguimiento():
    """Ajustes del bot en el momento de la señal (para no mezclar resultados de configuraciones distintas)."""
    return {"temporalidad": TEMPORALIDAD, "ema": [6, 70, 200], "tipo_media": "SMA", "mult_volumen": MULTIPLICADOR_VOLUMEN,
            "umbral_proximidad": UMBRAL_PROXIMIDAD, "stop_atr": STOP_ATR, "objetivo_atr": OBJETIVO_ATR,
            "filtro_diario": FILTRO_DIARIO_1D, "puntos_min_compra": PUNTOS_MINIMOS_COMPRA,
            "velas_minimas": VELAS_MINIMAS}


def _zona_seg(ticker, info):
    return "UTC" if info.get("fuente") == "binance" else zona_horaria(ticker)


def iniciar_seguimiento():
    global SEG
    if _seg is None:
        log(f"ℹ️ Seguimiento de señales desactivado (no se pudo cargar seguimiento.py: {_e_seg})")
        return
    try:
        SEG = _seg.Seguimiento(RUTA_DATOS, log=log, version_bot=VERSION_BOT)
        log(f"Seguimiento de señales activo: {len(SEG._senales)} señales guardadas")
    except Exception as e:
        SEG = None
        log(f"⚠️ Seguimiento de señales desactivado: {e}")


def seg_senal(ticker, info, tipo, datos, df, estado="enviada", motivo=None, filtro=None, niveles=None):
    """niveles = (stop, objetivo) SOLO si se publicaron en el aviso de Discord; si no, se guardan los teóricos."""
    if SEG is None:
        return
    try:
        SEG.registrar_senal(tipo, ticker, info, datos, df, estado, motivo, filtro, niveles,
                            _params_seguimiento(), _zona_seg(ticker, info))
    except Exception as e:
        log(f"Seguimiento: no se pudo anotar {tipo} de {ticker}: {e}")


def seg_rebote(ticker, info, datos, df, estado="enviada", motivo=None):
    if SEG is None:
        return
    try:
        SEG.registrar_rebote(ticker, info, datos, df, estado, motivo, _params_seguimiento(), _zona_seg(ticker, info))
    except Exception as e:
        log(f"Seguimiento: no se pudo anotar el rebote de {ticker}: {e}")


def seg_compra(s, filtro=None, niveles=None):
    """Anota la evaluación de COMPRAS de un corte alcista (procesar_compra deja el resultado en s['_compra']).
    niveles = (stop, objetivo) que salieron en el mensaje de COMPRAS (solo si se envió)."""
    c = s.get("_compra")
    if SEG is None or not c:
        return
    try:
        SEG.registrar_compra(s, "enviada" if c["enviada"] else "sombra", None if c["enviada"] else c.get("motivo"),
                             c["criterios"], c["puntos"], _params_seguimiento(), filtro,
                             _zona_seg(s["ticker"], s["info"]), criterio7_sin_comprobar=bool(c.get("parcial")),
                             niveles=niveles if c["enviada"] else None)
    except Exception as e:
        log(f"Seguimiento: no se pudo anotar la compra de {s.get('ticker')}: {e}")


def seg_compra_limite(s, filtro_txt, filtro=None):
    """Corte alcista enviado cuyo análisis de COMPRAS no se hizo por el límite de compras por ronda."""
    if SEG is None:
        return
    try:
        crit = criterios_compra(s["datos"], filtro_txt, False)
        s["_compra"] = dict(enviada=False, motivo="limite_por_ronda", criterios=crit,
                            puntos=sum(1 for _, ok in crit if ok), parcial=True)
        seg_compra(s, filtro)
    except Exception as e:
        log(f"Seguimiento: no se pudo anotar la compra (límite) de {s.get('ticker')}: {e}")


def seguimiento_ronda(universo):
    """Mide lo ocurrido tras las señales pendientes con las velas cerradas que ya tiene el bot."""
    if SEG is None:
        return
    extras = [0]

    def proveedor(ticker, fuente):
        if ticker in universo:
            return velas_cerradas(ticker, universo[ticker])
        if extras[0] >= MAX_CONSULTAS_EXTRA_SEGUIMIENTO:
            return None
        extras[0] += 1      # el activo salió de la lista: se pide su historial solo para medir sus señales
        raw = velas_binance(ticker, TEMPORALIDAD, 1000) if fuente == "binance" \
            else _descargar_yahoo([ticker], PERIODO_LARGO).get(ticker)
        if raw is None or raw.empty:
            return None
        previo = cache_velas.get(ticker)
        cache_velas[ticker] = raw
        try:
            return velas_cerradas(ticker, {"fuente": fuente})
        finally:
            if previo is None:
                cache_velas.pop(ticker, None)
            else:
                cache_velas[ticker] = previo

    try:
        n = SEG.evaluar_pendientes(proveedor, min_edad_min=MINUTOS_TF)
        if n:
            log(f"Seguimiento: {n} hechos nuevos medidos")
    except Exception as e:
        log(f"Seguimiento: error al medir señales: {e}")


def _aviso_actions(titulo, mensaje):
    """En GitHub Actions, una línea '::warning' se muestra como advertencia amarilla en la página de la ejecución."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title={titulo}::{mensaje}", flush=True)


def _enviar_informe(canal, embed):
    """Envía una parte del informe SIN reintentos ciegos (para no duplicarla).
    True = Discord la aceptó · False = Discord la rechazó (seguro que no llegó) · None = no hay confirmación
    (timeout, corte de red o error 5xx): puede haber llegado, así que no se reenvía sola."""
    url = webhook_de(canal)
    if not url:
        log(f"Informe semanal: no hay webhook para {canal} ni GENERAL")
        return False
    payload = {"username": "Radar Trullás", "allowed_mentions": {"parse": []}, "embeds": [embed]}
    for _ in range(3):
        try:
            r = requests.post(url, json=payload, timeout=20)
        except Exception as e:      # no se escribe el texto del error: puede incluir la URL del webhook
            log(f"Informe semanal: sin confirmación de Discord ({type(e).__name__}); no se reenvía automáticamente")
            return None
        if r.status_code == 429:
            try:
                espera = float(r.json().get("retry_after", 2))
            except Exception:
                espera = 2
            time.sleep(min(espera, 30) + 0.5)
            continue
        if r.status_code < 300:
            time.sleep(1.2)
            return True
        if r.status_code >= 500:
            log(f"Informe semanal: Discord respondió {r.status_code}; no se sabe si llegó, no se reenvía automáticamente")
            return None
        log(f"Informe semanal: Discord lo rechazó ({r.status_code})")
        return False
    log("Informe semanal: Discord limita los envíos (429); se reintentará en la próxima ronda")
    return False


def informe_semanal():
    """Una vez por semana (domingo desde las 20:00, hora de Madrid)."""
    if SEG is None:
        return
    try:
        canal = "SEGUIMIENTO" if _es_webhook(WEBHOOKS.get("SEGUIMIENTO", "")) else "ESTADO"
        hecha = SEG.informe_semanal_si_toca(lambda emb: _enviar_informe(canal, emb),
                                            semana_hecha=estado.get("informe_semana"),
                                            memoria=estado.setdefault("informe_progreso", {}), guardar=guardar_estado)
        res = getattr(SEG, "estado_informe", None) or {}
        if res.get("inciertas") or res.get("agotadas"):
            msg = (f"Informe semanal {res.get('semana')}: partes sin confirmar {res.get('inciertas')} y abandonadas "
                   f"{res.get('agotadas')}. No se reenvían solas (podrían duplicarse)")
            log("⚠️ " + msg)
            _aviso_actions("Informe semanal", msg)
        if hecha and estado.get("informe_semana") != hecha:
            estado["informe_semana"] = hecha
            guardar_estado()
            log(f"Informe semanal de seguimiento terminado ({hecha})")
    except Exception as e:
        log(f"Seguimiento: error en el informe semanal: {e}")


# ==============================================================================
# 11d. RADAR ACADEMY (academy.py): módulo educativo INDEPENDIENTE. Solo lee lo que ya se ha enviado; nunca cambia un aviso
# ==============================================================================
ACAD = None
_e_acad = None
try:
    import academy as _academy         # opcional: si falta o falla, el radar funciona igual que antes
except Exception as _e:
    _academy, _e_acad = None, _e


class _VistaDelBot:
    """Deja que Academy lea las constantes y funciones de este módulo (para comprobar sus fichas contra el código real)."""
    def __getattr__(self, nombre):
        try:
            return globals()[nombre]
        except KeyError:
            raise AttributeError(nombre)

    def __dir__(self):
        return list(globals())


def _academy_activa():
    """Solo funciona con webhook PROPIO de ACADEMY (nunca usa GENERAL ni otro canal) y con clave de Gemini."""
    return bool(client_ia) and _es_webhook(WEBHOOKS.get("ACADEMY", ""))


def _generar_academy(prompt):
    texto, _ = llamar_ia(prompt, web=False)
    return texto


def _enviar_academy(embed):
    if not _es_webhook(WEBHOOKS.get("ACADEMY", "")):
        return False
    return _enviar_informe("ACADEMY", embed)


def iniciar_academy():
    global ACAD
    if _academy is None:
        log(f"ℹ️ RADAR ACADEMY no disponible ({type(_e_acad).__name__}); el radar funciona igual")
        return
    try:
        ACAD = _academy.Academy(_VistaDelBot(), _generar_academy, _enviar_academy, estado, guardar_estado,
                                os.path.join(RUTA_DATOS, "academia"), log=log, activa=_academy_activa)
        if not _academy_activa():
            log("ℹ️ RADAR ACADEMY desactivada (falta ACADEMY=<webhook> en CLAVES o la clave de Gemini)")
    except Exception as e:
        ACAD = None
        log(f"RADAR ACADEMY no se pudo iniciar: {type(e).__name__}")


def academy_nota(tipo, ticker, info, d, niveles=None, filtro_txt="", texto=None, puntos_compra=None):
    """Apunta que se envió un aviso real (no llama a la IA ni envía nada). Un fallo aquí nunca afecta al radar."""
    if ACAD is None:
        return
    try:
        ACAD.registrar_alerta(tipo, ticker, info.get("nombre", ticker), d, niveles, filtro_txt, texto, puntos_compra)
    except Exception as e:
        log(f"Academy: no se pudo anotar el aviso de {ticker}: {type(e).__name__}")


def academy_nota_compra(s, filtro_txt, niveles):
    if ACAD is None:
        return
    try:
        c = s.get("_compra")
        if c and c.get("enviada"):
            academy_nota("COMPRA", s["ticker"], s["info"], s["datos"], niveles, filtro_txt, None, (c["puntos"], len(c["criterios"])))
    except Exception as e:
        log(f"Academy: no se pudo anotar la compra: {type(e).__name__}")


def academy_ronda():
    """Una revisión de RADAR ACADEMY (como mucho una por hora; solo llama a la IA si hay algo nuevo que explicar)."""
    if ACAD is None:
        return
    try:
        ACAD.ronda()
    except Exception as e:
        log(f"Academy: error en la revisión: {type(e).__name__}")


# ==============================================================================
# 12. MOTOR DE ESCANEO
# ==============================================================================
def escanear(universo, completo):
    recibidos, total_yahoo = actualizar_datos(universo, completo)
    if total_yahoo and recibidos == 0:
        log("⚠️ Yahoo no ha devuelto datos en esta ronda (posible bloqueo temporal)")
        if time.time() - estado.get("aviso_datos", 0) > 6 * 3600:
            enviar_discord("ESTADO", embed={
                "title": "⚠️ Yahoo Finance no responde",
                "description": "Esta ronda no llegaron datos de bolsa. Suele ser un bloqueo temporal; "
                               "si dura horas, actualiza yfinance (iniciar.bat lo hace al arrancar).",
                "color": 0xF97316})
            estado["aviso_datos"] = time.time()

    senales = []
    rebotes = []
    sin_datos = 0
    for ticker, info in universo.items():
        try:
            df = velas_cerradas(ticker, info)
            if df is None or len(df) < VELAS_MINIMAS:
                sin_datos += 1
                continue
            vela = df.index[-1]
            if ultima_evaluada.get(ticker) == vela:
                continue  # ya analizada: hasta que cierre otra vela no hay nada nuevo
            ultima_evaluada[ticker] = vela

            df = calcular_indicadores(df)
            try:
                rb = detectar_rebote(ticker, info, df)
                if rb:
                    clave_rb = f"{ticker}|REBOTE|{vela.isoformat()}"
                    ult_rb = estado["ultimo"].get(f"{ticker}|REBOTE")
                    if clave_rb not in estado["vistas"] and not (ult_rb and time.time() - ult_rb < ENFRIAMIENTO_REBOTE_HORAS * 3600):
                        rebotes.append(dict(ticker=ticker, info=info, datos=rb, df=df, clave=clave_rb))
                    elif clave_rb not in estado["vistas"]:
                        seg_rebote(ticker, info, rb, df, "sombra", "cooldown")
            except Exception as e:
                log(f"Error buscando rebote en {ticker}: {e}")
            tipo, datos = detectar_senal(df)
            if not tipo:
                continue
            cfg = TIPOS[tipo]
            clave = f"{ticker}|{tipo}|{vela.isoformat()}"
            if clave in estado["vistas"]:
                continue
            ult = estado["ultimo"].get(f"{ticker}|{tipo}")
            if cfg["enfriamiento_h"] and ult and (time.time() - ult) < cfg["enfriamiento_h"] * 3600:
                estado["vistas"][clave] = time.time()
                seg_senal(ticker, info, tipo, datos, df, "sombra", "cooldown")
                continue
            senales.append(dict(ticker=ticker, info=info, tipo=tipo, datos=datos, df=df, clave=clave))
        except Exception as e:
            log(f"Error procesando {ticker}: {e}")

    if sin_datos:
        log(f"({sin_datos} activos sin velas suficientes en esta ronda)")
    if senales:
        procesar_senales(senales)
    if rebotes:
        procesar_rebotes(rebotes)


def procesar_senales(senales):
    # Primero cortes, luego volumen, luego pre-avisos; dentro de cada tipo, más volumen primero
    senales.sort(key=lambda s: (TIPOS[s["tipo"]]["prioridad"], -_f(s["datos"]["vol_ratio"], 0)))
    ia_usadas = 0
    compras_enviadas = 0
    for s in senales:
        ticker, info, tipo, d = s["ticker"], s["info"], s["tipo"], s["datos"]
        cfg = TIPOS[tipo]
        try:
            filtro_txt = ""
            filtro_seg = {"estado": "no_aplica"}
            if FILTRO_DIARIO_1D and MINUTOS_TF < 1440:
                td = tendencia_diaria(ticker, info)
                if td:
                    precio_d, ema_d = td
                    ok = precio_d > ema_d if cfg["direccion"] == "UP" else precio_d < ema_d
                    filtro_seg = {"estado": "ok" if ok else "rechazada", "precio_diario": precio_d, "ema200_diaria": ema_d}
                    if not ok:
                        estado["vistas"][s["clave"]] = time.time()
                        seg_senal(ticker, info, tipo, d, s["df"], "sombra", "filtro_diario", filtro_seg)
                        continue
                    lado = "encima" if cfg["direccion"] == "UP" else "debajo"
                    filtro_txt = f"✅ Precio por {lado} de la SMA 200 diaria ({fmt_precio(ema_d)})"
                else:
                    filtro_txt = "⚪ Sin historial diario suficiente para confirmar"
                    filtro_seg = {"estado": "sin_datos"}

            if cfg["ia"] and ia_usadas < MAX_IA_POR_RONDA:
                texto_ia, fuentes = analizar_con_ia(s)
                ia_usadas += 1
            elif cfg["ia"]:
                texto_ia, fuentes = "*(Límite de análisis IA por ronda alcanzado)*", []
            else:
                texto_ia, fuentes = None, []

            precio, atr = d["precio"], d["atr"]
            niveles = None
            if cfg["niveles"]:
                signo = 1 if cfg["direccion"] == "UP" else -1
                stop = precio - signo * STOP_ATR * atr
                objetivo = precio + signo * OBJETIVO_ATR * atr
                niveles = (stop, objetivo)

            imagen = generar_grafico_png(s["df"], info["nombre"], ticker, niveles)
            embed = construir_embed(s, filtro_txt, texto_ia, fuentes, niveles)
            mencion = ""
            if ROL_CORTES and s["tipo"] in ("CORTE_UP", "CORTE_DOWN"):
                flecha = "🟢 ALCISTA" if s["tipo"] == "CORTE_UP" else "🔴 BAJISTA"
                mencion = f"<@&{ROL_CORTES}> Corte {flecha} confirmado en **{info['nombre']}**"
            if enviar_discord(cfg["canal"], contenido=mencion, embed=embed, imagen_buf=imagen):
                estado["vistas"][s["clave"]] = time.time()
                estado["ultimo"][f"{ticker}|{tipo}"] = time.time()
                contar(cfg["canal"])
                log(f"Aviso enviado: {tipo} {ticker}")
                seg_senal(ticker, info, tipo, d, s["df"], "enviada", None, filtro_seg, niveles)
                academy_nota(tipo, ticker, info, d, niveles, filtro_txt, texto_ia)
                if tipo == "CORTE_UP" and compras_enviadas < MAX_COMPRAS_POR_RONDA:
                    try:
                        if procesar_compra(s, filtro_txt, niveles):
                            compras_enviadas += 1
                    except Exception as e:
                        log(f"Error en compra {ticker}: {e}")
                    seg_compra(s, filtro_seg, niveles)
                    academy_nota_compra(s, filtro_txt, niveles)
                elif tipo == "CORTE_UP":
                    seg_compra_limite(s, filtro_txt, filtro_seg)
            else:
                ultima_evaluada.pop(ticker, None)  # se reintenta en la próxima ronda
            guardar_estado()
        except Exception as e:
            log(f"Error enviando {ticker}: {e}")
            ultima_evaluada.pop(ticker, None)


def construir_embed(s, filtro_txt, texto_ia, fuentes, niveles):
    ticker, info, d, cfg = s["ticker"], s["info"], s["datos"], TIPOS[s["tipo"]]
    mon = moneda(ticker, info)
    p = d["precio"]
    vol = f"{d['vol_ratio']:.1f}x" if math.isfinite(d["vol_ratio"]) else "sin dato"
    stoch = f"{d['stoch']:.0f}" if math.isfinite(d["stoch"]) else "N/A"

    titulo = cfg["titulo"]
    if s["tipo"] == "BALLENA":
        titulo += f" ({vol} su media en esa franja horaria, con vela alcista)"
    elif s["tipo"] in ("PRE_UP", "PRE_DOWN"):
        titulo += f" (separación {d['dist_6_70']:.2f}%)"

    campos = [
        {"name": "💰 Precio", "value": f"`{fmt_precio(p)} {mon}`", "inline": True},
        {"name": "📊 RSI", "value": f"`{d['rsi']:.0f}`", "inline": True},
        {"name": "📈 Estocástico", "value": f"`{stoch}`", "inline": True},
        {"name": "🔊 Volumen", "value": f"`{vol}`", "inline": True},
        {"name": "📏 Distancia SMA 200", "value": f"`{d['dist_200']:+.1f}%`", "inline": True},
        {"name": "🌊 ATR", "value": f"`{fmt_precio(d['atr'])}`", "inline": True},
    ]
    if niveles:
        stop, obj = niveles
        campos += [
            {"name": "🛑 Stop orientativo", "value": f"`{fmt_precio(stop)}` ({(stop - p) / p * 100:+.1f}%)", "inline": True},
            {"name": "🎯 Objetivo orientativo", "value": f"`{fmt_precio(obj)}` ({(obj - p) / p * 100:+.1f}%)", "inline": True},
            {"name": "⚖️ Riesgo/beneficio", "value": f"`1 : {OBJETIVO_ATR / STOP_ATR:.1f}`", "inline": True},
        ]
    campos.append({"name": "〰️ Medias (SMA)",
                   "value": f"6: `{fmt_precio(d['ema6'])}` · 70: `{fmt_precio(d['ema70'])}` · 200: `{fmt_precio(d['ema200'])}`",
                   "inline": False})
    try:
        campos.append(campo_enlaces(ticker, info))
    except Exception as e:
        log(f"No se pudo montar el enlace de {ticker}: {e}")
    if s["tipo"] == "BALLENA":
        campos.append({"name": "ℹ️ Qué significa", "value": "Volumen muy superior al habitual en esta franja horaria, con vela alcista y tendencia alcista. No indica quién compra ni por qué: es solo una señal de actividad inusual.", "inline": False})
    if filtro_txt:
        campos.append({"name": "🧭 Filtro diario", "value": filtro_txt, "inline": False})
    if texto_ia:
        campos.append({"name": "🏦 Análisis independiente", "value": texto_ia[:1020], "inline": False})
    if fuentes:
        enlaces = "\n".join(f"[{t_[:45]}]({u_})" for t_, u_ in fuentes)
        campos.append({"name": "🔗 Fuentes", "value": enlaces[:1020], "inline": False})

    return {
        "title": f"{cfg['emoji']} {info['nombre']} ({ticker})"[:250],
        "url": enlace_grafico(ticker, info),
        "description": f"**{titulo}**\n{info['grupo']} · velas de `{TEMPORALIDAD}` cerradas",
        "color": cfg["color"],
        "fields": campos,
        "footer": {"text": "Informativo · no es asesoramiento financiero"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ==============================================================================
# 13. RESUMEN DIARIO
# ==============================================================================
def resumen_diario(universo):
    ahora = datetime.now()
    hoy = ahora.strftime("%Y-%m-%d")
    if ahora.hour < 22 or estado.get("resumen") == hoy:
        return
    c = estado["contadores"] if estado["contadores"].get("fecha") == hoy else {}
    lineas = [f"🟢 Cortes alcistas: **{c.get('ALCISTAS', 0)}**",
              f"🔴 Cortes bajistas: **{c.get('BAJISTAS', 0)}**",
              f"🔊 Volumen inusual: **{c.get('BALLENAS', 0)}**",
              f"🟡 Pre-avisos: **{c.get('PREAVISOS', 0)}**",
              f"🛒 Compras a considerar: **{c.get('COMPRAS', 0)}**",
              f"🔄 Posibles rebotes: **{c.get('REBOTES', 0)}**",
              f"🗞️ Boletines de noticias: **{c.get('NOTICIAS', 0)}**"]
    if enviar_discord("ESTADO", embed={
        "title": f"📋 Resumen del día {ahora:%d/%m}",
        "description": "\n".join(lineas) + f"\n\nVigilando {len(universo)} activos. El radar sigue en marcha ✅",
        "color": 0x64748B,
    }):
        estado["resumen"] = hoy


# ==============================================================================
# 14. ARRANQUE
# ==============================================================================
def _universo_en_cache():
    """En modo una pasada reutiliza la lista de activos durante 24 h (medirla tarda mucho)."""
    try:
        with open(RUTA_UNIVERSO, encoding="utf-8") as f:
            d = json.load(f)
        if time.time() - d["t"] < 86400 and d["universo"] and d.get("v") == VERSION_UNIVERSO:
            return d["universo"], d["resumen"]
    except Exception:
        pass
    universo, resumen = construir_universo()
    try:
        with open(RUTA_UNIVERSO, "w", encoding="utf-8") as f:
            json.dump({"v": VERSION_UNIVERSO, "t": time.time(), "universo": universo, "resumen": resumen}, f, ensure_ascii=False)
    except Exception as e:
        log(f"No se pudo guardar la lista de activos: {e}")
    return universo, resumen


def main():
    global estado
    candado = socket.socket()
    if not UNA_VEZ:
        try:
            candado.bind(("127.0.0.1", 47653))
        except OSError:
            log("⚠️ Ya hay otro radar abierto. Cierra esta ventana (o la otra) para no duplicar avisos.")
            sys.exit(2)

    estado = cargar_estado()
    iniciar_seguimiento()
    iniciar_academy()
    log("Preparando la lista de activos (midiendo liquidez, tarda un poco)...")
    universo, resumen = _universo_en_cache() if UNA_VEZ else construir_universo()
    log(f"¡Listo! {len(universo)} activos: " + ", ".join(f"{g} {n}" for g, n in resumen.items()))
    if not client_ia:
        log("ℹ️ Sin clave de Gemini: los avisos saldrán sin análisis IA")

    if not UNA_VEZ:
        enviar_discord("ESTADO", embed={
            "title": "✅ Radar Trullás iniciado",
            "description": f"Vigilando **{len(universo)} activos** en velas de `{TEMPORALIDAD}`.",
            "color": 0x38BDF8,
            "fields": [
                {"name": "📦 Lista", "value": "\n".join(f"{g}: **{n}**" for g, n in resumen.items()), "inline": False},
                {"name": "📐 Reglas", "value": "Triple SMA (6, 70, 200) con pendiente · Filtro diario · Stop/Objetivo por ATR",
                 "inline": False},
                {"name": "🏦 IA", "value": f"{MODELO_IA if client_ia else 'desactivada'} · opiniones reales con fuentes",
                 "inline": False},
            ],
            "footer": {"text": "Informativo · no es asesoramiento financiero"},
        })

    enviar_info_canales()
    ultimo_universo = time.time()
    completo = True
    while True:
        t0 = time.time()
        try:
            if time.time() - ultimo_universo > 86400:
                log("Actualizando la lista de activos (una vez al día)...")
                universo, _ = construir_universo()
                ultimo_universo = time.time()
                completo = True
            revisar_sentimiento_mercado()
            revisar_noticias()
            escanear(universo, completo)
            seguimiento_ronda(universo)
            completo = False
            resumen_diario(universo)
            informe_semanal()
            academy_ronda()
            guardar_estado()
        except KeyboardInterrupt:
            raise
        except Exception:
            log("Error inesperado en la ronda:\n" + traceback.format_exc())
        dur = int(time.time() - t0)
        if UNA_VEZ:
            log(f"Ronda completada en {dur}s (modo una pasada).")
            return
        log(f"Ronda completada en {dur}s. Siguiente en {max(30, SEGUNDOS_ENTRE_RONDAS - dur) // 60} min...")
        time.sleep(max(30, SEGUNDOS_ENTRE_RONDAS - dur))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Radar detenido por el usuario.")
