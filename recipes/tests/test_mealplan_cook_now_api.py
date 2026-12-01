"""HW1 : « Cuisiner maintenant » sans doublon, recette prévue reconnue (ligne de la semaine)."""

from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command

from recipes.models import BasketItem, MealPlan, MealPlanRecipeBatch, Post, RecipeBatch
from recipes.services.basket_service import current_week_start, user_today

pytestmark = pytest.mark.django_db

CBA_URL = '/api/meal-plans/create-batch-and-associate/'
PLANNED_URL = '/api/basket/planned-for-recipe/'
COOK_NOW_URL = '/api/basket/cook-now/'
BASKET_URL = '/api/basket/'


@pytest.fixture(autouse=True)
def _clear_cache():
    from django.core.cache import cache

    cache.clear()


def _cook_now_body(day, recipe_id):
    return {
        'recipe_id': recipe_id,
        'portions': 2,
        'dates': [
            {
                'date': day.isoformat(),
                'meal_time': 'other',
                'slot_key': f'now-{day.isoformat()}',
                'custom_label': 'Maintenant',
                'scheduled_time': '19:30',
            }
        ],
    }


# ---------------------------------------------------------------------------
# create-batch-and-associate (anciennes apps) : contrôle par recette
# ---------------------------------------------------------------------------
def test_create_batch_and_associate_twice_does_not_duplicate_recipe(api, user, make_recipe):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    today = user_today(user)

    first = client.post(CBA_URL, _cook_now_body(today, recipe.id), format='json')
    assert first.status_code == 201, first.data
    second = client.post(CBA_URL, _cook_now_body(today, recipe.id), format='json')
    assert second.status_code == 201, second.data

    (meal,) = MealPlan.objects.filter(user=user)
    assert meal.meal_plan_recipe_batches.count() == 1
    # Même repas, même batch, aucun batch orphelin.
    assert second.data['meal_plans'][0]['id'] == meal.id
    assert second.data['batch_id'] == first.data['batch_id']
    assert RecipeBatch.objects.filter(recipe=recipe).count() == 1


def test_create_batch_and_associate_never_touches_a_cooked_meal(api, user, make_recipe, make_meal_plan):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    other = make_recipe(user, 'Salade')
    today = user_today(user)
    cooked = make_meal_plan(user, day=today, meal_time='dinner', recipes=[recipe], confirmed=True)
    cooked_batches = list(cooked.meal_plan_recipe_batches.values_list('id', flat=True))

    for rid in (recipe.id, other.id):
        resp = client.post(
            CBA_URL, {'recipe_id': rid, 'dates': [{'date': today.isoformat(), 'meal_time': 'dinner'}]}, format='json'
        )
        assert resp.status_code == 201, resp.data
        new_id = resp.data['meal_plans'][0]['id']
        assert new_id != cooked.id
        new_meal = MealPlan.objects.get(id=new_id)
        assert new_meal.meal_time == 'other' and new_meal.date == today and not new_meal.confirmed

    assert list(cooked.meal_plan_recipe_batches.values_list('id', flat=True)) == cooked_batches


def test_create_batch_and_associate_adds_other_recipe_to_open_meal(api, user, make_recipe, make_meal_plan):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    salad = make_recipe(user, 'Salade')
    today = user_today(user)
    meal = make_meal_plan(user, day=today, meal_time='dinner', slot_key='dinner', recipes=[risotto])

    resp = client.post(
        CBA_URL,
        {'recipe_id': salad.id, 'dates': [{'date': today.isoformat(), 'meal_time': 'dinner'}]},
        format='json',
    )
    assert resp.status_code == 201
    assert resp.data['meal_plans'][0]['id'] == meal.id
    assert sorted(meal.meal_plan_recipe_batches.values_list('recipe_batch__recipe_id', flat=True)) == sorted(
        [risotto.id, salad.id]
    )


