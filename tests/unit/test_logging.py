import logging

from loguru import logger

from src.infrastructure.logger import setup_logging


def test_tracebacks_do_not_show_variable_values(capsys):
    setup_logging()
    password = "hunter2-secret"
    try:
        raise ValueError(len(password))
    except ValueError:
        logger.exception("login failed")
    assert "hunter2-secret" not in capsys.readouterr().err


def test_share_tokens_are_redacted_from_logs(capsys):
    setup_logging()
    logging.getLogger("uvicorn.access").error(
        '%s - "%s %s HTTP/%s" %d',
        "1.2.3.4",
        "GET",
        "/api/public/shares/Sup3rS3cretT0ken/items?path=a",
        "1.1",
        200,
    )
    logger.error("Client disconnected during GET /api/public/shares/Sup3rS3cretT0ken")
    err = capsys.readouterr().err
    assert "Sup3rS3cretT0ken" not in err and err.count("/public/shares/***") == 2
