FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN --mount=type=secret,id=pip_ca --mount=type=cache,target=/root/.cache/pip \
    if [ -f /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi; \
    pip install --timeout 120 -r requirements.txt
COPY tools/keycloak_sdk.py tools/
RUN --mount=type=secret,id=pip_ca python tools/keycloak_sdk.py
COPY tools/maplibre_sdk.py tools/
RUN --mount=type=secret,id=pip_ca python tools/maplibre_sdk.py
COPY app/map.mjs app/analytics.mjs vendor/
COPY app/*.py app/*.html app/schema.sql app/
COPY alembic.ini .
COPY migrations/ migrations/
COPY data/sources.json data/
COPY tools/fcsc_rainfall.py tools/
COPY data/reviews/fcsc-rainfall-2024.json data/reviews/
RUN chmod -R a+rX app vendor data
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000","--no-access-log"]
