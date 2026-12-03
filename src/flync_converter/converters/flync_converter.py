"""Converter for native FLYNC workspace files."""

import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ValidationError

from flync.core.annotations import External, OutputStrategy
from flync.core.utils.exceptions_handling import errors_to_init_errors
from flync.model import FLYNCModel
from flync.model.flync_4_ecu.ecu import ECU
from flync.sdk.context.workspace_config import UNKNOWN_VERSION, WorkspaceConfiguration, _get_current_flync_version
from flync.sdk.utils.field_utils import get_metadata
from flync.sdk.workspace.flync_workspace import (  # noqa # type: ignore[import-untyped]
    FLYNCWorkspace,
)

from ..base.base_converter import BaseConverter
from ..base.converter_config import ConverterConfig
from ..base.converter_report import INACTIVE_REPORT, ConverterReport
from ..registry import hookimpl

"""classe for converter between :class:`FLYNCModel` a FLYNC workspace."""

logger = logging.getLogger(__name__)


def _destination_is_occupied(path: Path) -> bool:
    """Return whether a destination contains user content rather than just framework metadata."""
    if path.is_symlink():
        return True
    if not path.exists():
        return False
    if not path.is_dir():
        return True
    return bool({entry.name for entry in path.iterdir()} - {".flync"})


def _remove_path(path: Path) -> None:
    """Remove one existing destination entry, retrying delayed shared-filesystem releases."""
    deadline = time.monotonic() + 2.0
    while True:
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def _publish_workspace(staged: Path, destination: Path, overwrite: bool) -> None:
    """Publish a verified workspace, restoring the previous destination if publication fails."""
    if destination.is_symlink():
        raise ValueError("FLYNC destination must not be a symlink")
    if destination.exists() and not destination.is_dir():
        raise ValueError("FLYNC destination must be a directory; files and symlinks are never overwritten")
    if not overwrite and _destination_is_occupied(destination):
        raise ValueError("FLYNC destination changed during verification; output was not published")
    if not destination.exists():
        os.rename(staged, destination)
        return

    backup_root = Path(tempfile.mkdtemp(prefix=".flync-backup-", dir=destination.parent))
    backup = backup_root / "previous"
    try:
        os.rename(destination, backup)
    except OSError:
        backup_root.rmdir()
        raise

    try:
        os.rename(staged, destination)
    except OSError as publish_error:
        try:
            os.rename(backup, destination)
        except OSError as rollback_error:
            raise RuntimeError(f"FLYNC publication failed and the previous workspace could not be restored; it remains at {backup}") from rollback_error
        raise publish_error

    try:
        _remove_path(backup)
        backup_root.rmdir()
    except OSError:
        logger.warning("FLYNC workspace published, but the previous destination remains at %s", backup)


def _workspace_content(value):
    """Compare model data while normalizing folder-backed ordering and empty ECU ports."""
    if isinstance(value, BaseModel):
        dumped = value.model_dump(mode="json")
        for name, field in type(value).model_fields.items():
            item = getattr(value, name)
            if isinstance(value, ECU) and name == "ports" and not item:
                dumped[name] = None
                continue
            external = get_metadata(field.metadata, External)
            if isinstance(item, (BaseModel, list, dict)):
                dumped[name] = _workspace_content(item)
            if isinstance(item, list) and external is not None and OutputStrategy.SINGLE_FILE not in external.output_structure:
                dumped[name] = sorted(dumped[name], key=lambda entry: json.dumps(entry, sort_keys=True))
        return dumped
    if isinstance(value, list):
        return [_workspace_content(item) for item in value]
    if isinstance(value, dict):
        return {key: _workspace_content(item) for key, item in value.items()}
    if not isinstance(value, (str, int, float, bool, type(None))):
        return str(value)
    return value


def log_workspace_diagnostics(ws: FLYNCWorkspace, report: ConverterReport = INACTIVE_REPORT) -> None:
    """Log and report the validation findings collected while loading a workspace.

    Each finding is logged on its own line with its document, error id (or
    Pydantic error type), location and message: warnings at ``WARNING``, every
    other finding at ``ERROR``. A summary line is logged at ``INFO``.

    The findings are also recorded in ``report`` as ``diagnostics``, one entry
    per finding with its document, id, severity, location and message.

    Args:
        ws: The loaded workspace.
        report: The converter's report.
    """
    findings = []
    for document, errors in ws.documents_diags.items():
        for error in errors:
            is_warning = error.get("type") == "warning"
            error_id = (error.get("ctx") or {}).get("error_id", error.get("type"))
            location = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
            logger.log(logging.WARNING if is_warning else logging.ERROR, "%s: %s at %s: %s", document, error_id, location, error.get("msg"))
            findings.append(
                {
                    "document": document,
                    "id": error_id,
                    "severity": "warning" if is_warning else "error",
                    "location": location,
                    "message": error.get("msg"),
                }
            )
    logger.info("Workspace diagnostics: %d finding(s)", len(findings))
    if findings:
        report.add("diagnostics", findings)


