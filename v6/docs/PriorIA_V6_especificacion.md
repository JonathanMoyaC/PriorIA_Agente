# PriorIA V6 — especificación inicial

**Estado:** la pestaña de cabina, la inserción del paciente y los tres clasificadores están incluidos en esta copia. Los modelos se entrenaron con una partición aleatoria y se empaquetaron; la ejecución del Docker integrado y su validación temporal/externa siguen pendientes.

## Objetivo

Agregar una interacción paciente–cabina que use datos ingresados durante la sesión, solicite evaluación algorítmica y de validación, y permita que el paciente resultante aparezca en el flujo de la unidad. La pantalla debe mostrar un contador de interacción de hasta cinco minutos y una espera aproximada coherente con el estado de la simulación.

La aplicación es un prototipo académico y no debe usarse para clasificar pacientes reales ni orientar decisiones clínicas.

## Flujo de la pestaña PriorIA

1. **Iniciar interacción.** Crear un identificador aleatorio de episodio; no solicitar nombre ni RUT.
2. **Datos demográficos y llegada.** Solicitar sexo, edad y medio de llegada. Las opciones y codificación deberán coincidir con las columnas y categorías del conjunto de entrenamiento.
3. **Medición y registro clínico simulado.** Mostrar una secuencia animada para temperatura, presión arterial, frecuencia cardiaca, saturación, frecuencia respiratoria, Glasgow, EVA y HGT opcional. Los valores se generan sintéticamente y pueden editarse antes del envío. La frecuencia cardiaca se conserva en el episodio simulado, pero la fuente de entrenamiento consultada no contiene esa variable.
4. **Motivo de consulta.** Permitir texto libre y advertir que no se incluyan identificadores personales.
5. **Enviar para validación.** Ejecutar XGBoost, LightGBM y CatBoost cuando los tres artefactos estén disponibles y sean compatibles. Mostrar cada predicción y un voto 2/3 solo si hay mayoría. Si faltan modelos, no son compatibles o no hay mayoría, no inventar la salida y solicitar categoría manual. La categoría usada requiere validación humana.
6. **Resultado y derivación.** Mostrar la categoría validada y el tiempo proyectado hasta la primera consulta médica. Crear el paciente con un ID aleatorio e incorporarlo a la misma cohorte pareada; el nuevo episodio afecta las cuatro políticas, la animación y los indicadores.

## Regla preliminar para combinar clasificadores

La cabina muestra por separado las predicciones de **XGBoost, LightGBM y CatBoost** y propone mayoría 2/3 solo como sugerencia preliminar. Si no hay mayoría, marca desacuerdo y solicita revisión humana. Aun cuando haya mayoría, la categoría usada debe ser confirmada por una persona.

Esta regla es una propuesta para el prototipo, no una regla clínica validada. Antes de fijarla hay que comparar el voto conjunto en validación y prueba, con sensibilidad por categoría y atención especial a los falsos negativos C1/C2.

## Límite de cinco minutos

El contador es de **tiempo real**, separado de la aceleración del reloj simulado. Comienza al abrir la interacción e incluye ingreso, medición, inferencia y confirmación. El servidor verifica el vencimiento. Si se agota, el episodio sigue pudiendo incorporarse con categoría humana y se deriva por la ruta de triage humano; no se presenta predicción del modelo para esa interacción.

## Espera estimada

La cifra mostrada corresponde a **llegada–primera consulta médica**. V6 captura el minuto simulado al abrir la cabina, inserta el caso en ese instante y vuelve a ejecutar los cuatro brazos sobre la cohorte sintética para proyectar la primera consulta. Esta proyección usa el calendario completo de llegadas sintéticas ya generado para el escenario; no es una lectura de datos clínicos externos ni un cálculo online de la cola abierta. No se recalcula periódicamente mientras el paciente espera.

La pantalla llama al resultado “espera aproximada” y muestra el minuto de simulación desde el que se proyectó. En esta versión el escenario y sus llegadas son sintéticos y deterministas, por lo que muestra un valor puntual del replay y no un intervalo de incertidumbre.

## Integración con el simulador

V5 precalcula la corrida y reproduce las trazas en el navegador. V6 pausa ese reloj al abrir la cabina, captura el minuto y, al confirmar la categoría, vuelve a simular la cohorte con el episodio añadido desde ese minuto. La traza recalculada usa prioridad, disponibilidad, abandono y asignación del agente. Después, la animación reanuda desde el ingreso del nuevo episodio. Es una reproducción contrafactual integrada al escenario, no un motor de eventos que permanezca activo en el servidor durante la interacción.

## Modelos y artefactos

