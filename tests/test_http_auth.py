import json

from conftest import local_http_sink

from logxide import HTTPHandler, logging


def test_http_auth():
    with local_http_sink() as sink:
        handler = HTTPHandler(
            url=sink.url,
            headers={"Authorization": "Bearer my-secret-token", "X-API-KEY": "key-123"},
            batch_size=2,
        )
        logger = logging.getLogger("auth_test")
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        try:
            logger.info("Authenticated message 1")
            logger.info("Authenticated message 2")
            handler.flush()
            body, headers = sink.received.get(timeout=5)
            assert headers["Authorization"] == "Bearer my-secret-token", headers
            assert headers["X-API-KEY"] == "key-123", headers
            assert len(json.loads(body)) == 2
        finally:
            handler.close()