def test_batch_apply_to_dates_checks_recipe_not_batch(api, user, make_recipe, make_meal_plan):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    day = user_today(user) + timedelta(days=2)
    meal = make_meal_plan(user, day=day, meal_time='dinner', slot_key='dinner', recipes=[recipe])
    # Un autre batch de la même recette (visible : il est dans un repas d'un autre jour).
    source = make_meal_plan(user, day=day + timedelta(days=1), meal_time='lunch', recipes=[recipe])
    other_batch = source.meal_plan_recipe_batches.get().recipe_batch

    resp = client.post(
        f'/api/recipe-batches/{other_batch.id}/apply-to-dates/',
        {'date_keys': [day.isoformat()], 'meal_time': 'dinner'},
        format='json',
    )
    assert resp.status_code == 201, resp.data
    assert meal.meal_plan_recipe_batches.count() == 1

    meal.confirmed = True
    meal.save(update_fields=['confirmed'])
    resp = client.post(
        f'/api/recipe-batches/{other_batch.id}/apply-to-dates/',
        {'date_keys': [day.isoformat()], 'meal_time': 'dinner'},
        format='json',
    )
    assert resp.status_code == 201
    assert resp.data[0]['id'] != meal.id and meal.meal_plan_recipe_batches.count() == 1


# ---------------------------------------------------------------------------
# Ligne prévue pour une recette
# ---------------------------------------------------------------------------
def test_planned_for_recipe_prefers_soonest_dated_line(api, user, make_recipe):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    today = user_today(user)

    resp = client.get(PLANNED_URL, {'recipe_id': recipe.id})
    assert resp.status_code == 200 and resp.data == {'planned': None}

    undated = client.post(BASKET_URL, {'recipe_id': recipe.id}, format='json').data
    resp = client.get(PLANNED_URL, {'recipe_id': recipe.id})
    planned = resp.data['planned']
    assert planned['basket_item_id'] == undated['id'] and planned['date'] is None
    assert planned['status'] == 'todo' and planned['is_today'] is False

    # Ligne datée dans 6 jours (éventuellement la semaine suivante) : préférée à la non datée.
    in_six = today + timedelta(days=6)
    dated = client.post(
        BASKET_URL, {'recipe_id': recipe.id, 'date': in_six.isoformat(), 'meal_time': 'lunch'}, format='json'
    ).data
    planned = client.get(PLANNED_URL, {'recipe_id': recipe.id}).data['planned']
    assert planned['basket_item_id'] == dated['id']
    assert planned['date'] == in_six.isoformat() and planned['meal_time'] == 'lunch'
    assert planned['meal_plan_id'] == dated['meal_plan']['id'] and planned['recipe_batch_id']

    # Même réponse via le dish_key.
    assert client.get(PLANNED_URL, {'dish_key': f'r-{recipe.id}'}).data['planned']['basket_item_id'] == dated['id']


def test_planned_for_recipe_ignores_cooked_carried_over_far_and_others(api, user, make_user, make_recipe):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    today = user_today(user)
    week = current_week_start(user)

    # Datée dans 9 jours (forcément hors semaine courante) → ignorée.
    far = today + timedelta(days=9)
    client.post(BASKET_URL, {'recipe_id': recipe.id, 'date': far.isoformat()}, format='json')
    # Ligne d'un autre utilisateur → ignorée (HW3 élargira au foyer).
    other = make_user()
    api.as_user(other).post(BASKET_URL, {'recipe_id': recipe.id}, format='json')
    # Ligne non datée de la semaine prochaine → ignorée.
    client = api.as_user(user)
    client.post(BASKET_URL, {'recipe_id': recipe.id, 'week': (week + timedelta(days=14)).isoformat()}, format='json')
    # Ligne reportée → ignorée.
    old = BasketItem.objects.create(user=user, week_start=week, recipe=recipe, label=recipe.title)
    copy = BasketItem.objects.create(user=user, week_start=week + timedelta(days=14), recipe=recipe, label='x')
    old.carried_over_to = copy
    old.save()

    assert client.get(PLANNED_URL, {'recipe_id': recipe.id}).data['planned'] is None

    # Ligne cuisinée → ignorée.
    item = client.post(BASKET_URL, {'recipe_id': recipe.id, 'date': today.isoformat()}, format='json').data
    MealPlan.objects.filter(id=item['meal_plan']['id']).update(confirmed=True)
    assert client.get(PLANNED_URL, {'recipe_id': recipe.id}).data['planned'] is None