Se dispone de la pestaña `Datos2018_Urgencia` con `CAT`, `MOTIVO_CONSULTA`, `PAC_EDAD`, `SEXO`, `MEDIO`, `PRESION`, `TEMPERATURA`, `SATO2`, `FR`, `GLASGOW`, `EVA` y `HGT`. El notebook `PriorIA_3_modelos_multimodal_Datos2018.ipynb` lee solo esas columnas más `ID_PACIENTE`, que se reserva para agrupar visitas al separar entrenamiento y prueba. El identificador nunca se usa como predictor ni se exporta. El notebook opera en memoria de Colab y el paquete de modelos no contiene registros, textos clínicos ni la base de entrenamiento. Este uso está limitado al prototipo académico acordado; no se incorpora la base al ZIP del proyecto ni se comparte.

El notebook limpia y normaliza variables, parsea presión arterial y filtra episodios adultos C1–C5. Usa TF-IDF para el texto español, variables categóricas para sexo y medio de llegada, e imputación numérica con indicadores de faltantes. El holdout 80/20 se agrupa por persona con `StratifiedGroupKFold`. El reentrenamiento ya se ejecutó y sus tres `.pkl`, metadatos, lock de versiones y métricas agregadas se integraron en este paquete. Las variables efectivamente usadas son motivo, sexo, edad, medio de llegada, temperatura, presión sistólica y diastólica, saturación, frecuencia respiratoria, Glasgow y EVA. HGT no alcanzó el umbral de cobertura del 20%; la fuente no contiene frecuencia cardiaca.

El endpoint recibe el formulario completo y selecciona, para cada artefacto, las variables declaradas en sus metadatos. Bajo cada predicción, la interfaz expone esa lista. Los PKL incluidos son multimodales; no son la línea base de texto anterior.

La aplicación carga los tres `.pkl`, verifica las versiones de paquetes y Python mayor/menor, muestra cada salida y propone mayoría 2/3 solo si al menos dos predicciones coinciden. Si faltan modelos, son incompatibles o discrepan, deriva la decisión a validación humana. En un holdout agrupado por paciente de 13.543 episodios, XGBoost obtuvo exactitud 0,778 y Macro-F1 0,505; LightGBM 0,784 y 0,511; CatBoost 0,751 y 0,482. El voto cubrió 99,8% y alcanzó exactitud 0,774 en casos cubiertos (0,773 contando desacuerdos como no resueltos). LightGBM obtuvo el mejor resultado en exactitud y Macro-F1; CatBoost tuvo mayor balanced accuracy (0,643) y recall C1 (0,700) y C5 (0,600). La mayoría se mantiene como sugerencia preliminar y requiere validación humana. Los resultados son de un holdout agrupado de la misma fuente, no validación temporal, externa ni clínica.

El notebook genera métricas del holdout por modelo y para el voto: exactitud, balanced accuracy, Macro-F1, sensibilidad por categoría, matriz de confusión, cobertura y exactitud del voto cuando hay mayoría. Deben revisarse especialmente sensibilidad C1/C2 y los falsos negativos. El holdout aleatorio no sustituye la validación temporal o externa. La predicción es preliminar y siempre requiere validación humana; no está validada para uso clínico.

## Privacidad y presentación

- No pedir nombre, RUT, teléfono ni otros identificadores.
- Mantener la interacción solo en memoria durante la demo y no escribir el motivo de consulta en trazas de diagnóstico.
- Usar un ID aleatorio del episodio.
- Etiquetar signos vitales simulados y predicciones como datos de demostración.
- Mostrar un aviso persistente: “Prototipo académico; no usar para atención real”.

## Decisiones acordadas

1. Los signos vitales y escalas clínicas se simulan y luego son editables; HGT es opcional.
2. El episodio incorporado modifica la cohorte, recursos, indicadores y animación.
3. Se muestran las tres predicciones; el voto 2/3 es preliminar y requiere validación humana.

## Alcance técnico pendiente

- Verificar en Docker la carga de los artefactos multimodales y revisar sensibilidad por categoría, especialmente C1/C2 y C5; una evaluación temporal o externa queda pendiente.
- Medir de forma explícita el aporte de la cabina y la clasificación frente a flujo tradicional; V6 aún necesita validación funcional en el equipo destino.
- Una versión posterior puede sustituir la reproducción contrafactual por un motor de eventos persistente y recalcular el pronóstico de espera conforme cambie el estado de cola.

## Base recuperada

La carpeta de trabajo parte del paquete Docker V5.1 disponible. La última corrección local del árbol de búsqueda no estaba dentro de ese ZIP; se ha reincorporado a esta copia V6, junto con las velocidades ×80/×120 y la ubicación del reloj sobre el árbol.
