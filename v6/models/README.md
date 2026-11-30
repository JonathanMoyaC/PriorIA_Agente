# Artefactos de modelos PriorIA V6

Este repositorio conserva los metadatos, métricas agregadas y el lock de dependencias, pero no versiona los archivos serializados `.pkl`. Los modelos se entrenaron con datos hospitalarios no públicos y sus artefactos se entregan por separado para mantenerlos fuera del repositorio público. No subas aquí los PKL ni la base de entrenamiento sin autorización específica.

Para habilitar la inferencia, copia desde el paquete de modelos autorizado estos archivos a esta carpeta:

- `prioria_xgboost.pkl`
- `prioria_lightgbm.pkl`
- `prioria_catboost.pkl`

Los metadatos JSON incluidos describen las variables de cada clasificador y las métricas de evaluación agrupada. Sin los PKL, la aplicación puede ejecutarse para usar la simulación; define `PRIORIA_WITH_MODELS=false` antes de construir Docker. El prototipo requiere validación humana y no está validado para atención clínica.
