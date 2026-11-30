ARG PRIORIA_PYTHON_VERSION=3.13
FROM python:${PRIORIA_PYTHON_VERSION}-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ARG PRIORIA_WITH_MODELS=true
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-models.txt ./
COPY models ./models
RUN pip install --no-cache-dir -r requirements.txt
RUN if [ "$PRIORIA_WITH_MODELS" = "true" ]; then \
      if [ ! -f models/requirements-models.lock ]; then \
        echo "Falta models/requirements-models.lock; genéralo al entrenar los modelos."; exit 1; \
      fi; \
      pip install --no-cache-dir -r models/requirements-models.lock; \
    fi
COPY v2 ./v2
COPY prioria ./prioria
COPY scripts ./scripts
EXPOSE 8505
CMD ["uvicorn", "prioria.main:app", "--host", "0.0.0.0", "--port", "8505"]
