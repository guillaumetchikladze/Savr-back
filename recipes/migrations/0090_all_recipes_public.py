from django.db import migrations


def make_all_public(apps, schema_editor):
    Recipe = apps.get_model('recipes', 'Recipe')
    Recipe.objects.filter(is_public=False).update(is_public=True)


class Migration(migrations.Migration):
    """pub1 : toutes les recettes deviennent publiques (plus de recette privée). Non réversible en données."""

    dependencies = [
        ('recipes', '0089_recipe_adaptation_kind'),
    ]

    operations = [
        migrations.RunPython(make_all_public, migrations.RunPython.noop),
    ]
