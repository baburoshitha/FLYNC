"""Regression tests for workspace document filenames."""

from pathlib import Path
from typing import Annotated, Any

import pytest
from pydantic import Field

from flync.core.annotations import External, OutputStrategy
from flync.core.base_models import FLYNCBaseModel
from flync.core.utils import yaml_io
from flync.model.flync_4_communication.flync_channels import FLYNCChannelConfig
from flync.model.flync_4_signal.pdu import StandardPDU
from flync.sdk.context.workspace_config import WorkspaceConfiguration
from flync.sdk.workspace.flync_workspace import FLYNCWorkspace


@pytest.mark.parametrize(
    "prefix",
    [
        pytest.param("MQB_KCAN_KMatrix_V7.28F_20240527_MB", id="dotted-name"),
        pytest.param("3MAA_PADAS_F_ALL_02_14 2", id="undotted-name"),
    ],
)
@pytest.mark.parametrize("extension", [".flync.yaml", ".yaml"])
def test_save_pdus_preserves_full_names_without_overwriting(tmp_path: Path, prefix: str, extension: str) -> None:
    workspace = FLYNCWorkspace("saved", tmp_path, WorkspaceConfiguration(map_objects=False, flync_file_extension=extension))
    pdu_directory = Path("communication/channels/pdus")
    pdus = [StandardPDU(name=f"{prefix}_ACC_02", length=4), StandardPDU(name=f"{prefix}_ZV_02", length=8)]

    for pdu in pdus:
        workspace.load_flync_model(pdu, pdu_directory / pdu.name)

    expected_paths = {tmp_path / pdu_directory / f"{pdu.name}{extension}" for pdu in pdus}
    assert set((tmp_path / pdu_directory).iterdir()) == expected_paths
    assert {Path(uri) for uri in workspace.documents} == expected_paths
    for pdu in pdus:
        content = yaml_io.safe_load((tmp_path / pdu_directory / f"{pdu.name}{extension}").read_text(encoding="utf-8"))
        assert content["name"] == pdu.name
        assert content["length"] == pdu.length


@pytest.mark.parametrize(
    "filename,recognized,name",
    [
        ("network.v1.flync.yaml", True, "network.v1"),
        ("network.v1.flync.yml", True, "network.v1"),
        ("network.flync.yaml.flync.yaml", True, "network.flync.yaml"),
        ("network.flync.yaml.v1.flync.yaml", True, "network.flync.yaml.v1"),
        ("network.flync.yaml.backup", False, "network.flync.yaml.backup"),
        ("network.v1.dbc", False, "network.v1.dbc"),
    ],
)
def test_terminal_extension_recognition(tmp_path: Path, filename: str, recognized: bool, name: str) -> None:
    configuration = WorkspaceConfiguration(map_objects=False, allowed_extensions={".yaml", ".flync.yaml", ".flync.yml"})
    workspace = FLYNCWorkspace("filenames", tmp_path, configuration)

    assert workspace.is_flync_file(filename) is recognized
    assert workspace.is_flync_file(tmp_path / filename) is recognized
    assert workspace.name_form_file(filename) == name
    assert workspace.name_form_file(tmp_path / filename) == name


@pytest.mark.parametrize("extension", [".flync.yaml", ".flync.yml", ".yaml"])
def test_dotted_pdus_round_trip_from_disk(tmp_path: Path, extension: str) -> None:
    configuration = WorkspaceConfiguration(
        root_model=FLYNCChannelConfig,
        map_objects=False,
        flync_file_extension=extension,
        allowed_extensions={extension},
        migration_mode="off",
    )
    source = FLYNCChannelConfig(
        pdus=[
            StandardPDU(name="MQB_KCAN_KMatrix_V7.28F_ACC_02", length=4),
            StandardPDU(name="body.v1::MQB_KCAN_KMatrix_V7.28F_ZV_02", length=8),
        ]
    )
    writer = FLYNCWorkspace("writer", tmp_path, configuration)
    writer.load_flync_model(source)

    reloaded = FLYNCWorkspace.load_workspace("reader", tmp_path, configuration)

    assert reloaded.load_errors == []
    assert {pdu.name: pdu.length for pdu in reloaded.flync_model.pdus} == {pdu.name: pdu.length for pdu in source.pdus}


class _ExternalItem(FLYNCBaseModel):
    name: str
    value: int


