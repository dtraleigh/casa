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
            'Browse every dtraleigh.com post with its tags, and clean up the tag list: merge '
            'duplicates, fix names and turn unused categories into tags, with a dry run and undo. '
            'Suggest more tags for each post from rules, district mapping and the local model, '
            'and score the suggestions against posts you tagged by hand.'
        ),
        url_name='ai_lab_dtraleigh:posts',
        icon='bi-tags',
        status='Suggestions',
    ),
)
