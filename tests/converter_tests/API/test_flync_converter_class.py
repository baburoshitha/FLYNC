"""Tests for flync_converter.converters.flync_converter — FLYNCConverter class."""

import logging
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from flync.core.utils import yaml_io
from flync.model import FLYNCModel
from flync.model.flync_4_metadata.metadata import BaseVersion
from flync.sdk.context.workspace_config import WorkspaceConfiguration
from flync_converter.base import ConverterConfig
from flync_converter.converters.flync_converter import FLYNCConverter, FLYNCConverterConfig, _publish_workspace
from flync_converter.utils import get_config_model
from tests.example_paths import FLYNC_VARIANTS_EXAMPLE

MODULE = "flync_converter.converters.flync_converter"

WARNING = {"type": "warning", "loc": ("ecus", 0, "name"), "msg": "name is odd", "ctx": {"error_id": "FLYNC-ECU-WARN-VAL-001"}, "input": None}
MAJOR = {"type": "major", "loc": (), "msg": "broken reference", "ctx": {"error_id": "FLYNC-ECU-MAJ-REF-002"}, "input": None}

_DEFAULT_MODEL = object()


def _workspace(diags=None, model=_DEFAULT_MODEL):
    """Return a fake workspace with the given diagnostics and model (a FLYNCModel stand-in by default)."""
    workspace = MagicMock()
    workspace.documents_diags = diags or {}
    workspace.flync_model = MagicMock(spec=FLYNCModel) if model is _DEFAULT_MODEL else model
    return workspace


