"""Short project names independent of the approved plan."""

import sqlalchemy as sa
from alembic import op


revision = "0010_project_name"
down_revision = "0009_experiment_index"
branch_labels = depends_on = None


def upgrade():
    if "name" not in {
        col["name"]
        for col in sa.inspect(op.get_bind()).get_columns("experiment_projects")
    }:
        op.add_column("experiment_projects", sa.Column("name", sa.String(80)))


def downgrade():
    op.drop_column("experiment_projects", "name")
