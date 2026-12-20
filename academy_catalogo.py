# -*- coding: utf-8 -*-
"""
RADAR ACADEMY · catálogo de conceptos y novedades con valor educativo.

Cada entrada lleva una FICHA: la lista de hechos sobre RADAR TRULLÁS que la IA puede afirmar. Las fichas NO son
texto escrito a ojo: se construyen leyendo el código del propio bot (constantes y fórmulas) y se COMPRUEBAN cada vez
con expresiones regulares sobre el código fuente. Si el código cambia y la ficha deja de ser cierta, la ficha lanza
FichaInvalida y ese concepto NO se explica (así la IA nunca describe una función que ya no existe o ha cambiado).

Tipos de entrada:
- "radar":   concepto que el bot usa o muestra (la IA explica cómo lo usa, solo con los hechos de la ficha).
- "general": concepto de mercado que el bot NO calcula (p. ej. divergencia RSI). Solo se explica si el análisis de IA de
             una alerta lo menciona, y el apartado «cómo lo usa RADAR» es un texto fijo que dice que NO lo calcula.
- "novedad": funcionalidad nueva del bot con valor educativo (se declara en NOVEDADES al publicarla).
"""
import inspect
import re


class FichaInvalida(Exception):
    """La ficha ya no coincide con el código del bot: no se explica nada de este concepto."""


# ------------------------------------------------------------------------------
# Utilidades para leer el código del bot
# ------------------------------------------------------------------------------
def _attr(bot, nombre):
    if not hasattr(bot, nombre):
        raise FichaInvalida(f"el bot no tiene «{nombre}»")
    return getattr(bot, nombre)


def _src(bot, nombre):
    try:
        return inspect.getsource(_attr(bot, nombre))
    except (OSError, TypeError) as e:
        raise FichaInvalida(f"no se puede leer el código de {nombre}: {e}")


def _exige(bot, funcion, patron):
    """Comprueba que la función contiene el patrón y devuelve el match (para leer números del propio código)."""
    m = re.search(patron, _src(bot, funcion))
    if not m:
        raise FichaInvalida(f"{funcion} ya no contiene {patron!r}")
    return m


def _sin_nombre(bot, fragmento):
    """El bot NO tiene ninguna función/constante cuyo nombre contenga el fragmento (para conceptos 'general')."""
    hay = [n for n in dir(bot) if fragmento in n.lower() and not n.startswith("__")]
    if hay:
        raise FichaInvalida(f"el bot ya tiene algo llamado {hay}: este concepto ya no es 'general'")


def _n(x):
    """Número al estilo español (coma decimal, sin ceros sobrantes)."""
    return f"{float(x):g}".replace(".", ",")


_TF = {"1h": "1 hora", "4h": "4 horas", "1d": "1 día"}


def _tf(bot):
    t = _attr(bot, "TEMPORALIDAD")
    return _TF.get(t, str(t))


def _emas(bot):
    pares = re.findall(r'df\["EMA(\d+)"\]\s*=\s*c\.rolling\((\d+)\)\.mean\(\)', _src(bot, "calcular_indicadores"))
    if len(pares) != 3 or any(a != b for a, b in pares):
        raise FichaInvalida("las medias simples (SMA) del bot ya no son las tres de siempre")
    return [int(b) for _, b in pares]


# ------------------------------------------------------------------------------
# Fichas (hechos verificados contra el código)
# ------------------------------------------------------------------------------
def ficha_ema(bot):
    c, l, g = _emas(bot)
    _exige(bot, "detectar_senal",
           r"estructura_up = precio > ema200 and ema70 > ema200 and ema70 > ema70_antes and ema200 > ema200_antes")
    _exige(bot, "detectar_senal", r"u, a, h3 = df\.iloc\[-1\], df\.iloc\[-2\], df\.iloc\[-4\]")
    _exige(bot, "velas_cerradas", r"df = df\.iloc\[:-1\]")
    return [
        f"Calcula tres medias móviles simples (SMA) sobre el precio de cierre: de {c}, {l} y {g} velas.",
        f"Las velas son de {_tf(bot)}.",
        f"Para una señal alcista exige: precio por encima de la SMA {g}, SMA {l} por encima de la SMA {g}, y las SMA {l} y {g} "
        f"más altas que hace 3 velas (es decir, subiendo).",
        "Para una señal bajista exige lo contrario (precio y SMA 70 por debajo de la SMA 200, y ambas bajando).",
        "Solo mira velas ya cerradas.",
    ]