class FLYNCConverterConfig(ConverterConfig):
    """Configuration for the FLYNC workspace converter.

    Parameters
    ----------
    variant : str, optional
        Product variant a workspace with a ``variability/`` folder is resolved for when it is decoded. Defaults to
        ``None``, which uses the feature model's ``default_variant``.
    """

    variant: Optional[str] = None


class FLYNCConverter(BaseConverter):
    """Converter between FLYNCModel and FLYNC workspace format.

    Reads/writes FLYNCModel instances to/from FLYNC workspaces. The FLYNC SDK
    log records and the workspace diagnostics are part of the conversion log.
    A variant workspace is decoded as one resolved variant (see :class:`FLYNCConverterConfig`).
    """

    name = "flync"
    uses_directory = True
    report_loggers = (__name__, "flync.sdk")
    config: Optional[FLYNCConverterConfig] = None

    def can_decode(self):
        """Return True — the FLYNC workspace converter supports decoding."""
        return True

    def encode(self, source: FLYNCModel):
        """Encode a FLYNCModel into target representation.

        Args:
            source (FLYNCModel): The model to encode.

        Returns:
            Any: The encoded representation.
        """
        if self.config is None:
            raise ValueError("config must be set before encoding")
        logger.info(
            "Encoding FLYNCModel to FLYNC workspace at: %s",
            self.config.config_path,
        )
        destination = Path(self.config.config_path).absolute()
        if not self.config.overwrite and _destination_is_occupied(destination):
            raise ValueError("FLYNC destination must be absent or empty; existing files are never overwritten")
        if destination.is_symlink() or (destination.exists() and not destination.is_dir()):
            raise ValueError("FLYNC destination must be a directory; files and symlinks are never overwritten")
        destination.parent.mkdir(parents=True, exist_ok=True)
        configuration = WorkspaceConfiguration(migration_mode="off")
        with tempfile.TemporaryDirectory(prefix=".flync-conversion-", dir=destination.parent) as staging:
            staged = Path(staging) / "workspace"
            ws = FLYNCWorkspace.load_model(source, "converted workspace", staged, workspace_config=configuration)
            if str(ws.configuration.version.version) == UNKNOWN_VERSION:
                current_version = _get_current_flync_version()
                if str(current_version.version) == UNKNOWN_VERSION and source.metadata.author == "dbc-converter":
                    current_version = source.metadata.release
                if str(current_version.version) != UNKNOWN_VERSION:
                    ws.configuration = ws.configuration.model_copy(update={"version": current_version})
            ws.generate_configs()
            verified = FLYNCWorkspace.safe_load_workspace("verified conversion", staged, workspace_config=configuration)
            log_workspace_diagnostics(verified, self.report)
            if not isinstance(verified.flync_model, FLYNCModel) or any(error.get("type") != "warning" for error in verified.load_errors):
                raise ValueError("Generated FLYNC workspace failed independent validation; output was not published")
            if _workspace_content(source) != _workspace_content(verified.flync_model):
                raise ValueError("Generated FLYNC workspace differs from source model; output was not published")
            _publish_workspace(staged, destination, self.config.overwrite)
        logger.info("FLYNC workspace written and independently verified: %s", destination)
        self.report.add("workspace", str(destination))
        self.report.add("verification", {"reloaded": True, "content_equal": True})

    def decode(self) -> FLYNCModel:
        """Decode data into a FLYNCBaseModel.

        The workspace diagnostics are logged before the model is checked, so
        they reach the conversion log even when loading fails.

        Returns:
            FLYNCBaseModel: The decoded model.

        Raises:
            ValidationError: If the workspace does not produce a model.
        """
        if self.config is None:
            raise ValueError("config must be set before decoding")
        logger.info("Loading FLYNC workspace from: %s", self.config.config_path)
        variant = getattr(self.config, "variant", None)
        ws = FLYNCWorkspace.safe_load_workspace("converted_workspace", self.config.config_path, variant=variant)
        self.report.add("workspace", self.config.config_path)
        log_workspace_diagnostics(ws, self.report)
        if not isinstance(ws.flync_model, FLYNCModel):
            raise ValidationError.from_exception_data(
                title="Model (converted_workspace) Creation Error",
                line_errors=errors_to_init_errors(ws.load_errors),
            )
        logger.info("FLYNC workspace loaded, extracting FLYNCModel")
        return ws.flync_model


@hookimpl
def register_converters():
    """Register the FLYNCConverter with the pluggy plugin manager."""
    return [FLYNCConverter()]
