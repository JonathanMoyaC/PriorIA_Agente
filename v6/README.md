# PriorIA V6

V6 integra la simulación pareada, el agente de búsqueda y una cabina interactiva. El caso ingresado puede incorporarse a los cuatro recorridos, con animación e indicadores.

La versión 6.0.1 normaliza la salida multicategoría de CatBoost antes de convertirla a C1–C5. También conserva los registros técnicos de carga e inferencia para diagnosticar errores sin incluir el payload del paciente en el mensaje de la aplicación.

## Clasificadores multimodales

El paquete incluye XGBoost, LightGBM y CatBoost reentrenados con texto, sexo, edad, medio de llegada, temperatura, presión sistólica y diastólica, saturación, frecuencia respiratoria, Glasgow y EVA. HGT quedó fuera por cobertura insuficiente; la fuente tampoco contiene frecuencia cardiaca. Los artefactos declaran sus variables en metadatos, y la pantalla muestra las entradas efectivamente usadas por cada modelo.

La partición de prueba se agrupó por paciente: 56.295 episodios de entrenamiento y 13.543 de prueba (35.191 y 8.723 pacientes, respectivamente). Las métricas son de un holdout interno agrupado, no una validación temporal ni externa.

| Modelo | Exactitud | Balanced accuracy | Macro-F1 | Recall C1 | Recall C2 | Recall C5 |
|---|---:|---:|---:|---:|---:|---:|
| XGBoost | 0,778 | 0,611 | 0,505 | 0,567 | 0,568 | 0,453 |
| LightGBM | 0,784 | 0,591 | 0,511 | 0,522 | 0,575 | 0,347 |
| CatBoost | 0,751 | 0,643 | 0,482 | 0,700 | 0,538 | 0,600 |

LightGBM obtuvo la mayor exactitud y Macro-F1; CatBoost, la mayor balanced accuracy y recall de C1 y C5. El voto 2/3 tuvo cobertura de 99,8% y exactitud de 77,4% entre casos con mayoría (77,3% contando los desacuerdos como no resueltos), por debajo de LightGBM en exactitud. Por eso se presenta como sugerencia y siempre requiere validación humana. El recall de C1/C2 y la matriz de confusión deben interpretarse junto con las métricas globales; estos modelos no están validados para uso clínico.

Los tres artefactos `.pkl` están incluidos en este repositorio, dentro de `models/`, junto con sus metadatos, el lock de dependencias y métricas agregadas. Así, la profesora puede ejecutar la demo completa sin descargar modelos aparte. El entrenamiento se reproduce con [PriorIA_3_modelos_multimodal_Datos2018.ipynb](notebooks/PriorIA_3_modelos_multimodal_Datos2018.ipynb), que lee desde Google Sheets solo las columnas necesarias, agrupa por paciente y exporta modelos y métricas agregadas; **no exporta registros, identificadores ni textos clínicos**. La base de entrenamiento no forma parte del repositorio. La línea base de texto anterior se conserva en [PriorIA_3_modelos_texto_espanol.ipynb](notebooks/PriorIA_3_modelos_texto_espanol.ipynb).

## Ejecutar con Docker Desktop en Windows

1. Instala Docker Desktop y espera a que el motor indique que está iniciado.
2. En GitHub, selecciona **Code → Download ZIP** y descomprime el repositorio.
3. En PowerShell, entra a la carpeta `v6` del repositorio (ajusta la ruta si lo guardaste en otra ubicación) y verifica que `docker --version` responda:

   ```powershell
   cd .\PriorIA_Agente-main\v6
   docker --version
   ```

4. Construye e inicia la aplicación con los clasificadores habilitados:

   ```powershell
   docker compose up --build
   ```

   El paquete usa Python 3.13 para coincidir con la versión registrada al serializar los modelos y el lock instala las dependencias exactas.
5. Abre <http://localhost:8505>. Ejecuta una comparación pareada en **Agente** o **Simulación**, luego abre **PriorIA** e inicia la interacción.
6. Para cerrar, presiona `Ctrl+C` y ejecuta `docker compose down`.

Si el puerto 8505 está ocupado, selecciona otro: 

```powershell
$env:PRIORIA_V6_PORT = "8506"
docker compose up --build
```

Luego abre <http://localhost:8506>.

## Diagnóstico de errores de modelos

Si un modelo falla al cargar o predecir, reproduce el error y consulta el log del servicio:

```powershell
docker compose logs --tail=150 prioria-v6
```

El servicio registra el modelo, la etapa con error y la excepción técnica. Sus mensajes no agregan el motivo de consulta ni el payload de ingreso.

Para cambiar Python, define `PRIORIA_PYTHON_VERSION` al mismo major/minor mostrado en los metadatos antes de reconstruir. Para ejecutar sin los clasificadores, establece `$env:PRIORIA_WITH_MODELS = "false"`.

## Recorrido de la pestaña PriorIA

1. Carga primero una simulación comparativa para tener un escenario y reloj.
2. En **PriorIA**, inicia la interacción: el contador usa cinco minutos reales, independiente de la velocidad del simulador.
3. Ingresa sexo, edad y medio de llegada; las mediciones simuladas incluyen temperatura, presión, pulso, frecuencia respiratoria, saturación, Glasgow y EVA; HGT puede quedar sin registro. Puedes corregir los valores. Describe el motivo sin información identificatoria.
4. Pulsa **Enviar para validación**. Cada artefacto usa las variables indicadas en sus metadatos; bajo cada salida la interfaz muestra cuáles. La pantalla presenta las tres categorías y el voto preliminar; confirma la categoría antes de incorporar el episodio.

## Alcance de la demo

La categoría predicha es una ayuda experimental. No es una clasificación clínica validada y no debe usarse para orientar atención real. La simulación no reemplaza una evaluación clínica.
