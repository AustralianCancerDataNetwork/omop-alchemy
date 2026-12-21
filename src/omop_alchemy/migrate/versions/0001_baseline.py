"""CDM v5.4 layout as created by omop-alchemy before schema revisions were recorded."""

revision = "0001"
down_revision = None


def upgrade() -> None:
    """Record the baseline. Every database created before revisions already has this layout."""