class _FolderDictionary(FLYNCBaseModel):
    items: Annotated[dict[str, _ExternalItem], External(output_structure=OutputStrategy.FOLDER)] = Field(default_factory=dict)


class _SingleFileDictionary(FLYNCBaseModel):
    items: Annotated[dict[str, _ExternalItem], External(output_structure=OutputStrategy.SINGLE_FILE)] = Field(default_factory=dict)


class _OmittedRootDictionary(FLYNCBaseModel):
    items: Annotated[
        dict[str, _ExternalItem],
        External(output_structure=OutputStrategy.SINGLE_FILE | OutputStrategy.OMMIT_ROOT),
    ] = Field(default_factory=dict)


def test_folder_dictionary_save_load_preserves_dotted_keys(tmp_path: Path) -> None:
    config = WorkspaceConfiguration(root_model=_FolderDictionary, map_objects=False, migration_mode="off")
    source = _FolderDictionary(items={"first.v1": _ExternalItem(name="first", value=1)})

    FLYNCWorkspace("writer", tmp_path, config).load_flync_model(source)
    reloaded = FLYNCWorkspace.load_workspace("reader", tmp_path, config)

    assert reloaded.flync_model.items == source.items
    assert (tmp_path / "items" / "first.v1.flync.yaml").is_file()


@pytest.mark.parametrize("key", ["", ".hidden", "../escape", "a/b", "a\\b", "C:drive", "nul\x00name"])
def test_folder_dictionary_rejects_unsafe_keys(tmp_path: Path, key: str) -> None:
    config = WorkspaceConfiguration(root_model=_FolderDictionary, map_objects=False, migration_mode="off")
    source = _FolderDictionary(items={key: _ExternalItem(name="entry", value=1)})

    with pytest.raises(ValueError, match="unsafe external name"):
        FLYNCWorkspace("writer", tmp_path, config).load_flync_model(source)


def test_folder_dictionary_loader_rejects_duplicate_normalized_keys(tmp_path: Path) -> None:
    config = WorkspaceConfiguration(
        root_model=_FolderDictionary,
        map_objects=False,
        migration_mode="off",
        allowed_extensions={".flync.yaml", ".yaml"},
    )
    item_dir = tmp_path / "items"
    item_dir.mkdir()
    item_content = {"name": "entry", "value": 1}
    for name in ("first.v1.flync.yaml", "first.v1.yaml"):
        (item_dir / name).write_text(yaml_io.safe_dump(item_content), encoding="utf-8")

    with pytest.raises(ValueError, match="Duplicate external dictionary key: 'first.v1'"):
        FLYNCWorkspace.safe_load_workspace("reader", tmp_path, config)


@pytest.mark.parametrize(
    "model_type,expected",
    [
        (_SingleFileDictionary, {"items": {"first.v1": {"name": "first", "value": 1}}}),
        (_OmittedRootDictionary, {"first.v1": {"name": "first", "value": 1}}),
    ],
)
def test_single_file_dictionary_writes_expected_root_shape(tmp_path: Path, model_type: type[Any], expected: dict[str, Any]) -> None:
    config = WorkspaceConfiguration(root_model=model_type, map_objects=False, migration_mode="off")
    source = model_type(items={"first.v1": _ExternalItem(name="first", value=1)})
    workspace = FLYNCWorkspace("writer", tmp_path, config)

    workspace.load_flync_model(source)

    assert yaml_io.safe_load((tmp_path / "items.flync.yaml").read_text(encoding="utf-8")) == expected
    reloaded = FLYNCWorkspace.load_workspace("reader", tmp_path, config)
    assert reloaded.flync_model.items == source.items


def test_output_path_cannot_escape_through_symlink_parent(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (workspace_root / "redirect").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"directory symlinks unavailable: {error}")
    workspace = FLYNCWorkspace("writer", workspace_root, WorkspaceConfiguration(map_objects=False))

    with pytest.raises(ValueError, match="escapes the workspace"):
        workspace.load_flync_model(_ExternalItem(name="outside", value=1), Path("redirect") / "file")


def test_output_path_cannot_escape_workspace_root(tmp_path: Path) -> None:
    workspace = FLYNCWorkspace("writer", tmp_path / "workspace", WorkspaceConfiguration(map_objects=False))

    with pytest.raises(ValueError, match="escapes the workspace"):
        workspace.load_flync_model(_ExternalItem(name="outside", value=1), Path("..") / "outside")
