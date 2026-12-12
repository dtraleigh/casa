"""Capitalization renames are no longer proposed (case doesn't matter to WordPress).

Removes the ones still waiting for a decision (to review, or later). Approved,
applied, undone and dismissed ones are decisions, so they stay.
"""
from django.db import migrations

UNDECIDED = ('proposed', 'later')


def drop_undecided(apps, schema_editor):
    TagMerge = apps.get_model('ai_lab_dtraleigh', 'TagMerge')
    TagMerge.objects.using(schema_editor.connection.alias).filter(found_by='case', status__in=UNDECIDED).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('ai_lab_dtraleigh', '0006_apply_tags'),
    ]

    operations = [
        migrations.RunPython(drop_undecided, migrations.RunPython.noop),
    ]
