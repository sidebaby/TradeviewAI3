"""Initial production schema.

Revision ID: 20260714_0001
Revises: None
"""
from alembic import op
from tradeview_pro.infrastructure.database.models import Base

revision = "20260714_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Version-controlled initial baseline. Future revisions use Alembic autogenerate and review.
    Base.metadata.create_all(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind(), checkfirst=True)
