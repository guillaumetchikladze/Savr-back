"""prv1 / pub1 : toutes les recettes sont publiques, quel que soit le chemin de création ; le client ne peut
plus en créer ni en rendre une privée. La migration 0090 rend publiques les recettes déjà privées."""

import importlib

from decimal import Decimal

import pytest

from recipes.models import Recipe
from recipes.services.formalization_pipeline import create_recipe_from_formalized
from recipes.services.pydantic_models import RecipeFormalized, RecipeIngredientFormalized, StepFormalized

pytestmark = pytest.mark.django_db


def _formalized(title='Tarte aux pommes'):
    return RecipeFormalized(
        title=title,
        description='',
        steps_summary='Cuire.',
        prep_time=10,
        cook_time=30,
        servings=4,
        recipe_ingredients=[RecipeIngredientFormalized(ingredient_name='pommes', quantity=Decimal('4'), unit='piece')],
        steps=[StepFormalized(order=1, instruction='Cuire la tarte.')],
    )


def test_manual_create_is_public_even_when_private_is_asked(api, user):
    resp = api.as_user(user).post(
        '/api/recipes/',
        {'title': 'Crêpes', 'is_public': False, 'source_type': 'user_created', 'steps': [], 'ingredients': []},
        format='json',
    )

    assert resp.status_code == 201, resp.data
    assert Recipe.objects.get(id=resp.data['id']).is_public is True


def test_editor_save_makes_the_recipe_public(api, user, make_recipe):
    recipe = make_recipe(user, 'Quiche', is_public=False)

    resp = api.as_user(user).put(
        f'/api/recipes/{recipe.id}/edit/', {'title': 'Quiche lorraine', 'is_public': False}, format='json'
    )

    assert resp.status_code == 200, resp.data
    assert Recipe.objects.get(id=recipe.id).is_public is True


@pytest.mark.parametrize('source_type', ['imported', 'user_created', 'generated', 'instagram'])
def test_import_and_ai_paths_create_public_recipes(user, source_type):
    recipe = create_recipe_from_formalized(_formalized(), {'source_type': source_type, 'is_public': False}, user)

    assert recipe.is_public is True and recipe.created_by == user


def test_patch_cannot_make_a_recipe_private(api, user, make_recipe):
    recipe = make_recipe(user, 'Quiche')

    resp = api.as_user(user).patch(f'/api/recipes/{recipe.id}/', {'is_public': False}, format='json')

    assert resp.status_code == 200, resp.data
    assert resp.data['is_public'] is True
    assert Recipe.objects.get(id=recipe.id).is_public is True


def test_migration_makes_existing_private_recipes_public(apps_registry_recipe, user, make_recipe):
    private = make_recipe(user, 'Mon ancien secret', is_public=False)

    migration = importlib.import_module('recipes.migrations.0090_all_recipes_public')
    migration.make_all_public(apps_registry_recipe, None)

    assert Recipe.objects.get(id=private.id).is_public is True


def test_friend_can_open_a_formerly_private_recipe_after_migration(
    apps_registry_recipe, api, user, make_user, make_recipe
):
    private = make_recipe(user, 'Ancien secret', is_public=False)
    other = make_user()
    assert api.as_user(other).get(f'/api/recipes/{private.id}/').status_code == 404

    importlib.import_module('recipes.migrations.0090_all_recipes_public').make_all_public(apps_registry_recipe, None)

    assert api.as_user(other).get(f'/api/recipes/{private.id}/').status_code == 200


@pytest.fixture
def apps_registry_recipe():
    from django.apps import apps

    return apps