def test_planned_for_label_dish_key(api, user):
    client = api.as_user(user)
    item = client.post(BASKET_URL, {'label': 'Les pâtes au pesto'}, format='json').data
    planned = client.get(PLANNED_URL, {'dish_key': 'l-pate-au-pesto'}).data['planned']
    assert planned['basket_item_id'] == item['id'] and planned['recipe_id'] is None
    assert client.get(PLANNED_URL).status_code == 400


# ---------------------------------------------------------------------------
# Cuisiner maintenant (ligne)
# ---------------------------------------------------------------------------
def test_cook_now_without_line_creates_a_line_dated_today_idempotently(api, user, make_recipe):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    today = user_today(user)

    first = client.post(COOK_NOW_URL, {'recipe_id': recipe.id}, format='json')
    assert first.status_code == 201, first.data
    assert first.data['created'] is True
    item = first.data['basket_item']
    assert item['status'] == 'planned' and item['meal_plan']['date'] == today.isoformat()
    assert first.data['meal_plan_id'] == item['meal_plan']['id'] == first.data['meal_plan']['id']
    meal = MealPlan.objects.get(id=first.data['meal_plan_id'])
    (mprb,) = meal.meal_plan_recipe_batches.all()
    assert mprb.recipe_batch_id == first.data['recipe_batch_id'] == item['recipe_batch_id']

    second = client.post(COOK_NOW_URL, {'recipe_id': recipe.id}, format='json')
    assert second.status_code == 200 and second.data['created'] is False
    assert second.data['basket_item']['id'] == item['id']
    assert second.data['meal_plan_id'] == first.data['meal_plan_id']
    assert second.data['recipe_batch_id'] == first.data['recipe_batch_id']
    assert BasketItem.objects.filter(user=user).count() == 1
    assert MealPlan.objects.filter(user=user).count() == 1
    assert RecipeBatch.objects.filter(recipe=recipe).count() == 1


def test_cook_now_reuses_planned_line_and_dates_it_today(api, user, make_recipe):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    today = user_today(user)
    in_three = today + timedelta(days=3)
    line = client.post(
        BASKET_URL, {'recipe_id': recipe.id, 'date': in_three.isoformat(), 'meal_time': 'dinner'}, format='json'
    ).data
    old_meal_id = line['meal_plan']['id']
    batch_id = line['recipe_batch_id']

    resp = client.post(COOK_NOW_URL, {'recipe_id': recipe.id}, format='json')
    assert resp.status_code == 200, resp.data
    assert resp.data['created'] is False and resp.data['rescheduled'] is True
    assert resp.data['basket_item']['id'] == line['id']
    assert resp.data['basket_item']['meal_plan']['date'] == today.isoformat()
    assert resp.data['recipe_batch_id'] == batch_id  # même batch (liste de courses conservée)
    assert not MealPlan.objects.filter(id=old_meal_id).exists()  # repas créé pour elle, vide → supprimé
    assert BasketItem.objects.filter(user=user).count() == 1


