"""In-run log rotation.

One process writes one timestamped file per log type, and a container keeps that
process alive for months, so the file must be capped inside the run. These tests
pin the cap, prove no record is lost or duplicated across a roll, and prove the
root sink and a module logger share one handle so rotation cannot split the
stream across two inodes.
"""

import glob
import logging
import uuid
from pathlib import Path

import pytest

from core import logging_config


@pytest.fixture(autouse=True)
def _isolated_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_config, "LOGS_DIR", str(tmp_path))
    monkeypatch.setattr(logging_config, "LOG_MAX_BYTES", 2000)
    monkeypatch.setattr(logging_config, "LOG_BACKUP_COUNT", 5)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, logging_config._ROOT_HANDLER_TAG, None):
            root.removeHandler(handler)
    yield tmp_path
    for handler in list(logging_config._file_handlers.values()):
        handler.close()
    logging_config._file_handlers.clear()
    for handler in list(root.handlers):
        if getattr(handler, logging_config._ROOT_HANDLER_TAG, None):
            root.removeHandler(handler)
    logging.shutdown()


def _probe_lines(log_dir: Path, marker: str):
    """Return {sequence: count} for every marker line found across all files."""
    seen: dict[str, int] = {}
    for path in sorted(glob.glob(str(log_dir / f"{marker}_*.log*"))):
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if "rotation-probe" in line:
                token = line.split("rotation-probe ", 1)[1].split()[0]
                seen[token] = seen.get(token, 0) + 1
    return seen


def test_a_long_run_rolls_the_file_and_loses_no_record(_isolated_logs):
    logger = logging_config.get_logger(f"ayniwheel.rotation.{uuid.uuid4().hex}", "general")
    # Roughly three capped chunks: one roll at least, no backup discarded.
    total = 30
    for index in range(total):
        logger.info("rotation-probe %04d %s", index, "x" * 60)
    for handler in logger.handlers:
        handler.flush()

    files = sorted(glob.glob(str(_isolated_logs / "general" / "general_*.log*")))
    assert any(path.endswith(".log.1") for path in files), "the capped file must roll inside one run"

    seen = _probe_lines(_isolated_logs / "general", "general")
    assert len(seen) == total, f"every record survives the roll ({len(seen)}/{total})"
    assert set(seen.values()) == {1}, "no record is written twice"


def test_backup_count_caps_disk_use(_isolated_logs, monkeypatch):
    monkeypatch.setattr(logging_config, "LOG_MAX_BYTES", 500)
    monkeypatch.setattr(logging_config, "LOG_BACKUP_COUNT", 2)
    logger = logging_config.get_logger(f"ayniwheel.capped.{uuid.uuid4().hex}", "general")
    for index in range(200):
        logger.info("rotation-probe %04d %s", index, "x" * 60)
    for handler in logger.handlers:
        handler.flush()

    files = glob.glob(str(_isolated_logs / "general" / "general_*.log*"))
    assert len(files) <= logging_config.LOG_BACKUP_COUNT + 1


def test_root_sink_and_module_logger_share_one_handle(_isolated_logs):
    root = logging.getLogger()
    logging_config.configure_root_logging("api")
    logger = logging_config.get_logger(f"ayniwheel.shared.{uuid.uuid4().hex}", "api")

    tagged = [handler for handler in root.handlers if getattr(handler, logging_config._ROOT_HANDLER_TAG, None)]
    assert len(tagged) == 1
    assert any(handler is tagged[0] for handler in logger.handlers), "one handle per file, not two inodes"