def _cruce(bot, alcista):
    c, l, g = _emas(bot)
    if alcista:
        _exige(bot, "detectar_senal", r"ema6_prev <= ema70_prev and ema6 > ema70 and ema6 > ema6_prev")
    else:
        _exige(bot, "detectar_senal", r"ema6_prev >= ema70_prev and ema6 < ema70 and ema6 < ema6_prev")
    _exige(bot, "criterios_compra", r"def criterios_compra")
    h = [
        (f"Avisa de un corte {'alcista' if alcista else 'bajista'} cuando, en la última vela cerrada, la SMA {c} cruza "
         f"{'por encima' if alcista else 'por debajo'} de la SMA {l} (en la vela anterior estaba "
         f"{'igual o por debajo' if alcista else 'igual o por encima'}) y además la SMA {c} se mueve en esa misma dirección."),
        f"El cruce solo cuenta si se cumple la estructura {'alcista' if alcista else 'bajista'} con la SMA {g} (precio y SMA {l} "
        f"del lado correcto, y ambas medias largas en la dirección del cruce).",
        "El aviso lleva stop y objetivo orientativos calculados con el ATR.",
    ]
    if getattr(bot, "FILTRO_DIARIO_1D", False):
        h.append("Antes de enviar el aviso aplica un filtro con la tendencia diaria (SMA 200 en velas de 1 día); "
                 "si el filtro no se cumple, el aviso no se envía.")
    if alcista:
        h.append("Cuando se envía un corte alcista, el bot comprueba además si cumple los criterios del canal de COMPRAS.")
    return h


def ficha_cruce_alcista(bot):
    return _cruce(bot, True)


def ficha_cruce_bajista(bot):
    return _cruce(bot, False)


def ficha_rsi(bot):
    m = _exige(bot, "calcular_indicadores", r"ewm\(alpha=1 / (\d+), adjust=False, min_periods=\d+\)\.mean\(\)\n\s+per")
    lo, hi = _exige(bot, "criterios_compra", r'(\d+) <= d\["rsi"\] <= (\d+)').groups()
    sobrev = _exige(bot, "detectar_rebote", r"sobreventa = rsi_min <= (\d+)").group(1)
    if "rsi" in _src(bot, "detectar_senal").split("datos = dict(")[0]:
        raise FichaInvalida("el RSI ya interviene en la detección de cortes")
    return [
        f"Calcula el RSI de {m.group(1)} velas (método de Wilder) y lo muestra en cada aviso.",
        "El RSI NO decide si hay corte alcista, bajista, volumen inusual o pre-aviso: en esas señales solo se muestra.",
        f"Sí interviene en dos sitios: en los criterios de COMPRAS (pide un RSI entre {lo} y {hi}) y en los posibles rebotes "
        f"(pide que en las últimas velas haya llegado a {sobrev} o menos, lo que llama sobreventa).",
    ]


def ficha_atr(bot):
    m = _exige(bot, "calcular_indicadores", r'df\["ATR"\] = tr\.ewm\(alpha=1 / (\d+)')
    _exige(bot, "procesar_senales", r"stop = precio - signo \* STOP_ATR \* atr")
    _exige(bot, "procesar_senales", r"objetivo = precio \+ signo \* OBJETIVO_ATR \* atr")
    s, o = _attr(bot, "STOP_ATR"), _attr(bot, "OBJETIVO_ATR")
    tipos = _attr(bot, "TIPOS")
    if not (tipos["CORTE_UP"]["niveles"] and tipos["CORTE_DOWN"]["niveles"] and tipos["BALLENA"]["niveles"]
            and not tipos["PRE_UP"]["niveles"] and not tipos["PRE_DOWN"]["niveles"]):
        raise FichaInvalida("los avisos que llevan stop y objetivo ya no son los mismos")
    return [
        f"Calcula el ATR de {m.group(1)} velas (método de Wilder) y lo muestra en cada aviso.",
        f"En los avisos de corte y de volumen inusual publica un stop orientativo a {_n(s)} ATR del precio (por debajo en alcista, "
        f"por encima en bajista) y un objetivo orientativo a {_n(o)} ATR en la dirección de la señal.",
        f"Eso da una relación riesgo/beneficio de 1 a {_n(o / s)}.",
        "Son niveles calculados con una fórmula: el bot no abre ni cierra operaciones ni coloca órdenes.",
        "Los pre-avisos no llevan stop ni objetivo.",
    ]


