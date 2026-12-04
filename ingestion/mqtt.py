"""Optional Paho MQTT subscriber that forwards telemetry to IngestionService."""

from __future__ import annotations

import json
import logging
from typing import Any

from .service import IngestionService

logger = logging.getLogger(__name__)


class MQTTSubscriber:
    def __init__(
        self,
        *,
        host: str,
        topic: str,
        scope_id: str,
        column_mapping: dict[str, str],
        service: IngestionService | None = None,
        port: int = 1883,
        unit_factors: dict[str, float] | None = None,
        client_id: str = "virtual-energy-engineer",
    ) -> None:
        self.host = host
        self.port = port
        self.topic = topic
        self.scope_id = scope_id
        self.column_mapping = column_mapping
        self.unit_factors = unit_factors or {}
        self.service = service or IngestionService()
        self.client_id = client_id
        self.client: Any = None

    def start(self) -> None:
        import paho.mqtt.client as mqtt

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.client_id)
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self.client.connect(self.host, self.port)
        self.client.loop_start()

    def stop(self) -> None:
        if self.client is not None:
            self.client.disconnect()
            self.client.loop_stop()
            self.client = None

    def _on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code == 0:
            client.subscribe(self.topic)
        else:
            logger.error("MQTT connection rejected: %s", reason_code)

    def _on_message(self, client, userdata, message) -> None:
        try:
            decoded = json.loads(message.payload.decode("utf-8"))
            if isinstance(decoded, list):
                records = decoded
            elif isinstance(decoded, dict):
                records = decoded.get("records", [decoded])
            else:
                raise ValueError("MQTT payload must be a record object or a list of records.")
            self.service.ingest(
                scope_id=self.scope_id,
                records=records,
                column_mapping=self.column_mapping,
                unit_factors=self.unit_factors,
            )
        except (UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            logger.exception("Dropping invalid MQTT telemetry message on topic %s", message.topic)
