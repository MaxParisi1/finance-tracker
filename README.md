# Finance Tracker

Bot de Telegram + web app para seguimiento de finanzas personales.

El proceso del bot (`finance-bot`) hace dos cosas: atiende Telegram y corre los
pollers de Gmail que auto-registran los gastos. Aunque no se use el chat, el
servicio tiene que estar corriendo.

---

## Dependencias del servidor

El bot corre con systemd sobre el venv, sin Docker. Además de `bot/requirements.txt`
hace falta un paquete de sistema:

```bash
sudo apt install poppler-utils   # lo necesita pdf2image para el fallback visión del parser BBVA
```

---

## Variables de entorno del LLM

Las tareas automáticas (parseo de emails bancarios, categorización, matching de
recurrentes) usan proveedores con free tier permanente, en cadena. Hoy corre sólo
con Groq; el segundo eslabón está cableado pero dormido, y se activa seteando la
variable — no hace falta tocar código:

```bash
GROQ_API_KEY=...        # primario   — https://console.groq.com
OPENROUTER_API_KEY=...  # secundario — https://openrouter.ai  (opcional, hoy sin setear)
```

Opcionalmente `GROQ_MODEL` / `OPENROUTER_MODEL` para pisar los modelos por defecto.

Las fotos y los PDFs escaneados se leen con un segundo modelo de Groq que acepta
imágenes (`qwen/qwen3.8-27b`, también free tier; se pisa con `GROQ_VISION_MODEL`).
Solo transcribe el texto: de qué servicio es el documento lo decide el mismo
código que lee los PDFs. No tiene proveedor de respaldo: si Groq lo da de baja,
el bot contesta que no pudo leer la imagen y el smoke test avisa qué modelo falta.

Límites del free tier de Groq sobre `openai/gpt-oss-120b`: 30 req/min, 1.000
req/día, 8.000 tokens/min, 200.000 tokens/día. El único que se puede llegar a
tocar es el de tokens por minuto, si entra un lote grande de emails de golpe; da
429, que es transitorio, así que esos emails quedan sin leer y se reprocesan en el
ciclo siguiente.

⚠️ Los proveedores dan de baja modelos sin aviso: Groq retiró toda la familia
Llama 3.3 en agosto de 2026 y los pollers empezaron a fallar con 404. Si ves
errores de parseo, correr `python -m bot.llm_client` para ver qué modelos siguen
vivos y ajustar el default.

Cerebras se descartó: en julio de 2026 cambió su free tier por un trial de USD 5
que vence a los 30 días.

No hay ninguna dependencia de la API de Gemini: su free tier quedó en ~5
requests/día y el fallback pasó a exigir prepago. `GOOGLE_API_KEY` y
`GOOGLE_API_KEY_PAID` ya no se usan y se pueden borrar del `.env`.

⚠️ Las credenciales de **Gmail** (`GMAIL_*`) y **Drive** (`DRIVE_*`,
`GOOGLE_DRIVE_ROOT_FOLDER_ID`) son otra cosa: son OAuth de Workspace, no de IA.
Sin ellas no hay emails que leer ni dónde archivar. No tocarlas.

Para verificar que las keys andan y que los modelos configurados existen:

```bash
python -m bot.llm_client
```

---

## Día a día

### Conectarse al servidor

```bash
oracle
```

---

### Deployar cambios en el bot

```bash
deploy-bot
```

### Sincronizar .env local al servidor

```bash
sync-env
```

Copia `bot/.env` local al servidor y reinicia el bot automáticamente.

---

### Ver logs

```bash
# En el servidor — logs en vivo
sudo journalctl -u finance-bot -f

# Últimas 100 líneas
sudo journalctl -u finance-bot -n 100

# Logs de hoy
sudo journalctl -u finance-bot --since today
```

---

### Comandos del servicio

```bash
sudo systemctl status finance-bot    # ver estado
sudo systemctl restart finance-bot   # reiniciar
sudo systemctl stop finance-bot      # parar
sudo systemctl start finance-bot     # iniciar
```

---

### Copia de seguridad

El plan gratis de Supabase no hace backups. El bot arma uno por día, desde las
4:00, y lo sube a la carpeta privada **Copias de seguridad** de Google Drive.
Quedan los últimos 30 días y la primera copia de cada mes. Si falla, avisa por
Telegram y reintenta cada media hora.

Para recuperarla en una base nueva y vacía de Supabase:

1. Bajar el ZIP de Drive y descomprimirlo.
2. Aplicar en orden los `.sql` de `migraciones/`, salvo los `.down.sql`.
3. Cargar los datos (se niega si la base ya tiene gastos):

   ```bash
   PYTHONPATH=. bot/.venv/bin/python bot/restaurar_backup.py copia.zip "postgresql://..."
   ```

4. Subir los PDF de `archivos/` al bucket `resumenes`, con la misma ruta.

---

### Deployar cambios en la web

La web se deploya automáticamente en Vercel al hacer push a `main`.

```bash
git push  # Vercel detecta los cambios y deploya solo
```