def ficha_volumen(bot):
    mult = _attr(bot, "MULTIPLICADOR_VOLUMEN")
    _exige(bot, "detectar_senal", r'vol_ratio >= MULTIPLICADOR_VOLUMEN and precio > _f\(u\["Open"\]\) and cierre_alto')
    mitad = _exige(bot, "detectar_senal", r"cierre_alto = .*>= (0\.\d+) \* rango_vela").group(1)
    ventana = _exige(bot, "calcular_indicadores", r"rolling\((\d+), min_periods=\d+\)\.mean\(\)\)\n\s+df\[\"VOL_RATIO\"\]").group(1)
    _exige(bot, "construir_embed", r"No indica quién compra ni por qué")
    return [
        f"Compara el volumen de la última vela con la media de las últimas {ventana} velas de esa misma franja horaria.",
        f"Avisa de volumen inusual cuando el volumen es al menos {_n(mult)} veces esa media, la vela es alcista (cierra por encima "
        f"de su apertura), cierra en la mitad alta de su rango (al menos el {_n(float(mitad) * 100)} % del recorrido) y se cumple la "
        f"estructura alcista con la SMA 200.",
        f"No repite el aviso del mismo activo hasta pasadas {_attr(bot, 'ENFRIAMIENTO_VOLUMEN_HORAS')} horas.",
        "El aviso lleva stop y objetivo orientativos y deja escrito que no indica quién compra ni por qué.",
    ]


def ficha_preaviso(bot):
    u = _attr(bot, "UMBRAL_PROXIMIDAD")
    _exige(bot, "detectar_senal",
           r"estructura_up and ema6 < ema70 and dist_6_70 <= UMBRAL_PROXIMIDAD and se_acercan and ema6 > ema6_prev")
    _exige(bot, "detectar_senal",
           r"estructura_down and ema6 > ema70 and dist_6_70 <= UMBRAL_PROXIMIDAD and se_acercan and ema6 < ema6_prev")
    tipos = _attr(bot, "TIPOS")
    if tipos["PRE_UP"]["niveles"]:
        raise FichaInvalida("los pre-avisos ya llevan niveles")
    return [
        f"Avisa de un pre-aviso cuando la SMA 6 y la SMA 70 están a menos del {_n(u)} % de distancia, se están acercando y la SMA 6 "
        f"se mueve hacia la SMA 70, con la estructura de tendencia a favor.",
        "Un pre-aviso alcista tiene la SMA 6 todavía por debajo de la SMA 70; uno bajista, por encima.",
        "Todavía NO es un corte: el cruce puede no producirse. No lleva stop ni objetivo.",
        f"No repite el pre-aviso del mismo activo hasta pasadas {_attr(bot, 'ENFRIAMIENTO_PREAVISO_HORAS')} horas.",
    ]


def ficha_filtro_diario(bot):
    if not getattr(bot, "FILTRO_DIARIO_1D", False):
        raise FichaInvalida("el filtro diario está desactivado")
    _exige(bot, "procesar_senales", r'ok = precio_d > ema_d if cfg\["direccion"\] == "UP" else precio_d < ema_d')
    n = _exige(bot, "tendencia_diaria", r"cierre\.rolling\((\d+)\)\.mean\(\)").group(1)
    minimo = _exige(bot, "tendencia_diaria", r"len\(cierre\) >= (\d+)").group(1)
    _exige(bot, "procesar_senales", r"FILTRO_DIARIO_1D and MINUTOS_TF < 1440")
    return [
        f"Si las velas del bot son menores de un día, antes de enviar un aviso mira la SMA {n} calculada con velas de 1 día.",
        f"En un aviso alcista exige que el precio diario esté por encima de esa SMA {n} diaria; en uno bajista, por debajo.",
        "Si no se cumple, el aviso NO se envía. El aviso enviado muestra una línea «Filtro diario» con el resultado.",
        f"Si no hay al menos {minimo} velas diarias, el aviso sale igualmente con la nota «sin historial diario suficiente».",
    ]


