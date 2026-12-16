# Datos de seguimiento del Radar Trullás

Registro automático de las señales del bot y de lo que ocurrió después. Solo contiene datos de mercado
y de las señales (activo, tipo, vela, precio, EMA, RSI, ATR, volumen relativo, stop, objetivo, resultados).
No contiene claves, tokens ni webhooks. Es informativo: no es asesoramiento financiero.

- senales.jsonl: una línea por señal (estado "enviada" o "sombra" con su motivo).
- resultados.jsonl: rentabilidad a 1, 3, 6, 12 y 24 velas, recorrido máximo y stop/objetivo.
- informes.jsonl: partes del informe semanal ya enviadas.

Los ficheros solo se amplían (nunca se reescriben) y cada línea tiene una clave única.
