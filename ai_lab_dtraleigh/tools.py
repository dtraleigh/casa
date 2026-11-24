"""The tools listed on the DTRaleigh AI Tools landing page. Add future tools here."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    url_name: str
    icon: str      # Bootstrap Icons class
    status: str


TOOLS = (
    Tool(
        name='Tag Enrichment',
        description=(
            'Browse every dtraleigh.com post with its tags. Next: merge duplicate tags, '
            'then suggest more tags for each post.'
        ),
        url_name='ai_lab_dtraleigh:posts',
        icon='bi-tags',
        status='Read-only',
    ),
)
