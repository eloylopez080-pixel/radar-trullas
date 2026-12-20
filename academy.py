# -*- coding: utf-8 -*-
"""
RADAR ACADEMY · módulo educativo INDEPENDIENTE de RADAR TRULLÁS.

Qué hace: de vez en cuando publica, en su propio canal de Discord, una explicación corta y sencilla de un concepto que el radar usa
(o de una novedad del propio radar con valor educativo), redactada por la IA y revisada automáticamente antes de publicarse.

Qué NO hace (y está comprobado en tests):
- No participa en la detección de señales, ni en los filtros, ni en el texto de ningún aviso: solo LEE lo que ya se ha enviado.
- No se ejecuta en cada ronda de escaneo: como mucho una revisión por hora, y solo llama a la IA si hay algo nuevo que explicar.
- No repite explicaciones: lleva un registro (ficheros JSONL de solo-añadir) y una copia en el estado del radar.
- No envía nada si el canal ACADEMY no está configurado (nunca usa el canal GENERAL ni ningún otro).
- Si algo falla (IA, Discord, disco), lo anota en el log y el radar sigue exactamente igual.

El módulo no importa el bot: recibe todo por parámetros (generar, enviar, estado, guardar, ...), así se puede probar de forma aislada.
"""
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timezone

try:
    import fcntl
except ImportError:      # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

import academy_catalogo as cat

# ------------------------------------------------------------------------------
# Límites de consumo (todos aquí, a la vista)
# ------------------------------------------------------------------------------
REVISION_MIN = 60              # como mucho una revisión por hora (se guarda en el estado: reiniciar no la adelanta)
MAX_ENVIOS_DIA = 2             # explicaciones por día natural (la bienvenida no cuenta)
MIN_HORAS_ENTRE_ENVIOS = 4     # separación mínima entre dos explicaciones
MAX_LLAMADAS_DIA = 4           # llamadas a la IA por día (incluye las fallidas)
PAUSA_VACIA_H = 3              # tras una respuesta vacía de la IA (se duplica con cada fallo seguido, tope 24 h)
PAUSA_RECHAZO_H = 6            # tras una respuesta que no pasa la revisión
MAX_RECHAZOS = 3               # tras 3 respuestas rechazadas de un mismo concepto, se abandona
MAX_INTENTOS_ENVIO = 3         # intentos de envío a Discord de un mismo texto (si Discord lo rechaza)
MAX_PENDIENTES = 30
CADUCA_PENDIENTE_DIAS = 7

ESTADOS_FINALES = ("enviada", "incierta", "descartada", "abandonada")

LIMITES = dict(que_es=380, para_que_sirve=380, como_lo_usa_radar=420, ejemplo=420, en_esta_alerta=350)
LIMITE_TOTAL = 1500
MINIMO_CAMPO = 20

PIE = "Contenido educativo generado con IA y revisado automáticamente · no es asesoramiento financiero ni una recomendación"
COLOR = 0x6366F1


class AcademyError(Exception):
    pass


