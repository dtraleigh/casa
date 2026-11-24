from django.db import migrations

SITES = [
    {'key': 'live', 'name': 'dtraleigh.com', 'base_url': 'https://dtraleigh.com', 'env_prefix': 'DTR_LIVE'},
    {'key': 'dev', 'name': 'dev.dtraleigh.com', 'base_url': 'https://dev.dtraleigh.com', 'env_prefix': 'DTR_DEV'},
]


def add_sites(apps, schema_editor):
    Site = apps.get_model('ai_lab_dtraleigh', 'Site')
    for site in SITES:
        Site.objects.using(schema_editor.connection.alias).get_or_create(
            key=site['key'], defaults={k: v for k, v in site.items() if k != 'key'})


def remove_sites(apps, schema_editor):
    Site = apps.get_model('ai_lab_dtraleigh', 'Site')
    Site.objects.using(schema_editor.connection.alias).filter(key__in=[s['key'] for s in SITES]).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('ai_lab_dtraleigh', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(add_sites, remove_sites),
    ]