def ficha_criterios_compra(bot):
    minimo = _attr(bot, "PUNTOS_MINIMOS_COMPRA")
    try:
        crit = bot.criterios_compra(dict(precio=1.0, ema200=1.0, ema70=1.0, dist_200=1.0, rsi=50.0, vol_ratio=1.0), "", False)
    except Exception as e:
        raise FichaInvalida(f"no se pueden leer los criterios de COMPRAS: {e}")
    textos = [t for t, _ in crit]
    _exige(bot, "procesar_compra", r"if puntos < PUNTOS_MINIMOS_COMPRA")
    return [
        f"Tras enviar un corte alcista, evalúa {len(textos)} criterios: " + "; ".join(textos) + ".",
        f"Solo publica el análisis largo en el canal de COMPRAS si se cumplen al menos {minimo} de los {len(textos)}.",
        f"Publica como máximo {_attr(bot, 'MAX_COMPRAS_POR_RONDA')} análisis de COMPRAS por ronda.",
        "Es un filtro de calidad aplicado a cortes alcistas ya detectados: no cambia la detección ni predice el resultado.",
    ]


def ficha_rebote(bot):
    accion, cripto = _attr(bot, "CAIDA_REBOTE_ACCION"), _attr(bot, "CAIDA_REBOTE_CRIPTO")
    sobrev = _exige(bot, "detectar_rebote", r"sobreventa = rsi_min <= (\d+)").group(1)
    subida = _exige(bot, "detectar_rebote", r"giro = rsi >= rsi_min \+ (\d+) and").group(1)
    lo, hi = _exige(bot, "detectar_rebote", r"(\d+\.\d+) <= rebote_min <= (\d+)").groups()
    ult = _exige(bot, "detectar_rebote", r"ultimas = df\.tail\((\d+)\)").group(1)
    return [
        f"Vigila activos que han caído al menos un {_n(accion)} % (acciones) o un {_n(cripto)} % (criptomonedas) desde su máximo de 30 días.",
        f"Pide dos cosas más: que el RSI haya llegado a {sobrev} o menos en las últimas {ult} velas (sobreventa) y que ahora haya señales de "
        f"giro: el RSI sube al menos {subida} puntos, la última vela es alcista, el precio recupera la SMA 6 y ha subido entre el {_n(lo)} % "
        f"y el {_n(hi)} % desde el mínimo reciente.",
        f"No repite el aviso del mismo activo hasta pasadas {_attr(bot, 'ENFRIAMIENTO_REBOTE_HORAS')} horas.",
        "Es un aviso de posible rebote, no una señal de compra.",
    ]


def ficha_estocastico(bot):
    a = _exige(bot, "calcular_indicadores", r"rolling\((\d+)\)\.min\(\)").group(1)
    b = _exige(bot, "calcular_indicadores", r"\(c - low_14\) / rango\)\.rolling\((\d+)\)\.mean\(\)").group(1)
    if _src(bot, "detectar_senal").count("stoch") != 1 or "stoch" in _src(bot, "criterios_compra") \
            or "stoch" in _src(bot, "detectar_rebote"):
        raise FichaInvalida("el estocástico ya interviene en alguna decisión")
    return [
        f"Calcula el estocástico %K con ventana de {a} velas suavizado con {b} y lo muestra en cada aviso de corte, volumen y pre-aviso.",
        "El estocástico NO interviene en ninguna decisión: no decide señales, ni COMPRAS, ni rebotes. Es solo información en pantalla.",
    ]


def ficha_tendencia_volatilidad(bot):
    ficha_ema(bot)
    ficha_atr(bot)
    if re.search(r"\batr\b", _src(bot, "detectar_senal").split("atr = _f(")[0]):
        raise FichaInvalida("el ATR ya interviene en la detección de señales")
    c, l, g = _emas(bot)
    return [
        f"La tendencia se mide con las SMA de {c}, {l} y {g} velas (dirección y posición del precio respecto a ellas).",
        "La volatilidad se muestra con el ATR (cuánto suele moverse el precio por vela); el ATR no indica dirección.",
        "El ATR solo se usa para calcular los niveles orientativos de stop y objetivo, no para decidir si hay señal.",
    ]


def ficha_mfe_mae(bot):
    seg = _attr(bot, "_seg")
    if seg is None:
        raise FichaInvalida("el seguimiento no está disponible")
    v = seg.VENTANA_MAX
    if "post[\"Open\"].iloc[0]" not in inspect.getsource(seg.evaluar):
        raise FichaInvalida("la entrada simulada ya no es la apertura de la vela siguiente")
    return [
        f"El seguimiento mide cada señal durante las {v} velas siguientes, tomando como entrada simulada la apertura de la vela siguiente a la señal.",
        "El recorrido a favor (MFE) es lo máximo que el precio se movió a favor de la señal en esa ventana; el recorrido en contra (MAE) es lo máximo que se movió en contra.",
        "El informe semanal muestra las medianas de ambos recorridos por grupo de señales.",
        "Son datos de lo ocurrido en el pasado, calculados sobre velas: no son operaciones ejecutadas.",
    ]


