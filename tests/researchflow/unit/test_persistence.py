from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from researchflow.persistence.blob import decode_text, encode_text
from researchflow.persistence.models import Base

ALEMBIC_INI = Path(__file__).parents[3] / "researchflow" / "persistence" / "alembic.ini"


def test_blob_roundtrip_and_checksum() -> None:
    blob = encode_text("中文报告 " * 100)
    assert blob.compression == "zlib"
    assert blob.original_size == len(("中文报告 " * 100).encode("utf-8"))
    assert len(blob.data) < blob.original_size
    assert decode_text(blob.compression, blob.data, blob.sha256) == "中文报告 " * 100
    with pytest.raises(ValueError, match="checksum"):
        decode_text(blob.compression, blob.data, "0" * 64)
    with pytest.raises(ValueError, match="Unsupported"):
        decode_text("zstd", blob.data, blob.sha256)


def test_migration_matches_models_and_downgrades(tmp_path: Path) -> None:
    db = (tmp_path / "migrate.db").as_posix()
    config = Config(str(ALEMBIC_INI))
    config.attributes["url"] = f"sqlite+aiosqlite:///{db}"

    command.upgrade(config, "head")
    inspector = inspect(create_engine(f"sqlite:///{db}"))
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    assert tables == set(Base.metadata.tables)
    for name, table in Base.metadata.tables.items():
        assert {c["name"] for c in inspector.get_columns(name)} == {c.name for c in table.columns}

    command.downgrade(config, "base")
    assert set(inspect(create_engine(f"sqlite:///{db}")).get_table_names()) == {"alembic_version"}
