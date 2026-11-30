# Modelos multimodales de clasificación de PriorIA V6

Esta versión incluye los artefactos `prioria_xgboost.pkl`, `prioria_lightgbm.pkl` y `prioria_catboost.pkl`, junto con sus metadatos, el lock de dependencias y métricas agregadas. Los modelos usan texto, variables demográficas y signos vitales; HGT quedó fuera por cobertura insuficiente y la fuente no contiene frecuencia cardiaca.

El holdout fue agrupado por paciente. Los PKL no incluyen registros exportados, identificadores ni textos de pacientes; la base de entrenamiento no forma parte del repositorio. Las métricas son de evaluación interna agrupada, no una validación temporal ni externa.

El prototipo requiere validación humana y no está validado para atención clínica.
