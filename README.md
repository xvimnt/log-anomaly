# log-anomaly

Modelo de machine learning que detecta anomalias en los logs de produccion (Sumo Logic)
de todos los proyectos y avisa en Microsoft Teams.

## Como funciona

```
Sumo Logic ──(Search Job API)──> datos agregados cada 5 min ──> modelo ──> ¿anomalia? ──> Teams
     │                                                            ▲
     └── 6 meses de historia ──> entrenamiento mensual ───────────┘
```

- **No se bajan logs crudos.** Sumo agrega cada 5 min (conteos, errores, latencia) y solo eso se descarga.
- **Una query por tipo de log, no por proyecto.** Los proyectos nuevos entran solos.
- **Reentrenamiento mensual** con los ultimos 6 meses, porque los proyectos y sus logs cambian.
  La descarga es incremental: cada mes solo se baja el mes nuevo.
- **Solo logs de aplicacion.** Se excluyen los del sistema operativo (varlogs, event/security logs de Windows, hostmetrics).

## Queries (`queries/`)

| Archivo | Que saca | Proyectos |
|---|---|---|
| `http_counts.sumo` | requests, 4xx, 5xx por proyecto/host | todos los que tienen Apache o Nginx (~19) |
| `http_latency.sumo` | latencia p50/p95/p99/max en ms | los que registran tiempo de respuesta |
| `ci_levels.sumo` | lineas por nivel (ERROR/WARNING/NOTICE) | apps PHP/CodeIgniter (~9) |
| `app_loglevel.sumo` | lineas por `_loglevel` | rabbitmq, integration-py, mmint, stella-cai, notify, ... |
| `source_volume.sumo` | lineas por source/host | todos (detecta servicios que dejan de loguear) |

Todas usan `timeslice 5m` y excluyen health checks (ELB, Route53, KEMP, Datadog).
Antes de la primera descarga, **correr cada query en la UI de Sumo para 1 hora** y revisar la pestana Aggregates.

## Estructura

```
config/settings.yaml      endpoint de Sumo, ventana de 6 meses, lista de queries
queries/*.sumo            queries de extraccion
src/log_anomaly/sumo.py   cliente de la Search Job API
src/log_anomaly/extract.py  descarga incremental -> data/raw/<query>/<dia>.parquet
exploration/              prototipos con los datos del 25-nov-2026 (reglas estadisticas)
tests/                    pruebas sin red
```

## Uso

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/pip install -e .
cp .env.example .env      # poner SUMO_ACCESS_ID y SUMO_ACCESS_KEY

.venv/bin/python -m log_anomaly.extract --dry-run          # ver que va a bajar
.venv/bin/python -m log_anomaly.extract --days 1           # prueba con 1 dia
.venv/bin/python -m log_anomaly.extract                    # 6 meses (900 jobs, se puede cortar y reanudar)
```

## Estado

| Paso | Estado |
|---|---|
| Exploracion y queries | ✅ |
| Cliente Sumo + descarga incremental | ✅ (probado con respuestas simuladas, falta probar con la API real) |
| Pedir Access Key de Sumo | ⏳ pendiente |
| Descargar 6 meses | ⏳ |
| Entrenar modelo (`train.py`) | ⏳ |
| Validar contra incidentes reales (JIRA) | ⏳ |
| Scoring cada 5 min en AWS + aviso en Teams | ⏳ |
| Feedback "util / falsa alarma" desde Teams | ⏳ |

## Modelo (plan)

1. **Pronostico por serie (LightGBM, regresion por cuantiles)**: una serie por proyecto/grupo de hosts y metrica
   (requests, tasa 4xx/5xx, tasa ERROR, latencia p95). Features: hora, dia de la semana, valores recientes.
   Predice el rango normal (p01-p99); fuera del rango = anomalia.
2. **Isolation Forest por proyecto**: combinaciones raras de metricas aunque cada una se vea normal.
3. **Reglas de respaldo** (de `exploration/detect.py`): host sin logs, picos de 5xx, salud del dia.
4. **Despues**: con el feedback de Teams, un modelo supervisado que aprenda que alertas valen la pena.

## Produccion (plan, AWS)

- **Scoring**: Lambda o tarea ECS cada 5 min (EventBridge). Consulta Sumo los ultimos 30 min, califica y avisa.
- **Entrenamiento**: tarea ECS mensual (EventBridge). Baja el mes nuevo, entrena, guarda modelos en S3.
- **Datos y modelos**: S3. **Credenciales**: Secrets Manager.
- **Teams**: webhook de Workflows ("Post to a channel when a webhook request is received").
  Los conectores "Incoming Webhook" de Office 365 estan siendo retirados por Microsoft.

## Notas

- **Costo en Sumo**: escanear 6 meses de logs puede consumir creditos segun el plan. Confirmar con quien administre Sumo
  antes de la descarga completa (se puede empezar con `--days 30`).
- **Access Key**: la crea un admin en Administration > Security > Access Keys. Necesita permiso para correr busquedas.
  El endpoint depende del deployment (`service.us2.sumologic.com` -> `api.us2.sumologic.com`); ajustar en `config/settings.yaml`.
- Para nombres de host con numero o build (`AppDev-SEEMYPortal-Build82-3`), los hosts se agrupan por aplicacion
  quitando ese sufijo; solo se comparan hosts de la misma app.