def ficha_miedo_codicia(bot):
    bajo = _exige(bot, "revisar_sentimiento_mercado", r"valor <= (\d+)").group(1)
    alto = _exige(bot, "revisar_sentimiento_mercado", r"valor >= (\d+)").group(1)
    _exige(bot, "revisar_sentimiento_mercado", r"alternative\.me/fng")
    return [
        "Consulta el índice Crypto Fear & Greed (de alternative.me), que va de 0 a 100.",
        f"Avisa en el canal de sentimiento cuando entra en zona de miedo extremo (valor de {bajo} o menos) o de codicia extrema "
        f"(valor de {alto} o más), y como mucho una vez al día mientras siga ahí.",
        "El aviso es informativo: no cambia ninguna señal del radar.",
    ]


def ficha_seguimiento(bot):
    seg = _attr(bot, "_seg")
    if seg is None:
        raise FichaInvalida("el seguimiento no está disponible")
    for nombre in ("seguimiento_ronda", "informe_semanal", "iniciar_seguimiento"):
        _attr(bot, nombre)
    motivos = ", ".join(seg.MOTIVOS[k] for k in ("filtro_diario", "cooldown", "criterios_compras", "limite_por_ronda", "envio_fallido"))
    h = ", ".join(str(x) for x in seg.HORIZONTES)
    return [
        "El bot anota cada señal que envía y también las que detecta pero NO envía, llamadas «señales en sombra», con el motivo "
        f"({motivos}).",
        f"Después mide qué pasó: rentabilidad a {h} velas desde la apertura de la vela siguiente, recorrido máximo a favor y en contra "
        f"durante {seg.VENTANA_MAX} velas, y si el precio tocó antes el stop o el objetivo.",
        "Los resultados de las señales enviadas y de las señales en sombra se cuentan siempre por separado.",
        "Un stop y un objetivo «publicados» son los que salieron en el aviso de Discord; los «teóricos» se calculan con la misma fórmula para "
        "señales que no los publicaron. En ambos casos es una simulación sobre velas, no operaciones ejecutadas.",
        f"Cada domingo a partir de las {seg.HORA_INFORME}:00 (hora de Madrid) publica un informe con las estadísticas.",
        f"Con menos de {seg.MUESTRA_PEQUENA} casos el informe avisa de que el resultado no es concluyente.",
        "El seguimiento solo observa y registra: no cambia la detección ni los avisos.",
    ]


def ficha_general(fragmento, que_no_calcula):
    def _f(bot):
        _sin_nombre(bot, fragmento)
        return [f"RADAR TRULLÁS no calcula ni detecta {que_no_calcula}.",
                "Si aparece en una alerta, es porque el análisis de IA del aviso lo menciona: es una interpretación de la IA, no un dato calculado por el radar."]
    return _f


