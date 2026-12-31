#!/bin/sh
# Creates the detections topic, idempotently, then exits (decision G2, detection plan section 5).
#
#   <DETECTIONS_TOPIC>    detection events from connectors (as POST /incidents/events takes them)
#
# Each registered product's topics (signals.raw/norm/dlq.<product>, candidates.<product>) are made
# by the signals service when it first handles the product (story M-04, app/signals/topics.py).
# Every value comes from .env through docker-compose.yml; a missing one stops the script.
set -eu

: "${DETECTIONS_TOPIC:?}" "${KAFKA_TOPIC_PARTITIONS:?}" "${KAFKA_TOPIC_REPLICATION:?}"
: "${SIGNALS_NORM_RETENTION_HOURS:?}"

BOOTSTRAP=kafka:29092
TOPICS=/opt/kafka/bin/kafka-topics.sh

retention_ms=$(( SIGNALS_NORM_RETENTION_HOURS * 3600 * 1000 ))
"$TOPICS" --bootstrap-server "$BOOTSTRAP" --create --if-not-exists --topic "$DETECTIONS_TOPIC" \
  --partitions "$KAFKA_TOPIC_PARTITIONS" --replication-factor "$KAFKA_TOPIC_REPLICATION" \
  --config "retention.ms=$retention_ms"
echo "topic ready: $DETECTIONS_TOPIC (retention ${SIGNALS_NORM_RETENTION_HOURS}h)"