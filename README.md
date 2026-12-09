# Archivo de Vinilos

Aplicación web autohospedada en Flask + Gunicorn para gestionar una colección de vinilos, lista de deseos, préstamos, portadas, reseñas y enlaces públicos de solo lectura.

## Despliegue rápido con Docker Compose

1. Copia el archivo de entorno de ejemplo y añade tu token de Discogs (opcional):
   cp .env.example .env

2. Levanta el servicio:
   docker compose up -d --build

3. Abre http://<IP_DEL_SERVIDOR>:8092 en el navegador.

## Notas de configuración

- Persistencia: los datos se guardan en ./data (mapeado a /app/data).
- Muestras de audio (opcional): monta tu carpeta de música en /music:ro dentro de docker-compose.yml para reproducir pistas de muestra.