# ------------------------------------------------------------------------------
# Catálogo
# ------------------------------------------------------------------------------
# prioridad: menor = antes. requiere: ids que deben estar ya explicados (orden pedagógico).
# disparos: eventos que añaden el concepto a la cola ("alerta:TIPO", "alerta:*", "alerta:niveles", "alerta:filtro", "texto:...").
# aviso: frase FIJA (escrita a mano) que siempre acompaña a la explicación, diga lo que diga la IA.
CONCEPTOS = [
    dict(id="sma_tendencia", titulo="¿Qué es una media móvil simple (SMA)?", tipo="radar", categoria="tendencia", prioridad=10,
         requiere=[], disparos=["alerta:*"], contexto=True, ficha=ficha_ema,
         referencia="Una media móvil simple (SMA) es la media aritmética del precio de cierre de las últimas N velas: todas pesan lo mismo, "
                    "así que es más suave y lenta que una exponencial. Una SMA corta reacciona antes y una larga es más lenta.",
         aviso="Una media móvil describe lo que ya ha pasado con el precio; no anticipa lo que hará."),
    dict(id="cruce_alcista_v2", titulo="¿Qué significa un cruce alcista?", tipo="radar", categoria="tendencia", prioridad=20,
         requiere=["sma_tendencia"], disparos=["alerta:CORTE_UP"], contexto=True, ficha=ficha_cruce_alcista,
         referencia="Un cruce alcista de medias ocurre cuando una media rápida pasa por encima de una más lenta: indica que el precio reciente "
                    "se está moviendo por encima del precio de más largo plazo.",
         aviso="Un cruce alcista no garantiza que el precio siga subiendo: a veces es una falsa señal y el precio vuelve a caer."),
    dict(id="cruce_bajista_v2", titulo="¿Qué significa un cruce bajista?", tipo="radar", categoria="tendencia", prioridad=21,
         requiere=["sma_tendencia"], disparos=["alerta:CORTE_DOWN"], contexto=True, ficha=ficha_cruce_bajista,
         referencia="Un cruce bajista de medias ocurre cuando una media rápida pasa por debajo de una más lenta: indica que el precio reciente "
                    "se está moviendo por debajo del precio de más largo plazo.",
         aviso="Un cruce bajista no garantiza que el precio siga cayendo: a veces es una falsa señal y el precio rebota."),
    dict(id="rsi_v2", titulo="¿Qué es el RSI?", tipo="radar", categoria="indicador", prioridad=30,
         requiere=["sma_tendencia"], disparos=["alerta:*"], contexto=True, ficha=ficha_rsi,
         referencia="El RSI (índice de fuerza relativa) es un indicador entre 0 y 100 que compara las subidas y bajadas recientes del precio. "
                    "Valores altos indican que ha subido mucho y valores bajos que ha caído mucho en el periodo reciente.",
         aviso="Un RSI alto o bajo no predice por sí solo un giro: en tendencias fuertes puede mantenerse alto o bajo durante mucho tiempo."),
    dict(id="atr_stop_objetivo", titulo="¿Qué es el ATR y cómo se usan el stop y el objetivo?", tipo="radar", categoria="volatilidad", prioridad=40,
         requiere=["sma_tendencia"], disparos=["alerta:niveles"], contexto=True, ficha=ficha_atr,
         referencia="El ATR (rango verdadero medio) mide la volatilidad: cuánto suele moverse el precio de un activo por vela. Un stop es un "
                    "nivel de precio en el que se acepta que la idea ha fallado y un objetivo es un nivel donde se esperaría salir con ganancia.",
         aviso="Un ATR alto solo indica que el precio se mueve mucho; no significa que vaya a subir. Y un stop o un objetivo orientativos no garantizan nada."),
    dict(id="volumen_inusual", titulo="¿Qué es un volumen inusual?", tipo="radar", categoria="volumen", prioridad=50,
         requiere=["sma_tendencia"], disparos=["alerta:BALLENA"], contexto=True, ficha=ficha_volumen,
         referencia="El volumen es la cantidad negociada en una vela. Un volumen inusual es uno muy superior al habitual en ese momento; "
                    "indica mucha actividad, pero no dice quién compra ni por qué.",
         aviso="Un volumen alto indica actividad, no la intención de nadie: puede deberse a una noticia, a ventas forzadas o a simple ruido."),
    dict(id="preaviso", titulo="¿Qué es un pre-aviso?", tipo="radar", categoria="tendencia", prioridad=60,
         requiere=["cruce_alcista_v2"], disparos=["alerta:PRE_UP", "alerta:PRE_DOWN"], contexto=True, ficha=ficha_preaviso,
         referencia="Un pre-aviso avisa de que dos medias móviles se están acercando y podrían cruzarse pronto. Es una alerta temprana, no una confirmación.",
         aviso="Muchos pre-avisos no terminan en cruce: el precio puede girar y las medias volver a separarse."),
    dict(id="filtro_diario", titulo="¿Qué es un filtro de tendencia diaria?", tipo="radar", categoria="filtro", prioridad=70,
         requiere=["sma_tendencia"], disparos=["alerta:filtro"], contexto=True, ficha=ficha_filtro_diario,
         referencia="Un filtro de tendencia consiste en comprobar la dirección en un plazo más largo (aquí, velas de un día) antes de dar por buena "
                    "una señal de un plazo más corto. Sirve para no ir contra la tendencia grande.",
         aviso="Pasar el filtro no convierte la señal en buena: solo indica que la tendencia de fondo no la contradice."),
    dict(id="criterios_compra", titulo="¿Qué son los criterios de COMPRAS?", tipo="radar", categoria="compras", prioridad=80,
         requiere=["cruce_alcista_v2", "rsi_v2"], disparos=["alerta:COMPRA"], contexto=True, ficha=ficha_criterios_compra,
         referencia="Una lista de criterios es una forma de revisar varias condiciones a la vez antes de dar importancia a una señal. "
                    "Cuantas más se cumplen, más «limpia» es la señal según esas reglas, pero eso no es una predicción.",
         aviso="Cumplir los criterios no hace que una operación sea buena: es un filtro de calidad, no una recomendación ni una predicción."),
    dict(id="rebote", titulo="¿Qué es un posible rebote?", tipo="radar", categoria="tendencia", prioridad=90,
         requiere=["rsi_v2"], disparos=["alerta:REBOTE"], contexto=True, ficha=ficha_rebote,
         referencia="Un rebote es una subida del precio tras una caída fuerte. Puede ser el inicio de una recuperación o solo una pausa dentro de una tendencia bajista.",
         aviso="Una caída fuerte no implica que vaya a haber rebote: el precio puede seguir cayendo («cuchillo cayendo»)."),
    dict(id="estocastico", titulo="¿Qué es el estocástico?", tipo="radar", categoria="indicador", prioridad=95,
         requiere=["rsi_v2"], disparos=["alerta:*"], contexto=True, ficha=ficha_estocastico,
         referencia="El estocástico es un indicador entre 0 y 100 que sitúa el cierre actual dentro del rango de precios de las últimas velas: "
                    "cerca de 100 significa que cierra cerca de su máximo reciente y cerca de 0, de su mínimo reciente.",
         aviso="Como el RSI, un estocástico extremo no anuncia por sí solo un cambio de dirección."),
    dict(id="tendencia_vs_volatilidad", titulo="¿Qué diferencia hay entre tendencia y volatilidad?", tipo="radar", categoria="volatilidad", prioridad=100,
         requiere=["sma_tendencia", "atr_stop_objetivo"], disparos=["auto"], contexto=False, ficha=ficha_tendencia_volatilidad,
         referencia="La tendencia es la dirección general del precio (sube, baja o se mueve de lado). La volatilidad es cuánto se mueve el precio, "
                    "sea hacia arriba o hacia abajo. Un activo puede ser muy volátil sin tener tendencia, y tener tendencia con poca volatilidad.",
         aviso="Mucha volatilidad no implica tendencia alcista ni bajista, y una tendencia clara no implica movimientos pequeños."),
    dict(id="mfe_mae", titulo="¿Qué son el recorrido a favor y en contra (MFE y MAE)?", tipo="radar", categoria="seguimiento", prioridad=110,
         requiere=["atr_stop_objetivo"], disparos=["estado:informe_semanal"], contexto=False, ficha=ficha_mfe_mae,
         referencia="El MFE (excursión máxima favorable) es lo máximo que el precio se movió a favor de una operación o señal; el MAE (excursión máxima "
                    "adversa) es lo máximo que se movió en contra. Ayudan a ver cuánto «aguantó» una señal antes de llegar a donde acabó.",
         aviso="Son medidas de lo que ocurrió en el pasado en un conjunto de señales; no predicen lo que ocurrirá con la siguiente."),
    dict(id="miedo_codicia", titulo="¿Qué es el índice de Miedo y Codicia?", tipo="radar", categoria="sentimiento", prioridad=120,
         requiere=[], disparos=["estado:fng"], contexto=False, ficha=ficha_miedo_codicia,
         referencia="El índice de Miedo y Codicia resume en un número de 0 a 100 el ánimo del mercado de criptomonedas: valores bajos indican miedo y valores "
                    "altos indican codicia o euforia.",
         aviso="El miedo o la codicia extremos pueden durar semanas; el índice por sí solo no marca el momento de comprar ni de vender."),
    # --- conceptos generales: el bot NO los calcula; solo se explican si el análisis de IA de una alerta los menciona
    dict(id="divergencia_rsi", titulo="¿Qué es una divergencia del RSI?", tipo="general", categoria="indicador", prioridad=200,
         requiere=["rsi_v2"], disparos=["texto:diverg"], contexto=False, ficha=ficha_general("diverg", "divergencias"),
         palabras=r"diverg", mencion="divergencia",
         referencia="Hay divergencia cuando el precio y un indicador como el RSI dicen cosas distintas: por ejemplo, el precio marca un máximo más alto "
                    "pero el RSI marca un máximo más bajo. Se interpreta como señal de que el impulso se está debilitando.",
         aviso="Una divergencia puede tardar mucho en resolverse o no resolverse nunca: no es una señal de giro segura."),
    dict(id="ruptura_resistencia", titulo="¿Qué significa una ruptura de resistencia?", tipo="general", categoria="tendencia", prioridad=210,
         requiere=["sma_tendencia"], disparos=["texto:resistencia"], contexto=False, ficha=ficha_general("resisten", "resistencias ni soportes"),
         palabras=r"resistencia|ruptura", mencion="ruptura de resistencia",
         referencia="Una resistencia es un nivel de precio donde las subidas suelen frenarse. Se habla de ruptura cuando el precio lo supera con claridad, "
                    "lo que a veces se interpreta como que el movimiento al alza puede continuar.",
         aviso="Superar un nivel no garantiza que el precio siga subiendo: la ruptura puede resultar falsa."),
    dict(id="falsa_ruptura", titulo="¿Qué es una falsa ruptura?", tipo="general", categoria="tendencia", prioridad=220,
         requiere=["ruptura_resistencia"], disparos=["texto:falsa"], contexto=False, ficha=ficha_general("falsa", "falsas rupturas"),
         palabras=r"falsa ruptura|ruptura falsa|trampa (alcista|bajista)", mencion="falsa ruptura",
         referencia="Una falsa ruptura ocurre cuando el precio supera un nivel importante pero enseguida vuelve por debajo, dejando «atrapados» a quienes entraron "
                    "esperando que la subida continuara.",
         aviso="Una falsa ruptura solo se sabe que lo era después de que ocurra; por eso conviene esperar confirmación y limitar el riesgo."),
    dict(id="tendencia_debilitada", titulo="¿Qué significa una tendencia debilitada?", tipo="general", categoria="tendencia", prioridad=230,
         requiere=["sma_tendencia"], disparos=["texto:debil"], contexto=False, ficha=ficha_general("debil", "una «tendencia debilitada»"),
         palabras=r"(tendencia|impulso|subida|ca[ií]da) (se )?(debilit|agot)|pierde fuerza|perdiendo fuerza|p[eé]rdida de fuerza",
         mencion="tendencia debilitada",
         referencia="Se dice que una tendencia se debilita cuando sigue en la misma dirección pero cada vez con menos fuerza: movimientos más cortos, menos volumen "
                    "o indicadores que ya no acompañan. Puede acabar en un cambio de dirección o en una pausa.",
         aviso="Una tendencia debilitada no implica que se vaya a dar la vuelta: muchas veces solo descansa y continúa."),
]

