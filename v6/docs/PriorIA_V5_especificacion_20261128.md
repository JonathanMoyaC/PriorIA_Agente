# PriorIA V5.1: especificación y alcance

**Estado:** V5.1 integra una política experimental de reasignación temporal de enfermería y conserva las cuatro políticas pareadas. Incluye aplicación FastAPI, interfaz Canvas y paquete Docker Compose.

## 1. Agente y decisiones

PriorIA actúa en dos niveles. El planificador en haz forma lotes de asignaciones paciente–médico/box factibles. Un controlador de capacidad habilita préstamos temporales de enfermería de triage a atención solo en el cuarto brazo. La reasignación no forma ramas dentro del haz: es una acción de coordinación separada, auditable en la traza. Así se puede medir su contribución sin confundirla con la búsqueda.

En cada despacho el agente observa prioridad, espera, compatibilidad, médicos/boxes, cupos de enfermería y el estado de triage. La búsqueda vuelve a planificar ante nuevos eventos del sistema. C1 conserva despacho dedicado a reanimación.

## 2. Búsqueda en haz

Cada nodo representa una secuencia parcial de asignaciones paciente–médico/box dentro del despacho actual. Cada nivel añade una asignación; la profundidad H queda limitada por la cola y recursos en ese instante, no representa minutos futuros. El haz retiene hasta B secuencias por nivel.

La búsqueda conserva prioridad estricta **C1 → C2 → C3 → reevaluación → C4 → C5**, genera pares factibles y exige que una reevaluación vuelva al médico y box de la consulta inicial. Primero maximiza el número de asignaciones factibles del lote; luego la utilidad acumulada; finalmente favorece menor carga médica máxima y menor carga cuadrática. La utilidad combina espera acumulada normalizada y riesgo sintético de abandono al 50% cada uno. Ese riesgo es una hipótesis del simulador, no una predicción clínica validada.

Los médicos mantienen su box asociado y la compatibilidad por especialidad es estricta. La dotación fija de enfermería de atención acepta cualquier entero positivo; triage se mantiene entre 1 y 3 enfermeras.

## 3. Política de enfermería flexible

La interfaz configura un umbral de utilización de atención entre 50% y 90%; 65% es el valor inicial. La utilización se calcula como minutos de enfermería de atención ocupada sobre la capacidad disponible, dentro de una ventana móvil completa de 15 minutos.

Al alcanzar o superar el umbral, el cuarto brazo habilita el préstamo de una enfermera de triage ociosa cuando hay trabajo esperando en atención. La reasignación solo ocurre si no hay pacientes en cola para PriorIA o triage humano, no hay C1 pendiente y puede conservarse al menos una enfermera libre en triage. La enfermera prestada vuelve al terminar esa tarea; el simulador no interrumpe una atención en curso. El controlador se suspende si vuelve a aparecer demanda de triage o C1 y, en ausencia de esa demanda, se desactiva si la utilización cae bajo el umbral menos 15 puntos porcentuales.

Cada activación, suspensión y préstamo queda registrado con minuto, utilización observada, umbral, tarea y paciente. La comparación informa el número de préstamos. El árbol sigue mostrando las decisiones paciente–médico/box; un panel sincronizado presenta el estado y los préstamos de enfermería. El gráfico de recursos humanos separa la utilización de enfermería fija de atención del trabajo prestado desde triage. No se modelan tiempos de traslado, pausas ni traspasos de tareas. Son supuestos experimentales.

## 4. Comparación pareada

La interfaz ejecuta cuatro brazos:

| Política | Flujo de ingreso | Despacho de atención | Reasignación triage→atención |
|---|---|---|---|
| Sin PriorIA | Admisión y triage humano | Reactivo por prioridad/FIFO | No |
| PriorIA reactivo | Adopción PriorIA configurable; resto humano | Reactivo por prioridad/FIFO | No |
| PriorIA + haz | Igual ruta de ingreso del brazo reactivo | Búsqueda en haz | No |
| PriorIA + haz flexible | Igual ruta de ingreso del brazo reactivo | La misma búsqueda en haz | Sí, según umbral |

Los cuatro brazos usan la misma cohorte, llegadas, perfiles, dotación inicial y sorteos paciente-específicos. Las rutas de ingreso difieren según adopción PriorIA.

Los contrastes separan los efectos: **reactivo − tradicional** mide el efecto del flujo de entrada; **haz − reactivo** mide el aporte incremental de la búsqueda; **haz flexible − haz** mide el aporte incremental de compartir enfermería. La tabla incluye llegada a primera consulta, espera total, LOS, abandono, P90, porcentaje consultado, número de préstamos y tiempo de cómputo.

## 5. Interfaz y ejecución

La pestaña **Agente** muestra el reloj, controles de reproducción, B/H, supuestos de servicio y umbral de apoyo. El árbol se sincroniza con el brazo de haz seleccionado y el panel de enfermería muestra la activación y préstamos del brazo flexible. Los botones de ejecución de la barra lateral y de Agente llaman la misma comparación de cuatro políticas.

Docker Compose publica la aplicación en `http://localhost:8505`. La versión de API es `5.1.0`.

## 6. Supuestos y alcance

Las llegadas, categorías, duraciones y abandono son supuestos sintéticos no calibrados para una unidad local. El umbral inicial de 65% no se considera óptimo ni validado. La decisión de reasignación depende de las reglas del simulador y de la reserva mínima de triage. Los resultados deben evaluarse con varias semillas, niveles de demanda y dotaciones; una corrida pareada sirve para explorar el mecanismo, no para generalizar un beneficio clínico.

La enfermería de atención se configura como capacidad agregada y puede ser mayor que tres. La regla de apoyo temporal usa la dotación de triage disponible que exceda su reserva; no crea profesionales adicionales. El agente no asigna una enfermera nominal a cada paciente.

## 7. Verificación

Se valida la aceptación de dotaciones de atención mayores a tres, se mantiene el rango 1–3 para triage y se comprueba que el endpoint de comparación genere las cuatro políticas, las trazas de búsqueda y eventos de reasignación para el cuarto brazo. Los resultados por umbral deben interpretarse como pruebas exploratorias con supuestos sintéticos.

## Referencias conceptuales

- Russell, S. y Norvig, P. *Artificial Intelligence: A Modern Approach*, 4.ª ed.: agente basado en modelo y utilidad (§2.4), búsqueda en haz (§3.5.5) y búsqueda en línea (§4.5).
- *Proyecto Semestral 2026: Diseño y construcción de un agente de IA*: estado perceptual, ciclo percepción–acción, acciones auditables y comparación con líneas base.
