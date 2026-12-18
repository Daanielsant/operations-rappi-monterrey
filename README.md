# Caso técnico Rappi: Sistema de alertas operacionales con AI

Diagnóstico de saturación en Monterrey (14 zonas, marzo 2024), motor de alertas por lluvia y agente que las envía a Telegram.

```
caso-tecnico-rappi/
├── data/                      # rappi_delivery_case_data.xlsx
├── modulo1_diagnostico/       # Notebook + visualizaciones
├── modulo2_motor_alertas/     # Motor de decisión (clima, reglas, alertas.db)
├── modulo3_agente_telegram/   # API del motor + prompt + flujo n8n (Groq + Telegram)
├── requirements.txt
└── README.md
```

## Instalación

Requiere Python 3.11 y Node.js 22 (para n8n).

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Todos los comandos se corren desde la raíz con el entorno activado. No hay archivo `.env`: Open-Meteo no pide clave y las de Groq y Telegram se cargan solo en n8n.

Pruebas (no usan internet):

```bash
python -m pytest modulo2_motor_alertas/tests modulo3_agente_telegram/tests
```

## Módulo 1: Diagnóstico

Abrir `modulo1_diagnostico/modulo-uno-analisis-de-datos.ipynb`, elegir el kernel de `.venv` y ejecutar todas las celdas. Para regenerar las gráficas en PNG (`modulo1_diagnostico/visualizaciones/`) sin abrir el notebook:

```bash
python modulo1_diagnostico/exportar_visualizaciones.py
```

## Módulo 2: Motor de alertas

```bash
python modulo2_motor_alertas/motor.py --alertas     # lluvias que alertan en 7 días, programadas 3 h antes
python modulo2_motor_alertas/motor.py --historial   # alertas programadas y enviadas (alertas.db)
python modulo2_motor_alertas/motor.py --zonas       # elegir una zona y ver su detalle hora por hora
python modulo2_motor_alertas/motor.py --reiniciar   # vaciar alertas.db para repetir una demo
```

**Por qué Open-Meteo:** da la lluvia horaria en mm/h (la misma unidad del dataset, sin conversiones), acepta las 65 coordenadas de las zonas en una sola llamada y no pide API key, así que cualquiera lo reproduce sin registrarse.

## Módulo 3: Agente AI + Telegram

```
n8n cada hora → API del motor (programa y entrega las alertas que vencen)
             → Groq redacta el mensaje → mapa de la zona → Telegram → se marca como enviada
n8n a las 7:00 → resumen del día anterior → Telegram
```

El motor calcula todos los números; el LLM solo los redacta. Si Groq falla, se envía el mensaje que arma la API con el mismo formato.

**API adicional para el mapa:** cada alerta llega con una imagen de la zona dibujada sobre un mapa de calles. Los polígonos salen de `ZONE_POLYGONS`; el fondo es Esri World Gray Canvas (mapa 2D en gris, sin API key), descargado con la librería `contextily`. Si no hay internet, la imagen sale igual con solo los polígonos.

### 1. Levantar el sistema (2 terminales)

```bash
# Terminal 1: API del motor
uvicorn --app-dir modulo3_agente_telegram api:app --port 8000 --reload

# Terminal 2: n8n (abre http://localhost:5678)
npx n8n@2.35.7        # última versión compatible con Node 22
```

### 2. Credenciales que cada persona debe crear

El repositorio no trae claves. Antes de configurar n8n hay que conseguir tres datos:

| Dato | Cómo obtenerlo |
|---|---|
| **API key de Groq** | Crear una cuenta gratuita en [console.groq.com](https://console.groq.com), entrar a *API Keys* → *Create API Key* y copiar la clave (empieza con `gsk_`; solo se muestra una vez). |
| **Token del bot de Telegram** | En Telegram, abrir `@BotFather`, enviar `/newbot`, elegir nombre y usuario del bot, y copiar el token que entrega. |
| **ID del canal de Telegram** | Crear un canal y agregar el bot como administrador con permiso *Publicar mensajes*. Si el canal es público, el ID es `@nombre_del_canal`. Si es privado: publicar un mensaje en el canal, abrir `https://api.telegram.org/bot<TOKEN>/getUpdates` y copiar el `id` de `channel_post.chat` (empieza con `-100`). |

### 3. Configurar n8n (una vez, o cada vez que se importa el flujo)

1. Menú → *Import from File* → `modulo3_agente_telegram/workflow_n8n.json`.
2. Nodo **Groq (gpt-oss-120b)**: *Credential* → *Create new* → pegar la **API key de Groq**.
3. Nodos **Enviar a Telegram** y **Enviar resumen**: *Credential* → *Create new* → pegar el **token del bot**; en el campo *Chat ID* reemplazar `REEMPLAZAR_CON_TU_CHAT_ID` por el **ID del canal**.
4. **Publish** para que corra solo cada hora.

### 4. Demo en vivo

1. `python modulo2_motor_alertas/motor.py --historial --reiniciar` para empezar desde cero.
2. `python modulo2_motor_alertas/motor.py --alertas` para ver las horas de envío programadas.
3. En n8n, llenar **Reloj simulado** con una de esas horas (por ejemplo `2026-12-20 10:00`) y ejecutar **Demo en vivo**: llegan al canal las alertas cuya hora de envío ya pasó.
4. Para el resumen diario, llenar **Reloj del resumen** con las 7:00 del día siguiente (por ejemplo `2026-12-21 07:00`).

## Costo estimado de API (Groq)

Con el plan gratuito de Groq el costo es **USD 0**. Modelo: `openai/gpt-oss-120b`.

Uso promedio medido en 11 llamadas reales desde n8n:

| Por mensaje | Tokens promedio | Rango |
|---|---|---|
| Entrada (prompt + datos de la alerta) | 1,382 | 1,140 a 2,587 |
| Salida (mensaje + razonamiento interno del modelo) | 919 | 608 a 1,273 |
| **Total** | **~2,300** | |

- Se llama al LLM **una vez por mensaje**, no por zona: si varias zonas comparten la misma franja van en un solo mensaje (hasta 4 zonas). El resumen diario no usa el LLM.
- Un día con 14 alertas sueltas, el peor caso, usa unos 32,000 tokens.
- **Límite del plan gratuito:** 8,000 tokens por minuto, unos 3 mensajes por minuto. Si se pasa, n8n reintenta 3 veces cada 5 s y, si aun así falla, envía el mensaje de respaldo, así que la alerta no se pierde.
- **Si se pasara al plan pago:** con la tarifa on-demand del modelo (USD 0.33 por millón de tokens de entrada y USD 0.71 por millón de salida, [console.groq.com/docs/models](https://console.groq.com/docs/models)), cada mensaje costaría unos USD 0.0011. El peor día, con 14 mensajes, costaría unos USD 0.016.
