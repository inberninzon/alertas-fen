# Alertas FEN · Lluvias y quebradas en el norte

Tablero público con los **avisos de lluvia** y de **activación de quebradas** de SENAMHI para ciudades del norte del Perú (Tumbes, Piura, Lambayeque, La Libertad, Cajamarca y Áncash). Se actualiza solo dos veces al día.

**Página:** https://inberninzon.github.io/alertas-fen/

## Cómo funciona
1. `scripts/actualizar.py` lee la lista de avisos meteorológicos de SENAMHI y se queda con los avisos vigentes y emitidos de lluvia (precipitaciones y lluvia).
2. Si la web de SENAMHI no responde (bloquea IPs de fuera del Perú, como las de GitHub), recorre los números de aviso directamente en el GeoServer público.
3. Por cada aviso descarga los polígonos de cada día desde el GeoServer público de SENAMHI (`idesep.senamhi.gob.pe`).
4. Cruza esos polígonos con las ciudades de `ubicaciones.json` y toma el nivel más alto por ciudad y día:
   - verde: sin peligro especial
   - amarillo: peligro
   - naranja: peligro importante
   - rojo: peligro extremo
5. Suma la lluvia pronosticada en el día (mm y probabilidad) para cada ciudad, desde [Open-Meteo](https://open-meteo.com/) (CC BY 4.0). Es un dato referencial y no oficial: ante cualquier diferencia prevalece el aviso de SENAMHI.
6. Lee el aviso de **activación de quebradas** de SENAMHI para las próximas 24 horas (capa `g_acti_quebrada:view_av_activ_qdra`). A cada ciudad le asigna el nivel más alto entre las quebradas a 10 km o menos de su centro y cuenta las quebradas con aviso en su provincia.
7. Genera `index.html`, `data/alertas.json` y una copia diaria en `data/historico/`.
8. GitHub Actions lo corre hacia las **05:40** y las **17:40** (hora Lima), con corridas de respaldo a las 07:13 y 19:13 por si GitHub retrasa u omite alguna, y GitHub Pages publica la página.

Si SENAMHI no responde, el proceso termina con error y la página conserva la última versión buena.

## Correo de alerta (naranja / rojo)
La corrida de la mañana (05:37) envía un correo solo si alguna ciudad está en naranja o rojo por lluvia (próximos 3 días) o por quebradas (próximas 24 horas). Para activarlo:

1. En la cuenta de Gmail que enviará el correo, activa la verificación en 2 pasos y crea una **contraseña de aplicación** (Cuenta de Google → Seguridad → Contraseñas de aplicaciones).
2. En el repositorio, entra a **Settings → Secrets and variables → Actions → New repository secret** y crea:
   - `SMTP_USER`: el correo de Gmail que envía.
   - `SMTP_PASS`: la contraseña de aplicación.
   - `MAIL_TO`: los destinatarios, separados por coma. Van en copia oculta.
3. Prueba el envío: **Actions → Actualizar alertas → Run workflow**, con «Enviar correo de prueba» marcado.

Mientras no existan los secretos, el paso de correo se omite sin error.

## Forzar una actualización
**Actions → Actualizar alertas → Run workflow.** En local:

```bash
python3 scripts/actualizar.py
```

## Configuración
- Ciudades: `ubicaciones.json`, con el centro público de cada ciudad.
- Tipos de aviso, días a mostrar y si se incluye la llovizna: constantes al inicio de `scripts/actualizar.py`.

Fuente: [SENAMHI – Avisos meteorológicos](https://www.senamhi.gob.pe/?p=aviso-meteorologico). Ante cualquier diferencia prevalece el aviso oficial.
