"""
Centralized logging configuration module for the Auto-Trader application
"""

import glob
import logging
import os
import threading
from datetime import datetime
from logging.handlers import RotatingFileHandler

# Base directory for logs. Overridable for tests/tools via WHEEL_LOG_DIR
# so importing the app never writes into the repository tree.
LOGS_DIR = os.environ.get(
    "WHEEL_LOG_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs"),
)

# Log file name format with timestamp
TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")

# In-run rotation. One process writes one timestamped file per log type, and a
# container can keep that process alive for months, so the file must be capped
# rather than relying on the per-start cleanup below. Rotated backups keep the
# same stem (``moomoo_<stamp>.log.1``), so globs for ``<type>/*.log`` still find
# the live file.
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# Formats shared by per-module loggers and the root fallback handler.
_DETAILED_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s"
_CONSOLE_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
# Marks the root handler by target file so repeated app creation cannot duplicate it.
_ROOT_HANDLER_TAG = "_ayniwheel_root_handler_for"

# One rotating handler per log file. The root sink and the per-module loggers
# share the same ``api`` file, and two handlers on one path would each rename
# during rotation, splitting the stream across two inodes and defeating the cap.
_file_handlers: dict[str, logging.Handler] = {}
_file_handlers_lock = threading.Lock()


def _file_handler(log_file, level=logging.DEBUG):
    """Return the process-wide rotating handler for ``log_file``.

    The level only ever drops to the lowest level any caller asks for, so the
    root sink (INFO) and a per-module file logger (DEBUG) can share one file
    without changing which records each of them writes.
    """
    absolute = os.path.abspath(str(log_file))
    with _file_handlers_lock:
        handler = _file_handlers.get(absolute)
        if handler is None:
            handler = RotatingFileHandler(
                absolute,
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            _file_handlers[absolute] = handler
        if handler.level is None or level < handler.level:
            handler.setLevel(level)
        return handler


_initialized_dirs = set()


def _ensure_log_dirs():
    """Create log subdirectories once, at first use (never at import time)."""
    for subdir in ["api", "moomoo", "server", "general"]:
        path = os.path.join(LOGS_DIR, subdir)
        if path not in _initialized_dirs:
            os.makedirs(path, exist_ok=True)
            _initialized_dirs.add(path)


def get_log_path(log_type):
    """Get the path for a specific log type with timestamp"""
    return os.path.join(LOGS_DIR, log_type, f"{log_type}_{TIMESTAMP}.log")


def cleanup_old_logs(log_type, max_logs=5):
    """
    Cleanup old log files, keeping only the latest N logs

    Args:
        log_type (str): Type of log ('api', 'moomoo', 'server', 'general')
        max_logs (int): Number of log files to keep (default: 5)
    """
    log_dir = os.path.join(LOGS_DIR, log_type)
    log_pattern = os.path.join(log_dir, f"{log_type}_*.log")

    # Get all log files for this type
    log_files = glob.glob(log_pattern)

    # If we have more logs than the maximum, remove the oldest ones
    if len(log_files) > max_logs:
        # Sort by modification time (newest first)
        log_files.sort(key=os.path.getmtime, reverse=True)

        # Remove older logs (keep the newest max_logs)
        for old_log in log_files[max_logs:]:
            try:
                os.remove(old_log)
                print(f"Removed old log file: {old_log}")
            except Exception as e:
                print(f"Error removing log file {old_log}: {e}")


def configure_logging(module_name, log_type=None, console_level=logging.INFO, file_level=logging.DEBUG):
    """
    Configure logging for a module

    Args:
        module_name (str): Name of the module (used as logger name)
        log_type (str, optional): Type of log ('api', 'moomoo', 'server', or None for 'general')
        console_level (int, optional): Logging level for console output. Defaults to logging.INFO.
        file_level (int, optional): Logging level for file output. Defaults to logging.DEBUG.

    Returns:
        logging.Logger: Configured logger
    """
    # Determine log type directory
    if not log_type:
        log_type = "general"

    # Create log directories lazily (never at import time)
    _ensure_log_dirs()

    # First, clean up old logs to maintain only max_logs=5
    cleanup_old_logs(log_type, max_logs=5)

    # Create logger
    logger = logging.getLogger(module_name)
    logger.setLevel(logging.DEBUG)  # Capture all levels

    # Remove existing handlers if any
    if logger.handlers:
        logger.handlers = []

    # Own handler set: records must not also reach the root handler.
    logger.propagate = False

    # Create formatters
    detailed_formatter = logging.Formatter(_DETAILED_FORMAT)
    console_formatter = logging.Formatter(_CONSOLE_FORMAT)

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(console_level)
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)

    # File handler - we create a new timestamped file for each run, cap its size
    # so a long-lived process cannot fill the data volume, and limit the total
    # number of log files at startup.
    log_file = get_log_path(log_type)
    file_handler = _file_handler(log_file, file_level)
    file_handler.setFormatter(detailed_formatter)
    logger.addHandler(file_handler)

    # Log startup information
    logger.info(f"Logging initialized for {module_name} to {log_file}")

    return logger


def get_logger(module_name, log_type=None):
    """
    Get a configured logger for a module

    Args:
        module_name (str): Name of the module
        log_type (str, optional): Type of log ('api', 'moomoo', 'server', or None for 'general')

    Returns:
        logging.Logger: Configured logger
    """
    return configure_logging(module_name, log_type)


def configure_root_logging(log_type="api", file_level=logging.INFO):
    """Route loggers that never call configure_logging into the shared log file.

    Service and core modules log through ``logging.getLogger(...)`` directly, so
    their records reached an unconfigured root logger and were dropped: scan
    ``[TIMING]`` lines, contract-discovery warnings, fill-pull failures and
    refresh publish results never reached ``logs/api``. This attaches one root
    file handler to the same file as the request log. Loggers configured by
    ``configure_logging`` own their handlers and do not propagate, so no record
    is written twice.

    Idempotent per target file: repeated app creation reuses the handler.
    """
    _ensure_log_dirs()
    log_file = os.path.abspath(get_log_path(log_type))
    root = logging.getLogger()
    for handler in root.handlers:
        if getattr(handler, _ROOT_HANDLER_TAG, None) == log_file:
            return root
    handler = _file_handler(log_file, file_level)
    handler.setFormatter(logging.Formatter(_DETAILED_FORMAT))
    setattr(handler, _ROOT_HANDLER_TAG, log_file)
    root.addHandler(handler)
    root.setLevel(min(root.level or logging.INFO, file_level))
    return root
