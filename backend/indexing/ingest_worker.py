from __future__ import annotations

import argparse
import logging
import os
from time import sleep

from backend.core.config import DATA_DIR
from backend.indexing.index_pipeline import IndexPipeline
from backend.services.document_ingest import dispatch_one, process_job

logger = logging.getLogger(__name__)


def run_dispatcher(bootstrap: str, topic: str) -> None:
    from confluent_kafka import Producer

    producer = Producer({"bootstrap.servers": bootstrap, "enable.idempotence": True, "message.timeout.ms": 10000})

    def produce(job_id: int, file_name: str) -> None:
        errors = []
        producer.produce(topic, key=file_name, value=str(job_id), on_delivery=lambda err, _: errors.append(err))
        if producer.flush(15) or errors != [None]:
            raise RuntimeError(f"Kafka did not confirm delivery of ingest job {job_id}")

    while True:
        try:
            if not dispatch_one(produce):
                sleep(1)
        except Exception:
            logger.exception("Ingest dispatcher failed; pending jobs will be replayed")
            sleep(5)


def run_worker(bootstrap: str, topic: str) -> None:
    from confluent_kafka import Consumer, KafkaException

    pipeline = IndexPipeline(DATA_DIR)
    pipeline.ensure_bootstrapped()
    consumer = Consumer({
        "bootstrap.servers": bootstrap,
        "group.id": os.getenv("RAG_KAFKA_GROUP", "rag-document-ingest"),
        "auto.offset.reset": "earliest",
        "enable.auto.commit": False,
        "max.poll.interval.ms": 20 * 60 * 1000,
    })
    try:
        consumer.subscribe([topic])
        while True:
            message = consumer.poll(1)
            if message is None:
                continue
            if message.error():
                raise KafkaException(message.error())
            try:
                job_id = int(message.value())
            except (TypeError, ValueError):
                logger.warning("Skipped malformed ingest message at offset %s", message.offset())
            else:
                process_job(job_id, pipeline)
            consumer.commit(message=message, asynchronous=False)
    finally:
        consumer.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Asynchronous document ingest service")
    parser.add_argument("role", choices=("dispatcher", "worker"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    bootstrap = os.environ["RAG_KAFKA_BOOTSTRAP"]
    topic = os.getenv("RAG_KAFKA_TOPIC", "rag-document-ingest")
    if args.role == "dispatcher":
        run_dispatcher(bootstrap, topic)
    else:
        run_worker(bootstrap, topic)


if __name__ == "__main__":
    main()
