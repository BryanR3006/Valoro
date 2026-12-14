-- Esquemas reales en BigQuery (capable-arbor-209819), leídos de la metadata el 2026-12-14.
-- No ejecutar CREATE TABLE sobre tablas existentes: ya contienen estos campos.
-- Temporal.ProgramacionSMS es un esquema viejo que ya no se usa: las programaciones viven en SQLite (app.db).

CREATE TABLE IF NOT EXISTS `capable-arbor-209819.Temporal.SmsLog` (
  id INT64,
  telefono STRING NOT NULL,
  mensaje STRING NOT NULL,
  plantilla STRING,
  consulta_sql STRING,
  fecha_envio TIMESTAMP,
  resultado STRING,
  bulk_id STRING,
  error STRING,
  campana STRING,
  usuario STRING,
  fecha_programada TIMESTAMP,
  es_reenvio BOOL,
  programacion_id INT64,
  ip_origen STRING,
  fecha_creacion TIMESTAMP,
  fecha_actualizacion TIMESTAMP,
  message_id STRING
);

CREATE TABLE IF NOT EXISTS `capable-arbor-209819.Temporal.EmailLog` (
  id STRING,
  email STRING,
  asunto STRING,
  contenido STRING,
  campana_id STRING,
  campana_nombre STRING,
  fecha_envio TIMESTAMP,
  resultado STRING,
  bulk_id STRING,
  error STRING,
  campana STRING,
  usuario STRING,
  fecha_creacion TIMESTAMP,
  fecha_actualizacion TIMESTAMP,
  id_mensaje STRING,
  id_campana STRING
);

CREATE TABLE IF NOT EXISTS `capable-arbor-209819.Temporal.SmsDeliveryReports` (
  message_id STRING NOT NULL,
  bulk_id STRING,
  telefono STRING,
  estado STRING,
  status_name STRING,
  status_description STRING,
  error_name STRING,
  error_description STRING,
  sent_at TIMESTAMP,
  done_at TIMESTAMP,
  fecha_consulta TIMESTAMP,
  precio FLOAT64,
  currency STRING,
  campana STRING,
  usuario STRING,
  fecha_creacion TIMESTAMP
);

-- La crea infobip_sync.asegurar_tabla(): particionada por sent_at, agrupada por bulk_id y estado.
CREATE TABLE IF NOT EXISTS `capable-arbor-209819.Temporal.SmsInfobip_Valoro` (
  message_id STRING NOT NULL,
  bulk_id STRING,
  sender STRING,
  destino STRING,
  sent_at TIMESTAMP,
  done_at TIMESTAMP,
  mcc_mnc STRING,
  operador STRING,
  estado STRING,            -- groupName de Infobip: DELIVERED, REJECTED, UNDELIVERABLE, EXPIRED, PENDING
  nombre_estado STRING,
  error STRING,
  descripcion_error STRING,
  precio FLOAT64,           -- precio por parte (pricePerMessage)
  partes INT64,             -- messageCount
  moneda STRING,
  texto STRING,
  fecha_actualizacion TIMESTAMP
)
PARTITION BY DATE(sent_at)
CLUSTER BY bulk_id, estado;