class TestFLYNCConverterEncode:
    def test_failed_publish_restores_existing_destination(self, tmp_path):
        destination = tmp_path / "workspace"
        destination.mkdir()
        (destination / "user.txt").write_text("preserve", encoding="utf-8")
        staged = tmp_path / "staged"
        staged.mkdir()
        real_rename = os.rename
        calls = 0

        def fail_staged_rename(source, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated publication failure")
            real_rename(source, target)

        with patch(f"{MODULE}.os.rename", side_effect=fail_staged_rename), pytest.raises(OSError, match="simulated publication failure"):
            _publish_workspace(staged, destination, overwrite=True)

        assert (destination / "user.txt").read_text(encoding="utf-8") == "preserve"
        assert not any(path.name.startswith(".flync-backup-") for path in tmp_path.iterdir())

    def test_rejects_destination_symlink_before_replacement(self, tmp_path):
        destination = tmp_path / "workspace"
        destination.mkdir()
        staged = tmp_path / "staged"
        staged.mkdir()

        with patch(f"{MODULE}.Path.is_symlink", autospec=True, side_effect=lambda path: path == destination):
            with pytest.raises(ValueError, match="must not be a symlink"):
                _publish_workspace(staged, destination, overwrite=True)

        assert destination.is_dir()
        assert staged.is_dir()

    @pytest.mark.parametrize(
        "recorded,installed,decoded,expected",
        [
            ("0.0.0", "0.14.0", "0.14.0", "0.14.0"),
            ("0.16.0", "0.14.0", "0.14.0", "0.16.0"),
            ("0.0.0", "0.0.0", "0.0.0", "0.0.0"),
            ("0.0.0", "0.0.0", "0.0.0.post20+07e3a84", "0.0.0.post20+07e3a84"),
        ],
    )
    def test_generated_config_replaces_unknown_version_with_installed_release(self, tmp_path, recorded, installed, decoded, expected):
        converter = FLYNCConverter()
        converter.config = FLYNCConverterConfig(config_path=str(tmp_path))
        workspace = _workspace()
        workspace.configuration = WorkspaceConfiguration(version=BaseVersion(version_schema="pep440", version=recorded))
        source = MagicMock()
        source.metadata.author = "dbc-converter"
        source.metadata.release = BaseVersion(version_schema="pep440", version=decoded)

        def generate_staged_workspace():
            staged_path = Path(workspace.workspace_root)
            workspace.configuration.to_yaml_file(staged_path / ".flync" / "config.yaml", advance_version=False)

        workspace.workspace_root = None
        workspace.generate_configs.side_effect = generate_staged_workspace

        def load_model(model, _name, file_path, workspace_config=None):
            workspace.workspace_root = file_path
            return workspace

        verified = _workspace(model=source)
        verified.load_errors = []
        with (
            patch(f"{MODULE}.FLYNCWorkspace.load_model", side_effect=load_model),
            patch(f"{MODULE}.FLYNCWorkspace.safe_load_workspace", return_value=verified),
            patch(f"{MODULE}._get_current_flync_version", return_value=BaseVersion(version_schema="pep440", version=installed)),
        ):
            converter.encode(source)

        written = yaml_io.safe_load((tmp_path / ".flync" / "config.yaml").read_text(encoding="utf-8"))
        assert written["version"] == {"version_schema": "pep440", "version": expected}

    def test_rejects_occupied_destination_before_writing(self, tmp_path):
        destination = tmp_path / "existing"
        destination.mkdir()
        (destination / "user.txt").write_text("preserve", encoding="utf-8")
        converter = FLYNCConverter()
        converter.config = FLYNCConverterConfig(config_path=str(destination))

        with pytest.raises(ValueError, match="existing files are never overwritten"):
            converter.encode(FLYNCModel())

        assert (destination / "user.txt").read_text(encoding="utf-8") == "preserve"

    def test_allows_only_framework_metadata_directory(self, tmp_path):
        destination = tmp_path / "managed"
        (destination / ".flync").mkdir(parents=True)
        converter = FLYNCConverter()
        converter.config = FLYNCConverterConfig(config_path=str(destination), persist_config=False)

        converter.encode(FLYNCModel())

        assert destination.is_dir()
        assert any(destination.glob("*.flync.yaml"))

    def test_raises_valueerror_when_config_is_none(self):
        """Test that encode raises ValueError when config is None."""
        converter = FLYNCConverter()
        converter.config = None
        fake_model = MagicMock()

        with pytest.raises(ValueError, match="config must be set before encoding"):
            converter.encode(fake_model)

    def test_writes_verified_workspace_to_config_path(self, tmp_path, flync_object):
        """Encode serializes to a staging directory then publishes the validated workspace."""
        converter = FLYNCConverter()
        destination = tmp_path / "workspace"
        converter.config = FLYNCConverterConfig(config_path=str(destination))
        source = flync_object

        converter.encode(source)

        verified = FLYNCWorkspace.safe_load_workspace("verified", destination, workspace_config=WorkspaceConfiguration(migration_mode="off"))
        assert isinstance(verified.flync_model, FLYNCModel)
        assert verified.load_errors == []

    def test_encode_logs_workspace_diagnostics(self, caplog):
        """Test that encode logs the diagnostics of the written workspace."""
        converter = FLYNCConverter()
        converter.config = FLYNCConverterConfig(config_path="/tmp/test_workspace")

        source = FLYNCModel()
        workspace = _workspace(diags={"doc.flync.yaml": [WARNING]}, model=source)
        workspace.configuration = WorkspaceConfiguration(migration_mode="off")
        workspace.generate_configs.return_value = None
        verified = _workspace(diags={"doc.flync.yaml": [WARNING]}, model=source)
        verified.load_errors = []

        def load_model(_model, _name, file_path, workspace_config=None):
            workspace.workspace_root = file_path
            return workspace

        with (
            patch(f"{MODULE}.FLYNCWorkspace.load_model", side_effect=load_model),
            patch(f"{MODULE}.FLYNCWorkspace.safe_load_workspace", return_value=verified),
            caplog.at_level(logging.INFO, logger=MODULE),
        ):
            converter.encode(source)

        assert "FLYNC-ECU-WARN-VAL-001" in caplog.text


class TestFLYNCConverterDecode:
    def test_raises_valueerror_when_config_is_none(self):
        """Test that decode raises ValueError when config is None."""
        converter = FLYNCConverter()
        converter.config = None

        with pytest.raises(ValueError, match="config must be set before decoding"):
            converter.decode()

    def test_loads_workspace_from_config_path(self):
        """Test that decode loads the workspace at the configured path and returns its model."""
        converter = FLYNCConverter()
        converter.config = ConverterConfig(config_path="/tmp/test_workspace")
        mock_workspace = _workspace()

        with patch(f"{MODULE}.FLYNCWorkspace.safe_load_workspace", return_value=mock_workspace) as mock_load:
            result = converter.decode()

        mock_load.assert_called_once_with("converted_workspace", "/tmp/test_workspace", variant=None)
        assert result is mock_workspace.flync_model

    def test_decode_logs_workspace_diagnostics(self, caplog):
        """Test that warnings are logged at WARNING and errors at ERROR, with a summary line."""
        converter = FLYNCConverter()
        converter.config = ConverterConfig(config_path="/workspace/path")
        mock_workspace = _workspace(diags={"a.flync.yaml": [WARNING], "b.flync.yaml": [MAJOR]})

        with patch(f"{MODULE}.FLYNCWorkspace.safe_load_workspace", return_value=mock_workspace), caplog.at_level(logging.INFO, logger=MODULE):
            converter.decode()

        levels = {record.getMessage(): record.levelno for record in caplog.records}
        assert levels["a.flync.yaml: FLYNC-ECU-WARN-VAL-001 at ecus.0.name: name is odd"] == logging.WARNING
        assert levels["b.flync.yaml: FLYNC-ECU-MAJ-REF-002 at <root>: broken reference"] == logging.ERROR
        assert levels["Workspace diagnostics: 2 finding(s)"] == logging.INFO

    def test_decode_logs_diagnostics_before_raising_when_no_model(self, caplog):
        """Test that diagnostics are logged even when the workspace produces no model."""
        converter = FLYNCConverter()
        converter.config = ConverterConfig(config_path="/workspace/path")
        mock_workspace = _workspace(diags={"b.flync.yaml": [MAJOR]}, model=None)
        mock_workspace.load_errors = []

        with (
            patch(f"{MODULE}.FLYNCWorkspace.safe_load_workspace", return_value=mock_workspace),
            caplog.at_level(logging.INFO, logger=MODULE),
            pytest.raises(ValidationError),
        ):
            converter.decode()

        assert "FLYNC-ECU-MAJ-REF-002" in caplog.text

    def test_pydantic_errors_without_id_use_their_type(self, caplog):
        """Test that a plain Pydantic error is identified by its type."""
        converter = FLYNCConverter()
        converter.config = ConverterConfig(config_path="/workspace/path")
        missing = {"type": "missing", "loc": ("ecus", 0, "name"), "msg": "Field required", "input": None}

        with (
            patch(f"{MODULE}.FLYNCWorkspace.safe_load_workspace", return_value=_workspace(diags={"c.flync.yaml": [missing]})),
            caplog.at_level(logging.INFO, logger=MODULE),
        ):
            converter.decode()

        assert "c.flync.yaml: missing at ecus.0.name: Field required" in caplog.text

    def test_decode_resolves_the_configured_variant(self):
        """A workspace with a variability/ folder is decoded as the variant set in FLYNCConverterConfig."""
        converter = FLYNCConverter()
        converter.config = FLYNCConverterConfig(config_path=str(FLYNC_VARIANTS_EXAMPLE), variant="zonal_gen2")

        model = converter.decode()

        assert model.active_variant.name == "zonal_gen2"
        assert "zone_controller_front" in [ecu.name for ecu in model.ecus]

    def test_config_model_exposes_the_variant(self):
        """The converter CLI derives its --src-variant option from the config model."""
        with patch("flync_converter.utils.registry", {"flync": FLYNCConverter()}):
            assert get_config_model("flync") is FLYNCConverterConfig


class TestFLYNCConverterBasics:
    def test_converter_name_is_flync(self):
        """Test that converter name is 'flync'."""
        assert FLYNCConverter.name == "flync"

    def test_can_decode_returns_true(self):
        """Test that can_decode returns True."""
        converter = FLYNCConverter()
        assert converter.can_decode() is True

    def test_converter_inherits_from_base_converter(self):
        """Test that FLYNCConverter is a BaseConverter."""
        from flync_converter.base.base_converter import BaseConverter

        assert issubclass(FLYNCConverter, BaseConverter)

    def test_converter_reports_sdk_loggers(self):
        """Test that the FLYNC SDK loggers are part of the conversion log."""
        assert FLYNCConverter.report_loggers == ("flync_converter.converters.flync_converter", "flync.sdk")

    def test_converter_has_config_attribute(self):
        """Test that converter has config attribute."""
        converter = FLYNCConverter()
        assert hasattr(converter, "config")
