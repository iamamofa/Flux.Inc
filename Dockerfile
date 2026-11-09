FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements-runtime.txt ./
RUN python -m pip install --no-cache-dir -r requirements-runtime.txt

RUN groupadd --system flux && useradd --system --gid flux --home-dir /app flux
COPY --chown=flux:flux manage.py ./
COPY --chown=flux:flux inventory_system ./inventory_system
COPY --chown=flux:flux inventory ./inventory
COPY --chown=flux:flux control ./control
COPY --chown=flux:flux templates ./templates
COPY --chown=flux:flux static ./static

# Static files need no production credentials or database during image creation.
# The temporary key is used only by this command, never by the running service.
RUN FLUX_DEBUG=false \
    FLUX_SECRET_KEY=collectstatic-build-only-key-not-a-runtime-secret \
    DJANGO_SETTINGS_MODULE=inventory_system.settings \
    python manage.py collectstatic --noinput

ENV DJANGO_SETTINGS_MODULE=inventory_system.settings_cloudflare
USER flux
EXPOSE 8080

# Apply migrations separately before release; do not race them on container starts.
CMD ["gunicorn", "inventory_system.wsgi:application", "--bind", "0.0.0.0:8080", "--workers", "2", "--timeout", "60", "--access-logfile", "-", "--error-logfile", "-"]