def test_cook_now_undated_line_and_by_basket_item_id(api, user, make_recipe, make_meal_plan):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    other = make_recipe(user, 'Salade')
    today = user_today(user)
    # Dîner d'aujourd'hui déjà prévu avec une autre recette : la ligne ne s'y mélange pas.
    dinner = make_meal_plan(user, day=today, meal_time='dinner', slot_key='dinner', recipes=[other])
    line = client.post(BASKET_URL, {'recipe_id': recipe.id}, format='json').data

    resp = client.post(COOK_NOW_URL, {'basket_item_id': line['id']}, format='json')
    assert resp.status_code == 200, resp.data
    meal = MealPlan.objects.get(id=resp.data['meal_plan_id'])
    assert meal.id != dinner.id and meal.date == today and meal.meal_time == 'other'
    assert list(meal.meal_plan_recipe_batches.values_list('recipe_batch__recipe_id', flat=True)) == [recipe.id]
    assert dinner.meal_plan_recipe_batches.count() == 1

    # Ligne cuisinée → erreur lisible ; ligne d'un autre → 404.
    meal.confirmed = True
    meal.save(update_fields=['confirmed'])
    resp = client.post(COOK_NOW_URL, {'basket_item_id': line['id']}, format='json')
    assert resp.status_code == 400 and resp.data['code'] == 'already_cooked'
    # Mais « Cuisiner maintenant » sur la recette crée une nouvelle ligne (recuisiner).
    resp = client.post(COOK_NOW_URL, {'recipe_id': recipe.id}, format='json')
    assert resp.status_code == 201 and resp.data['meal_plan_id'] != meal.id


def test_cook_now_errors(api, user, make_user, make_recipe):
    client = api.as_user(user)
    secret = make_recipe(make_user(), 'Secret', is_public=False)
    assert client.post(COOK_NOW_URL, {}, format='json').status_code == 400
    resp = client.post(COOK_NOW_URL, {'recipe_id': secret.id}, format='json')
    assert resp.status_code == 404 and not BasketItem.objects.filter(user=user).exists()
    other_line = BasketItem.objects.create(user=make_user(), week_start=current_week_start(user), label='Quiche')
    assert client.post(COOK_NOW_URL, {'basket_item_id': other_line.id}, format='json').status_code == 404
    free = client.post(BASKET_URL, {'label': 'Quiche'}, format='json').data
    resp = client.post(COOK_NOW_URL, {'basket_item_id': free['id']}, format='json')
    assert resp.status_code == 400 and resp.data['code'] == 'no_recipe'


def test_cook_now_then_cooked_ticks_the_line(api, user, make_recipe):
    client = api.as_user(user)
    recipe = make_recipe(user, 'Risotto')
    resp = client.post(COOK_NOW_URL, {'recipe_id': recipe.id}, format='json')
    item_id = resp.data['basket_item']['id']
    cooked = client.post('/api/posts/cooked/', {'basket_item_id': item_id}, format='json')
    assert cooked.status_code in (200, 201), cooked.data
    assert client.get(f'{BASKET_URL}{item_id}/').data['status'] == 'cooked'
    assert Post.objects.filter(meal_plan_id=resp.data['meal_plan_id']).exists()
    assert client.get(PLANNED_URL, {'recipe_id': recipe.id}).data['planned'] is None


# ---------------------------------------------------------------------------
# Rapport des doublons (lecture seule)
# ---------------------------------------------------------------------------
def test_report_duplicate_recipe_in_meals_is_read_only(user, make_recipe, make_meal_plan):
    recipe = make_recipe(user, 'Risotto')
    meal = make_meal_plan(user, meal_time='dinner', recipes=[recipe, recipe, recipe])
    make_meal_plan(user, meal_time='lunch', recipes=[recipe])
    before = MealPlanRecipeBatch.objects.count()

    out = StringIO()
    call_command('report_duplicate_recipe_in_meals', stdout=out)
    text = out.getvalue()
    assert f'{meal.id}\t' in text and '\t3\t' in text and '1 doublon(s)' in text
    assert MealPlanRecipeBatch.objects.count() == before

    out = StringIO()
    call_command('report_duplicate_recipe_in_meals', '--since', '2999-01-01', stdout=out)
    assert 'Aucun repas' in out.getvalue()