# Novedades del bot con valor educativo. Se añade una entrada cada vez que se publica una funcionalidad relevante.
# Las de categoría interna NO generan explicación ni llamada a la IA (correcciones, ajustes de rendimiento, etc.).
CATEGORIAS_EDUCATIVAS = {"indicador", "volumen", "filtro", "seguimiento", "tendencia", "volatilidad", "cripto", "bolsa",
                         "sentimiento", "compras"}
CATEGORIAS_INTERNAS = {"interno", "correccion", "rendimiento", "infraestructura"}

NOVEDADES = [
    dict(id="novedad_seguimiento", titulo="Novedad: seguimiento estadístico y señales en sombra", tipo="novedad", categoria="seguimiento",
         prioridad=1, requiere=[], version="2026-12-16-fase1", simbolos=["seguimiento_ronda", "informe_semanal", "iniciar_seguimiento"],
         contexto=False, ficha=ficha_seguimiento,
         referencia="Un seguimiento estadístico consiste en anotar cada señal y comprobar después, con datos, qué ocurrió. Medir también las señales que se descartan "
                    "(señales «en sombra») permite saber si los filtros realmente ayudan o no.",
         aviso="Los resultados describen lo que ocurrió en el pasado con pocas señales al principio; no son una promesa ni predicen lo que ocurrirá."),
    # --- cambios internos: se anotan para que quede constancia, pero NO se explican ---
    dict(id="interno_proteccion_duplicados_informe", titulo="Protección contra duplicados del informe semanal", tipo="novedad", categoria="interno",
         prioridad=2, requiere=[], version="2026-12-16-fase1", simbolos=["informe_semanal"], contexto=False, ficha=None, referencia="", aviso=""),
    dict(id="interno_aviso_actions", titulo="Advertencia visible en GitHub Actions si falla el guardado de datos", tipo="novedad", categoria="infraestructura",
         prioridad=3, requiere=[], version="2026-12-16-fase1", simbolos=[], contexto=False, ficha=None, referencia="", aviso=""),
    dict(id="interno_dependencia_six", titulo="Dependencia six en requirements.txt", tipo="novedad", categoria="correccion",
         prioridad=4, requiere=[], version="2026-12-16-fase1", simbolos=[], contexto=False, ficha=None, referencia="", aviso=""),
]


def todas():
    """Todas las entradas por id."""
    return {e["id"]: e for e in CONCEPTOS + NOVEDADES}
