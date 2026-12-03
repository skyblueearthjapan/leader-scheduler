"""最初の DB の構成（全表）。

土台（F）の段階では models.py の全表を create_all で作る（仕様書 5 章）。api の起動時に `alembic upgrade head` で流れる。
**このファイルは一度 VPS に出したら書き換えない。** 表や列を変えるときは 0002 以降に op.add_column などで書く
（tests/test_migrations.py が models と DB の食い違いを見つける）。

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-03
"""
from __future__ import annotations

from alembic import op

import app.models  # noqa: F401 - すべての表を読み込む
from app.db import Base

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind())
