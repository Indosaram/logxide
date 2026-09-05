import json
from queue import Queue

import pytest
from conftest import local_http_sink

from logxide import HTTPHandler, logging


@pytest.fixture()
def mock_server():
    with local_http_sink() as sink:
        yield sink


@pytest.fixture()
def http_handler():
    handlers = []

    def create(**kwargs):
        handler = HTTPHandler(**kwargs)
        handlers.append(handler)
        return handler

    yield create
    for handler in handlers:
        handler.close()


def test_global_context(mock_server, http_handler):
    handler = http_handler(
        url=mock_server.url,
        batch_size=1,
        global_context={
            "application": "test-app",
            "environment": "testing",
            "version": 123,
        },
    )
    logger = logging.getLogger("test_global_context")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    logger.info("Test message")
    handler.flush()
    payload = json.loads(mock_server.received.get(timeout=5)[0])
    assert isinstance(payload, list), payload
    record = payload[0]
    assert record.get("application") == "test-app", record
    assert record.get("environment") == "testing", record
    assert record.get("version") == 123, record


def test_transform_callback(mock_server, http_handler):
    def transform(records):
        return {
            "logs": [{"message": r["msg"], "level": r["levelname"]} for r in records],
            "meta": {"count": len(records)},
        }

    handler = http_handler(
        url=mock_server.url, batch_size=2, transform_callback=transform
    )
    logger = logging.getLogger("test_transform")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    logger.info("Message 1")
    logger.warning("Message 2")
    handler.flush()
    payload = json.loads(mock_server.received.get(timeout=5)[0])
    assert "logs" in payload, payload
    assert "meta" in payload, payload
    assert payload["meta"]["count"] == 2, payload


def test_context_provider(mock_server, http_handler):
    call_count = 0

    def dynamic_context():
        nonlocal call_count
        call_count += 1
        return {"batch_id": call_count, "timestamp": "2026-01-13T00:00:00Z"}

    handler = http_handler(
        url=mock_server.url, batch_size=1, context_provider=dynamic_context
    )
    logger = logging.getLogger("test_context_provider")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    logger.info("First message")
    first_record = json.loads(mock_server.received.get(timeout=5)[0])[0]
    logger.info("Second message")
    second_record = json.loads(mock_server.received.get(timeout=5)[0])[0]
    handler.flush()
    assert first_record.get("batch_id") == 1, first_record
    assert second_record.get("batch_id") == 2, second_record


def test_manual_flush(mock_server, http_handler):
    handler = http_handler(url=mock_server.url, batch_size=100, flush_interval=3600)
    logger = logging.getLogger("test_flush")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    logger.info("Buffered message")
    assert mock_server.received.empty(), "Should not have sent yet"
    handler.flush()
    payload = json.loads(mock_server.received.get(timeout=5)[0])
    assert len(payload) == 1, "Flush should have sent the message"


def test_extra_fields_complex_types(mock_server, http_handler):
    handler = http_handler(url=mock_server.url, batch_size=1)
    logger = logging.getLogger("test_extra_complex")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    logger.info(
        "Complex extra",
        extra={
            "user_id": 12345,
            "tags": ["important", "urgent"],
            "metadata": {"key": "value", "nested": {"deep": True}},
        },
    )
    handler.flush()
    record = json.loads(mock_server.received.get(timeout=5)[0])[0]
    extra = record.get("extra", {})
    assert extra.get("user_id") == 12345, extra
    assert extra.get("tags") == ["important", "urgent"], extra
    assert extra.get("metadata", {}).get("nested", {}).get("deep") is True, extra


def test_error_callback(http_handler):
    errors = Queue()
    with local_http_sink(status=503) as sink:
        handler = http_handler(url=sink.url, batch_size=1, error_callback=errors.put)
        logger = logging.getLogger("test_error_callback")
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            logger.info("This will fail")
            assert errors.get(timeout=5), "Error callback should have been called"
            handler.flush()
        finally:
            handler.close()