# ------------------------------------------------------------------------------
# Utilidades
# ------------------------------------------------------------------------------
def _limpio(e):
    """Texto de un error sin posibles URLs (un error de red puede incluir la URL del webhook)."""
    t = f"{type(e).__name__}: {e}"
    return re.sub(r"https?://\S+", "<url>", t)[:160]


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dia(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _sin_acentos(t):
    t = unicodedata.normalize("NFD", t or "")
    return "".join(ch for ch in t if unicodedata.category(ch) != "Mn").lower()


def _canon(txt):
    """'1,50' / '1.5' / '1.50' -> '1.5' (para comparar números escritos de formas distintas)."""
    t = txt.replace(",", ".")
    try:
        v = float(t)
    except ValueError:
        return None
    return f"{v:g}"


_FECHA = re.compile(r"\b\d{1,2}\s*[/.-]\s*\d{1,2}\s*[/.-]\s*\d{2,4}\b"
                    r"|\b\d{1,2}\s+de\s+(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre)"
                    r"(?:\s+de\s+\d{4})?", re.IGNORECASE)


def _numeros(texto):
    """Números de un texto. Las FECHAS (16/12/2026, 16 de diciembre de 2026) no cuentan como datos: la IA suele repetir la fecha
    del aviso que ve en el contexto y eso no es un dato inventado (así rechazaba explicaciones válidas)."""
    texto = _FECHA.sub(" ", texto or "")
    return {c for c in (_canon(m) for m in re.findall(r"\d+(?:[.,]\d+)?", texto)) if c is not None}


def _fmt(v):
    """Número del contexto tal y como se le muestra a la IA (coma decimal)."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    if abs(v) >= 1:
        t = f"{v:.2f}"
    else:
        t = f"{v:.8f}"
    t = t.rstrip("0").rstrip(".") if "." in t else t
    return (t or "0").replace(".", ",")


def _numeros_valor(v):
    """Formas en que la IA puede escribir un número de contexto (redondeos habituales)."""
    out = set()
    try:
        v = float(v)
    except (TypeError, ValueError):
        return out
    if v != v or abs(v) == float("inf"):
        return out
    for dec in (0, 1, 2, 3):
        out.add(_canon(f"{round(v, dec):.{dec}f}"))
        out.add(_canon(f"{round(abs(v), dec):.{dec}f}"))
    f = _fmt(v)
    if f:
        out.add(_canon(f))
    return {x for x in out if x is not None}


def _ticker_seguro(t):
    return re.sub(r"[^A-Za-z0-9.\-=^]", "", str(t or ""))[:20]


# ------------------------------------------------------------------------------
# Registro de solo-añadir (anti-repetición)
# ------------------------------------------------------------------------------
class Registro:
    """JSONL de solo-añadir con clave única por línea, bloqueo entre procesos y fsync. Una línea escrita no se modifica nunca."""

    def __init__(self, carpeta, log=print):
        self.carpeta = carpeta
        self.fichero = os.path.join(carpeta, "registro.jsonl")
        self.f_lock = os.path.join(carpeta, ".lock")      # el .gitignore de la rama de datos ya ignora ".lock"
        self.log = log
        self.lineas_corruptas = 0

    def _asegurar(self):
        os.makedirs(self.carpeta, exist_ok=True)

    def leer(self):
        """dict clave -> registro (si una clave aparece dos veces, vale la primera)."""
        out = {}
        self.lineas_corruptas = 0
        try:
            with open(self.fichero, "rb") as f:
                datos = f.read()
        except FileNotFoundError:
            return out
        fin = datos.rfind(b"\n")
        for linea in datos[:fin + 1].split(b"\n"):
            if not linea.strip():
                continue
            try:
                o = json.loads(linea.decode("utf-8"))
                if isinstance(o, dict) and o.get("clave") and o["clave"] not in out:
                    out[o["clave"]] = o
            except Exception:
                self.lineas_corruptas += 1
        return out

    def anadir(self, obj):
        """True si se escribió; False si la clave ya existía. Si no se puede escribir, lanza excepción (y quien llama NO debe seguir)."""
        self._asegurar()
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
            except Exception as e:
                self.log(f"Academy: no se pudo bloquear el registro: {_limpio(e)}")
            if obj["clave"] in self.leer():
                return False
            linea = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
            prefijo = b""
            try:
                if os.path.getsize(self.fichero) > 0:
                    with open(self.fichero, "rb") as r:
                        r.seek(-1, os.SEEK_END)
                        if r.read(1) != b"\n":
                            prefijo = b"\n"       # el fichero acabó en una línea a medias (corte): se empieza en línea nueva
            except FileNotFoundError:
                pass
            with open(self.fichero, "ab") as g:
                g.write(prefijo + linea.encode("utf-8"))
                g.flush()
                os.fsync(g.fileno())
            return True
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


# ------------------------------------------------------------------------------
# Revisión automática de lo que escribe la IA
# ------------------------------------------------------------------------------
_PALABRAS_ES = set("de la el en que y los las un una por con se del para es su al lo como más pero sus le ya o este sí porque esta "
                   "entre cuando muy sin sobre también me hasta hay donde quien desde todo nos durante todos uno les ni contra otros "
                   "ese eso ante ellos e esto mí antes algunos qué unos yo otro otras otra él tanto esa estos mucho quienes nada "
                   "muchos cual poco ella estar estas algunas algo nosotros mi mis tú te ti tu tus ellas".split())
_PALABRAS_EN = set("the of and to in is that it for with as was on are be this by at from or an have not but they which you "
                   "your can will if more when there their what about would these has been one all so than into its".split())

_LATAM = re.compile(r"\b(computadora|celular(es)?|ahorita|carro(s)?|platica|ch[eé]vere|bac[aá]n|vos|pod[eé]s|ten[eé]s|quer[eé]s|"
                    r"sab[eé]s|fijate|ustedes pueden|al rato|boleto(s)?)\b", re.I)

# Frases prohibidas siempre (promesas, órdenes, recomendaciones)
_SIEMPRE_PROHIBIDO = re.compile(
    r"(no puedes perder|imposible perder|te recomiendo|recomendamos|"
    r"deber[ií]as (comprar|vender|entrar|invertir)|es (un )?buen momento para (comprar|vender|entrar|invertir)|no te lo pierdas|"
    r"(^|[.!?¡¿]\s*)(compra|vende|invierte|apuesta)\b)", re.I)

# Prohibido salvo que la frase esté negada («no garantiza…», «no significa que vaya a subir»)
_PROMESAS = re.compile(
    r"(garanti[zc]|asegura(r|n|do)? (que|el|la|un|una|ganancias)|seguro que (va|subir|baj|ganar)|va a (subir|bajar|ganar|perder)|"
    r"sin riesgo|ganancias? seguras?|dinero f[aá]cil|infalibles?|"
    r"subir[aá]|bajar[aá]|se disparar[aá]|se desplomar[aá]|ganar[aá]s|perder[aá]s|buena (operaci[oó]n|oportunidad|compra|se[ñn]al)|"
    r"se[ñn]al (segura|fiable|infalible)|ser[aá] (rentable|un [eé]xito))", re.I)
_NEGACION = re.compile(r"\b(no|nunca|ni|tampoco|jam[aá]s|ning[uú]n[oa]?)\b", re.I)

# Funciones/indicadores que RADAR TRULLÁS no tiene: no se pueden atribuir al bot ni aparecer en una alerta
_NO_IMPLEMENTADO = re.compile(
    r"\b(macd|bollinger|fibonacci|ichimoku|adx|obv|vwap|supertrend|parab[oó]lic[oa]? sar|stochastic rsi|rsi estoc[aá]stico|"
    r"machine learning|aprendizaje autom[aá]tico|redes? neuronales?|backtest(ing)?|inteligencia artificial predice|"
    r"ejecuta (autom[aá]ticamente )?([oó]rdenes|operaciones)|opera (autom[aá]ticamente|solo)|compra y vende|coloca [oó]rdenes|"
    r"predice|predicci[oó]n|pronostica|ballenas?|acumulaci[oó]n institucional|smart money|dinero inteligente|soportes?|resistencias?|"
    r"divergencias?|patr[oó]n(es)? (de velas|chartistas?)|velas japonesas|candlestick|medias m[oó]viles exponenciales|ema|"
    r"order ?book|libro de [oó]rdenes|sentimiento en redes|an[aá]lisis fundamental propio)\b", re.I)

_ENLACES = re.compile(r"(https?://|www\.|discord\.gg|@|<#|<@|\]\()", re.I)
_MENCION_BOT = re.compile(r"\b(radar|bot|trull[aá]s)\b", re.I)


def _sentencias(texto):
    return [s for s in re.split(r"(?<=[.!?;:])\s+|\n+", texto) if s.strip()]


def _hay_promesa(texto):
    """Devuelve la frase si hay una promesa/predicción sin negar (la negación debe estar justo antes: «no garantiza», «no significa que vaya a subir»)."""
    for s in _sentencias(texto):
        for m in _PROMESAS.finditer(s):
            previas = re.findall(r"[\wáéíóúñü]+", s[:m.start()], flags=re.I)[-6:]
            if not any(_NEGACION.fullmatch(w) for w in previas):
                return s
    return None


def _no_impl_sin_negar(texto):
    """Devuelve el primer término no implementado que aparezca sin una negación cercana delante ('no usa MACD')."""
    for s in _sentencias(texto):
        for m in _NO_IMPLEMENTADO.finditer(s):
            previo = s[:m.start()]
            ultimas = re.findall(r"[\wáéíóúñ]+", previo, flags=re.I)[-4:]
            if any(re.fullmatch(_NEGACION, w) for w in ultimas) and not any(
                    w.lower() in ("sino", "tambien", "también", "ademas", "además", "solo", "sólo") for w in ultimas):
                continue
            return m.group(0)
    return None


def _quitar_fences(txt):
    t = (txt or "").strip()
    t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b <= a:
        return None
    return t[a:b + 1]


def validar(texto, entrada, hechos, numeros_ctx=None, con_contexto=False):
    """Revisa la respuesta de la IA. Devuelve (datos, error): datos = dict normalizado o None; error = str o None.
    - {"relevante": false} solo se acepta en novedades (devuelve datos con relevante False)."""
    js = _quitar_fences(texto)
    if js is None:
        return None, "no es JSON"
    try:
        d = json.loads(js)
    except Exception:
        return None, "JSON inválido"
    if not isinstance(d, dict) or not isinstance(d.get("relevante"), bool):
        return None, "falta 'relevante' (true/false)"
    if d["relevante"] is False:
        if entrada["tipo"] != "novedad":
            return None, "la IA dice 'no relevante' para un concepto que sí lo es"
        motivo = str(d.get("motivo") or "").strip()[:200]
        return dict(relevante=False, motivo=motivo or "sin motivo"), None

    general = entrada["tipo"] == "general"
    campos = ["que_es", "para_que_sirve", "ejemplo"] + ([] if general else ["como_lo_usa_radar"])
    out = {"relevante": True}
    for c in campos:
        v = d.get(c)
        if not isinstance(v, str) or len(v.strip()) < MINIMO_CAMPO:
            return None, f"campo '{c}' ausente o demasiado corto"
        v = re.sub(r"\s+", " ", v).strip()
        if len(v) > LIMITES[c]:
            return None, f"campo '{c}' demasiado largo ({len(v)}>{LIMITES[c]})"
        out[c] = v
    ea = d.get("en_esta_alerta")
    ea = re.sub(r"\s+", " ", ea).strip() if isinstance(ea, str) else ""
    if ea and not con_contexto:
        ea = ""      # sin alerta real no puede haber «en esta alerta»: lo que la IA haya escrito ahí se descarta (no se publica)
    if ea and len(ea) > LIMITES["en_esta_alerta"]:
        return None, "campo 'en_esta_alerta' demasiado largo"
    if con_contexto and len(ea) < MINIMO_CAMPO:
        ea = ""      # opcional: sin él se publica igualmente
    out["en_esta_alerta"] = ea
    if general:
        out["como_lo_usa_radar"] = ""

    todo = " ".join(out[c] for c in LIMITES if out.get(c))
    if len(todo) > LIMITE_TOTAL:
        return None, f"demasiado largo en total ({len(todo)}>{LIMITE_TOTAL})"

    # idioma: español de España
    palabras = re.findall(r"[a-záéíóúñü]+", todo.lower())
    if len(palabras) < 25:
        return None, "demasiado poco texto"
    es = sum(1 for w in palabras if w in _PALABRAS_ES) / len(palabras)
    en = sum(1 for w in palabras if w in _PALABRAS_EN) / len(palabras)
    if es < 0.20 or es < 2 * en:
        return None, f"no parece español (es={es:.2f}, en={en:.2f})"
    m = _LATAM.search(todo)
    if m:
        return None, f"vocabulario no español de España: «{m.group(0)}»"

    # enlaces y menciones
    if _ENLACES.search(todo):
        return None, "contiene enlaces o menciones"

    # promesas, órdenes, recomendaciones
    m = _SIEMPRE_PROHIBIDO.search(todo)
    if m:
        return None, f"frase prohibida (promesa/orden/recomendación): «{m.group(0).strip()}»"
    p = _hay_promesa(todo)
    if p:
        return None, f"predicción o promesa sin negar: «{p[:80]}»"

    # lo genérico no habla del bot
    for c in ("que_es", "para_que_sirve", "ejemplo"):
        m = _MENCION_BOT.search(out[c])
        if m:
            return None, f"'{c}' menciona al bot («{m.group(0)}»): debe ser general"

    # lo que se dice del bot / de la alerta: solo cosas que existen y números verificados
    usos = [out["como_lo_usa_radar"], out["en_esta_alerta"]]
    for u in usos:
        if u:
            t = _no_impl_sin_negar(u)
            if t:
                return None, f"atribuye al radar algo que no existe: «{t}»"
    permitidos_hechos = _numeros(" ".join(hechos))
    extra = _numeros(out["como_lo_usa_radar"]) - permitidos_hechos
    if extra:
        return None, f"números en 'como_lo_usa_radar' que no están en los hechos verificados: {sorted(extra)}"
    if out["en_esta_alerta"]:
        permitidos = permitidos_hechos | set(numeros_ctx or ())
        extra = _numeros(out["en_esta_alerta"]) - permitidos
        if extra:
            return None, f"números en 'en_esta_alerta' que no están en la alerta real: {sorted(extra)}"
    return out, None


# ------------------------------------------------------------------------------
# Textos fijos (no los escribe la IA)
# ------------------------------------------------------------------------------
def embed_bienvenida():
    return {
        "title": "📚 Bienvenido a RADAR ACADEMY",
        "description": ("Este canal es **solo educativo**: aquí no hay alertas ni señales. Las alertas siguen en sus canales de siempre.\n\n"
                        "Irás viendo, poco a poco, explicaciones cortas y sencillas de los conceptos que usa RADAR TRULLÁS "
                        "(medias móviles, RSI, ATR, volumen...) y de las funciones nuevas que vaya incorporando."),
        "color": COLOR,
        "fields": [
            {"name": "🧠 Cómo funciona", "value": (f"Las explicaciones las redacta una IA a partir de lo que el radar hace de verdad (se comprueba contra su código) "
                                                  f"y se revisan automáticamente antes de publicarse. Como mucho {MAX_ENVIOS_DIA} al día, sin repetir ninguna."),
             "inline": False},
            {"name": "⚠️ Importante", "value": "Nada de esto es asesoramiento financiero ni una recomendación. Que salte una alerta no significa que la operación vaya a salir bien.",
             "inline": False},
        ],
        "footer": {"text": "RADAR ACADEMY · educativo"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def construir_embed(entrada, datos, hechos_general=None, origen=None):
    """Mensaje de Discord. Las partes fijas (aviso, 'cómo lo usa' de conceptos generales, origen) NO las escribe la IA."""
    general = entrada["tipo"] == "general"
    campos = [
        {"name": "❓ ¿Qué es?", "value": datos["que_es"], "inline": False},
        {"name": "🎯 ¿Para qué sirve?", "value": datos["para_que_sirve"], "inline": False},
    ]
    if general:
        campos.append({"name": "🔧 ¿Cómo lo utiliza RADAR TRULLÁS?", "value": " ".join(hechos_general or [])[:1000], "inline": False})
    else:
        campos.append({"name": "🔧 ¿Cómo lo utiliza RADAR TRULLÁS?", "value": datos["como_lo_usa_radar"], "inline": False})
    campos.append({"name": "🧪 Ejemplo hipotético (números inventados)", "value": datos["ejemplo"], "inline": False})
    if datos.get("en_esta_alerta") and origen:
        campos.append({"name": f"📍 En una alerta real ({origen['activo']} · {origen['fecha']})", "value": datos["en_esta_alerta"], "inline": False})
    elif general and origen:
        campos.append({"name": "📍 Por qué lo ves ahora",
                       "value": (f"El análisis de IA de una alerta de **{origen['activo']}** ({origen['fecha']}) mencionó «{entrada.get('mencion', entrada['titulo'])}». "
                                 f"Es una interpretación de la IA, no un dato calculado por el radar."), "inline": False})
    if entrada.get("aviso"):
        campos.append({"name": "⚠️ Ojo", "value": entrada["aviso"], "inline": False})
    for c in campos:
        c["value"] = c["value"][:1020]
    emb = {
        "title": f"📚 RADAR ACADEMY · {entrada['titulo']}"[:250],
        "color": COLOR,
        "fields": campos,
        "footer": {"text": PIE},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if entrada["tipo"] == "novedad":
        emb["description"] = "🆕 **Novedad en RADAR TRULLÁS**"
    return emb


def construir_prompt(entrada, hechos, ctx_lineas=None):
    general = entrada["tipo"] == "general"
    nota = entrada.get("nota_prompt", "")
    partes = [
        "Eres el redactor de RADAR ACADEMY, la sección educativa de RADAR TRULLÁS, un bot que envía alertas de bolsa y criptomonedas "
        "(informativo, no asesoramiento financiero).",
        "Escribes en español de España, con palabras sencillas y naturales, tono profesional pero cercano, tuteando al lector. "
        "Si usas un término técnico, lo explicas con palabras llanas. Nada de vocabulario latinoamericano.",
        "",
        f"TEMA: {entrada['titulo']}",
        f"DEFINICIÓN DE REFERENCIA (puedes reformularla; no la contradigas): {entrada['referencia']}",
        "",
    ]
    if entrada["tipo"] == "novedad":
        partes += ["ESTO ES UNA NOVEDAD del bot. Explica la idea general, para qué sirve y cómo la aplica RADAR TRULLÁS.", ""]
    if general:
        partes += ["Este concepto NO lo calcula RADAR TRULLÁS: solo aparece si el análisis de IA de una alerta lo menciona. "
                   "Deja \"como_lo_usa_radar\" vacío (\"\"): ese apartado lo rellena el sistema.", ""]
    else:
        partes += ["HECHOS VERIFICADOS SOBRE RADAR TRULLÁS (leídos del código hace unos segundos). Son la ÚNICA fuente permitida para afirmar algo "
                   "sobre lo que hace el bot; no añadas ningún indicador, función ni número que no esté aquí:"]
        partes += [f"- {h}" for h in hechos]
        partes += [""]
    if ctx_lineas:
        partes += ["CONTEXTO REAL DE UNA ALERTA YA ENVIADA (datos exactos; no calcules nada nuevo con ellos):"]
        partes += [f"- {l}" for l in ctx_lineas]
        partes += [""]
    partes += [
        "REGLAS:",
        "1. Devuelve SOLO un objeto JSON válido, sin texto antes ni después y sin ```. Claves: relevante, que_es, para_que_sirve, "
        "como_lo_usa_radar, ejemplo, en_esta_alerta.",
        "2. \"que_es\", \"para_que_sirve\" y \"ejemplo\" explican el concepto EN GENERAL: no menciones a RADAR, al bot ni a Trullás.",
        "3. \"como_lo_usa_radar\": solo con los HECHOS VERIFICADOS; sin números que no estén en ellos; sin inventar indicadores ni capacidades "
        "(el bot no ejecuta operaciones, no predice, no hace backtesting).",
        "4. \"ejemplo\": una situación inventada con números redondos (\"Imagina un activo a 100 €...\"). Deja claro que es hipotética.",
        "5. \"en_esta_alerta\": solo si hay CONTEXTO REAL; una o dos frases con datos exactos de ese contexto, sin cálculos propios y SIN escribir fechas. Si no hay contexto, \"\".",
        "6. Distingue hechos (lo que hace el bot y los datos), interpretaciones (\"suele interpretarse como...\") y ejemplos hipotéticos.",
        "7. Nunca presentes una señal como ganancia segura ni digas que una operación es buena porque haya saltado una alerta. "
        "No des órdenes (compra, vende), ni recomendaciones, ni predicciones de precio.",
        "8. Si no sabes algo o falta información, dilo (\"con estos datos no se puede saber\") en lugar de inventarlo.",
        f"9. Longitudes máximas en caracteres: que_es {LIMITES['que_es']}, para_que_sirve {LIMITES['para_que_sirve']}, "
        f"como_lo_usa_radar {LIMITES['como_lo_usa_radar']}, ejemplo {LIMITES['ejemplo']}, en_esta_alerta {LIMITES['en_esta_alerta']}. Sé breve.",
        "10. Sin enlaces, sin menciones (@), sin emojis. Los números, con coma decimal y sin separador de miles.",
    ]
    if entrada["tipo"] == "novedad":
        partes += ["11. Si esta novedad no tiene valor educativo real, responde solo {\"relevante\": false, \"motivo\": \"...\"}. Si lo tiene, \"relevante\": true."]
    else:
        partes += ["11. Pon siempre \"relevante\": true."]
    if nota:
        partes += [nota]
    return "\n".join(partes)


# ------------------------------------------------------------------------------
# El módulo
# ------------------------------------------------------------------------------
class Academy:
    def __init__(self, bot, generar, enviar, estado, guardar, carpeta, log=print, ahora=time.time, activa=lambda: True):
        """bot: módulo del bot (para leer sus hechos) · generar(prompt)->str ('' si falla) · enviar(embed)->True/False/None
        estado: dict del radar (se usa la clave 'academia') · guardar(): guarda el estado · carpeta: donde va el registro."""
        self.bot, self.generar, self.enviar = bot, generar, enviar
        self.estado, self.guardar = estado, guardar
        self.log, self.ahora, self.activa = log, ahora, activa
        self.reg = Registro(carpeta, log)
        self.entradas = cat.todas()
        self.ultimo_resumen = {}

    # ---------- estado ----------
    def _est(self):
        a = self.estado.setdefault("academia", {})
        if not isinstance(a, dict):
            a = self.estado["academia"] = {}
        a.setdefault("resueltos", {})
        a.setdefault("pendientes", {})
        return a

    def _guardar(self):
        try:
            self.guardar()
        except Exception as e:
            self.log(f"Academy: no se pudo guardar el estado: {_limpio(e)}")

    # ---------- anotar alertas (solo apunta; nunca llama a la IA ni envía) ----------
    def registrar_alerta(self, tipo, ticker, nombre, datos, niveles=None, filtro_txt="", texto_ia=None, puntos_compra=None):
        if not self.activa():
            return
        a = self._est()
        ahora = self.ahora()
        d = {}
        for k in ("precio", "ema6", "ema70", "ema200", "rsi", "atr", "vol_ratio", "dist_200", "dist_6_70", "stoch",
                  "caida", "rsi_min", "rebote_min", "maximo", "minimo"):
            v = _fmt((datos or {}).get(k))
            if v is not None:
                d[k] = float((datos or {}).get(k))
        ctx = dict(tipo=tipo, activo=_ticker_seguro(ticker), fecha=time.strftime("%d/%m/%Y", time.localtime(ahora)), datos=d)
        if niveles:
            try:
                ctx["stop"], ctx["objetivo"] = float(niveles[0]), float(niveles[1])
            except Exception:
                pass
        if puntos_compra:
            ctx["puntos"] = [int(puntos_compra[0]), int(puntos_compra[1])]
        if filtro_txt and str(filtro_txt).startswith("✅"):
            ctx["filtro_ok"] = True
        candidatos = []
        for c in cat.CONCEPTOS:
            disp = c.get("disparos", [])
            if c["tipo"] == "radar":
                if f"alerta:{tipo}" in disp or "alerta:*" in disp:
                    candidatos.append(c)
                elif "alerta:niveles" in disp and niveles:
                    candidatos.append(c)
                elif "alerta:filtro" in disp and ctx.get("filtro_ok"):
                    candidatos.append(c)
                elif "alerta:COMPRA" in disp and puntos_compra:
                    candidatos.append(c)
            elif c["tipo"] == "general" and texto_ia:
                if re.search(c["palabras"], _sin_acentos(texto_ia)):
                    candidatos.append(c)
        for c in candidatos:
            self._poner_pendiente(a, c["id"], ctx, ahora)
        self._recortar(a)

    def _poner_pendiente(self, a, cid, ctx, ahora):
        if cid in a["resueltos"] or cid in a["pendientes"] and \
                ahora - a["pendientes"][cid].get("t", 0) < CADUCA_PENDIENTE_DIAS * 86400:
            return
        a["pendientes"][cid] = {"t": ahora, "ctx": ctx}

    def _recortar(self, a):
        p = a["pendientes"]
        if len(p) > MAX_PENDIENTES:
            for cid, _ in sorted(p.items(), key=lambda kv: kv[1].get("t", 0))[:len(p) - MAX_PENDIENTES]:
                p.pop(cid, None)

    # ---------- consultas al registro ----------
    def _resueltos(self, regs):
        res = dict(self._est()["resueltos"])
        for clave, o in regs.items():
            for fin in ESTADOS_FINALES:
                if clave.startswith(fin + "|"):
                    res.setdefault(o.get("id"), fin)
        return res

    def _contar(self, regs, prefijo, dia):
        return sum(1 for k, o in regs.items() if k.startswith(prefijo) and o.get("dia") == dia)

    def _ultimo_envio(self, regs):
        ts = [o.get("ts", 0) for k, o in regs.items() if k.startswith("intento|") and o.get("id") != "_bienvenida"]
        return max(ts + [self._est().get("ultimo_envio", 0)])

    def _escribir(self, clave, extra=None, ident=None):
        ts = self.ahora()
        o = dict(clave=clave, t=_iso(ts), ts=ts, dia=_dia(ts), id=ident)
        o.update(extra or {})
        return self.reg.anadir(o)

    # ---------- reconciliar intentos interrumpidos ----------
    def _reconciliar(self, regs):
        """Un 'intento' de envío sin resultado (el proceso murió durante el envío) puede haber llegado: se marca incierta y NO se reenvía."""
        cambiado = False
        for clave, o in list(regs.items()):
            if not clave.startswith("intento|"):
                continue
            _, cid, n = clave.split("|")
            if (f"enviada|{cid}" in regs or f"incierta|{cid}" in regs or f"rechazado_envio|{cid}|{n}" in regs
                    or f"abandonada|{cid}" in regs):
                continue
            self._escribir(f"incierta|{cid}", dict(motivo="envío interrumpido sin confirmación"), cid)
            self._est()["resueltos"][cid] = "incierta"
            self.log(f"Academy: el envío de «{cid}» se interrumpió sin confirmación; no se reenvía por si ya llegó")
            cambiado = True
        return self.reg.leer() if cambiado else regs

    # ---------- elegir qué explicar ----------
    def _candidatos(self, regs, resueltos):
        a = self._est()
        ahora = self.ahora()
        cand = {}
        for cid, p in a["pendientes"].items():
            if cid in self.entradas and ahora - p.get("t", 0) < CADUCA_PENDIENTE_DIAS * 86400:
                cand[cid] = p.get("ctx")
        if self.estado.get("informe_semana"):
            cand.setdefault("mfe_mae", None)
        if (self.estado.get("fng") or {}).get("zona") in ("miedo", "codicia"):
            cand.setdefault("miedo_codicia", None)
        if all(x in resueltos for x in ("sma_tendencia", "atr_stop_objetivo")):
            cand.setdefault("tendencia_vs_volatilidad", None)
        for e in cat.NOVEDADES:
            cand.setdefault(e["id"], None)
        return cand

    def _prerequisitos_ok(self, entrada, resueltos):
        return all(r in resueltos for r in entrada.get("requiere", []))

    def _procesar_novedades_internas(self, regs):
        """Novedades sin valor educativo (correcciones, ajustes...) o cuyo código no existe: se anotan SIN llamar a la IA."""
        hecho = False
        resueltos = self._resueltos(regs)
        for e in cat.NOVEDADES:
            if e["id"] in resueltos:
                continue
            motivo = None
            if e["categoria"] in cat.CATEGORIAS_INTERNAS or e["categoria"] not in cat.CATEGORIAS_EDUCATIVAS:
                motivo = f"categoría «{e['categoria']}»: cambio interno sin valor educativo"
            else:
                faltan = [s for s in e.get("simbolos", []) if not hasattr(self.bot, s)]
                if faltan:
                    motivo = f"la novedad menciona funciones que no existen en el código: {faltan}"
            if motivo:
                self._escribir(f"descartada|{e['id']}", dict(motivo=motivo, sin_ia=True), e["id"])
                self._est()["resueltos"][e["id"]] = "descartada"
                self.log(f"Academy: novedad «{e['id']}» descartada sin IA ({motivo})")
                hecho = True
        return self.reg.leer() if hecho else regs

    def _elegir(self, regs):
        resueltos = self._resueltos(regs)
        cand = self._candidatos(regs, resueltos)
        orden = sorted((self.entradas[c] for c in cand if c in self.entradas and c not in resueltos
                        and self.entradas[c].get("ficha")),
                       key=lambda e: (e["prioridad"], e["id"]))
        invalidas = []
        for e in orden:
            if not self._prerequisitos_ok(e, resueltos):
                continue
            try:
                hechos = e["ficha"](self.bot)
            except cat.FichaInvalida as ex:
                invalidas.append(f"{e['id']} ({ex})")
                continue
            except Exception as ex:
                invalidas.append(f"{e['id']} ({_limpio(ex)})")
                continue
            if invalidas:
                self._avisar_fichas(invalidas)
            return e, hechos, cand.get(e["id"])
        if invalidas:
            self._avisar_fichas(invalidas)
        return None, None, None

    def _avisar_fichas(self, invalidas):
        a = self._est()
        hoy = _dia(self.ahora())
        if a.get("aviso_fichas") != hoy:
            a["aviso_fichas"] = hoy
            self.log("Academy: conceptos NO explicados porque el código ya no coincide con su ficha: " + "; ".join(invalidas))

    # ---------- contexto de alerta para la IA ----------
    def _ctx_lineas(self, entrada, ctx):
        if not ctx:
            return None, set(), None
        origen = dict(activo=ctx["activo"], fecha=ctx["fecha"])
        if not entrada.get("contexto") or entrada["tipo"] != "radar":
            return None, set(), origen
        d = ctx.get("datos", {})
        extra_titulos = {"COMPRA": "Análisis del canal COMPRAS (corte alcista que cumple los criterios)", "REBOTE": "Posible rebote tras una caída fuerte"}
        titulo = extra_titulos.get(ctx.get("tipo")) or getattr(self.bot, "TIPOS", {}).get(ctx.get("tipo"), {}).get("titulo", ctx.get("tipo"))
        lineas = [f"Aviso: {titulo}. Activo: {ctx['activo']}. Fecha: {ctx['fecha']}."]
        etiquetas = [("precio", "precio"), ("ema6", "SMA 6"), ("ema70", "SMA 70"), ("ema200", "SMA 200"), ("rsi", "RSI"), ("atr", "ATR"),
                     ("vol_ratio", "volumen (veces su media)"), ("dist_200", "distancia a la SMA 200 (%)"), ("dist_6_70", "distancia SMA 6-SMA 70 (%)"),
                     ("caida", "caída desde el máximo de 30 días (%)"), ("maximo", "máximo de 30 días"), ("minimo", "mínimo reciente"),
                     ("rsi_min", "RSI mínimo reciente"), ("rebote_min", "subida desde el mínimo (%)")]
        lineas.append(" · ".join(f"{n} {_fmt(d[k])}" for k, n in etiquetas if k in d))
        nums = set()
        for k in d:
            nums |= _numeros_valor(d[k])
        if "stop" in ctx:
            lineas.append(f"Stop orientativo {_fmt(ctx['stop'])} · objetivo orientativo {_fmt(ctx['objetivo'])}")
            nums |= _numeros_valor(ctx["stop"]) | _numeros_valor(ctx["objetivo"])
        if "puntos" in ctx:
            lineas.append(f"Criterios de COMPRAS cumplidos: {ctx['puntos'][0]} de {ctx['puntos'][1]}")
            nums |= _numeros_valor(ctx["puntos"][0]) | _numeros_valor(ctx["puntos"][1])
        if ctx.get("filtro_ok"):
            lineas.append("El filtro diario se cumplía (precio diario del lado correcto de la SMA 200 diaria)")
        return lineas, nums, origen

    # ---------- revisión ----------
    def ronda(self):
        """Una revisión (como mucho cada REVISION_MIN minutos). Devuelve un dict con lo ocurrido. NUNCA lanza excepciones."""
        try:
            self.ultimo_resumen = self._ronda()
        except Exception as e:
            self.log(f"Academy: error interno, el radar sigue con normalidad ({_limpio(e)})")
            self.ultimo_resumen = {"accion": "error"}
        return self.ultimo_resumen

    def _ronda(self):
        if not self.activa():
            return {"accion": "inactiva"}
        a = self._est()
        ahora = self.ahora()
        if ahora - a.get("revision", 0) < REVISION_MIN * 60:
            return {"accion": "espera_revision"}
        a["revision"] = ahora
        self._guardar()

        regs = self.reg.leer()
        regs = self._reconciliar(regs)
        regs = self._procesar_novedades_internas(regs)
        hoy = _dia(ahora)

        # bienvenida (texto fijo, sin IA), una sola vez
        if "_bienvenida" not in self._resueltos(regs):
            n_b = 1 + sum(1 for k in regs if k.startswith("intento|_bienvenida|"))
            if n_b > MAX_INTENTOS_ENVIO:
                self._escribir("abandonada|_bienvenida", dict(motivo="Discord rechazó la bienvenida varias veces"), "_bienvenida")
                a["resueltos"]["_bienvenida"] = "abandonada"
                self._guardar()
            elif ahora >= a.get("pausa_hasta", 0):
                self._escribir(f"intento|_bienvenida|{n_b}", None, "_bienvenida")
                try:
                    r = self.enviar(embed_bienvenida())
                except Exception as e:
                    self.log(f"Academy: error al enviar la bienvenida ({_limpio(e)})")
                    r = None
                if r is True:
                    self._escribir("enviada|_bienvenida", None, "_bienvenida")
                    a["resueltos"]["_bienvenida"] = "enviada"
                    self._guardar()
                    return {"accion": "bienvenida"}
                if r is None:
                    self._escribir("incierta|_bienvenida", dict(motivo="Discord no confirmó la entrega"), "_bienvenida")
                    a["resueltos"]["_bienvenida"] = "incierta"
                    self._guardar()
                    return {"accion": "bienvenida_sin_confirmar"}
                self._escribir(f"rechazado_envio|_bienvenida|{n_b}", None, "_bienvenida")
                a["pausa_hasta"] = ahora + PAUSA_RECHAZO_H * 3600
                self._guardar()
                return {"accion": "bienvenida_rechazada"}
            else:
                return {"accion": "en_pausa"}

        if ahora < a.get("pausa_hasta", 0):
            return {"accion": "en_pausa"}
        if self._envios_hoy(regs, hoy) >= MAX_ENVIOS_DIA:
            return {"accion": "limite_envios_dia"}
        if ahora - self._ultimo_envio(regs) < MIN_HORAS_ENTRE_ENVIOS * 3600:
            return {"accion": "espera_entre_envios"}

        entrada, hechos, ctx = self._elegir(regs)
        if entrada is None:
            return {"accion": "nada_que_explicar"}
        cid = entrada["id"]

        # ¿ya hay un texto generado y revisado pendiente de enviar? (se reutiliza: sin nueva llamada a la IA)
        vigente = self._generada_vigente(regs, cid)
        if vigente is None:
            r = self._generar(entrada, hechos, ctx, regs, hoy)
            if r.get("accion") != "generada":
                return r
            regs = self.reg.leer()
            vigente = self._generada_vigente(regs, cid)
            if vigente is None:
                return {"accion": "error_registro"}
        return self._enviar_concepto(entrada, hechos, vigente, regs)

    def _envios_hoy(self, regs, dia):
        return sum(1 for k, o in regs.items() if k.startswith("intento|") and o.get("id") != "_bienvenida" and o.get("dia") == dia)

    def _generada_vigente(self, regs, cid):
        mejor = None
        for k, o in regs.items():
            if k.startswith(f"generada|{cid}|"):
                n = int(k.split("|")[2])
                if f"rechazada|{cid}|{n}" in regs:
                    continue
                if mejor is None or n > mejor[0]:
                    mejor = (n, o)
        return mejor

    def _generar(self, entrada, hechos, ctx, regs, hoy):
        a = self._est()
        cid = entrada["id"]
        ahora = self.ahora()
        if self._contar(regs, "llamada|", hoy) >= MAX_LLAMADAS_DIA:
            return {"accion": "limite_llamadas_dia"}
        n = 1 + sum(1 for k in regs if k.startswith(f"llamada|{cid}|"))
        rechazos = sum(1 for k in regs if k.startswith(f"rechazada|{cid}|"))
        if rechazos >= MAX_RECHAZOS:
            self._escribir(f"abandonada|{cid}", dict(motivo="demasiadas respuestas rechazadas"), cid)
            a["resueltos"][cid] = "abandonada"
            self._guardar()
            return {"accion": "abandonada", "id": cid}
        lineas, nums, origen = self._ctx_lineas(entrada, ctx)
        prompt = construir_prompt(entrada, hechos if entrada["tipo"] != "general" else [], lineas)
        self._escribir(f"llamada|{cid}|{n}", None, cid)       # se apunta ANTES de llamar: un cierre a mitad no deja llamadas sin contar
        texto = ""
        try:
            texto = self.generar(prompt) or ""
        except Exception as e:
            self.log(f"Academy: la IA falló ({_limpio(e)})")
        if not texto.strip():
            vacias = a.get("vacias", 0) + 1
            a["vacias"] = vacias
            a["pausa_hasta"] = ahora + min(24, PAUSA_VACIA_H * 2 ** (vacias - 1)) * 3600
            self._guardar()
            self.log("Academy: la IA no devolvió texto; se vuelve a intentar más tarde")
            return {"accion": "ia_vacia"}
        a["vacias"] = 0
        datos, err = validar(texto, entrada, hechos, nums, con_contexto=bool(lineas))
        if err:
            self._escribir(f"rechazada|{cid}|{n}", dict(motivo=err), cid)
            a["pausa_hasta"] = ahora + PAUSA_RECHAZO_H * 3600
            self._guardar()
            self.log(f"Academy: respuesta de la IA rechazada para «{cid}»: {err}")
            if rechazos + 1 >= MAX_RECHAZOS:
                self._escribir(f"abandonada|{cid}", dict(motivo="demasiadas respuestas rechazadas"), cid)
                a["resueltos"][cid] = "abandonada"
                self._guardar()
            return {"accion": "rechazada", "id": cid, "motivo": err}
        if datos["relevante"] is False:
            self._escribir(f"descartada|{cid}", dict(motivo=datos["motivo"]), cid)
            a["resueltos"][cid] = "descartada"
            a.get("pendientes", {}).pop(cid, None)
            self._guardar()
            self.log(f"Academy: «{cid}» descartada por la IA (sin valor educativo): {datos['motivo']}")
            return {"accion": "descartada", "id": cid}
        self._escribir(f"generada|{cid}|{n}", dict(texto=datos, origen=origen, nums=sorted(nums)), cid)
        return {"accion": "generada", "id": cid}

    def _enviar_concepto(self, entrada, hechos, vigente, regs):
        a = self._est()
        cid = entrada["id"]
        n_gen, reg = vigente
        datos, origen, nums = reg["texto"], reg.get("origen"), set(reg.get("nums") or [])
        # se revisa otra vez contra los hechos de AHORA (por si el código cambió entre la generación y el envío)
        datos2, err = validar(json.dumps(dict(datos, relevante=True), ensure_ascii=False), entrada, hechos, nums,
                              con_contexto=bool(datos.get("en_esta_alerta")))
        if err:
            self._escribir(f"rechazada|{cid}|{n_gen}", dict(motivo="al reenviar: " + err), cid)
            self.log(f"Academy: el texto guardado de «{cid}» ya no pasa la revisión: {err}")
            return {"accion": "rechazada_al_enviar", "id": cid}
        intentos = 1 + sum(1 for k in regs if k.startswith(f"intento|{cid}|"))
        if intentos > MAX_INTENTOS_ENVIO:
            self._escribir(f"abandonada|{cid}", dict(motivo="Discord rechazó el mensaje varias veces"), cid)
            a["resueltos"][cid] = "abandonada"
            self._guardar()
            return {"accion": "abandonada", "id": cid}
        embed = construir_embed(entrada, datos2, hechos if entrada["tipo"] == "general" else None, origen)
        self._escribir(f"intento|{cid}|{intentos}", None, cid)       # write-ahead: si el proceso muere ahora, NO se reenvía
        try:
            r = self.enviar(embed)
        except Exception as e:
            self.log(f"Academy: error al enviar ({_limpio(e)})")
            r = None
        ahora = self.ahora()
        if r is True:
            self._escribir(f"enviada|{cid}", None, cid)
            a["resueltos"][cid] = "enviada"
            a["ultimo_envio"] = ahora
            a["pendientes"].pop(cid, None)
            self._guardar()
            self.log(f"Academy: explicación publicada: {cid}")
            return {"accion": "enviada", "id": cid}
        if r is None:
            self._escribir(f"incierta|{cid}", dict(motivo="Discord no confirmó la entrega"), cid)
            a["resueltos"][cid] = "incierta"
            a["ultimo_envio"] = ahora
            a["pendientes"].pop(cid, None)
            self._guardar()
            self.log(f"Academy: «{cid}» sin confirmación de Discord; no se reenvía automáticamente")
            return {"accion": "incierta", "id": cid}
        self._escribir(f"rechazado_envio|{cid}|{intentos}", None, cid)
        a["pausa_hasta"] = ahora + PAUSA_RECHAZO_H * 3600
        self._guardar()
        self.log(f"Academy: Discord rechazó «{cid}» (intento {intentos}); se reintentará más tarde")
        return {"accion": "envio_rechazado", "id": cid}
