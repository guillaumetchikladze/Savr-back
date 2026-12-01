"""HW3b : retrait de lien (lignes re-datées chez leur propriétaire), droits foyer élargis, mémo par requête."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import HouseholdMember
from recipes.models import BasketItem, MealPlan, MealPlanRecipeBatch, Post
from recipes.services.basket_service import user_today, week_owner_ids
from recipes.services.meal_plan_service import propose_meal_deletion_data

pytestmark = pytest.mark.django_db

BASKET_URL = '/api/basket/'


@pytest.fixture(autouse=True)
def _clear_cache():
    from django.core.cache import cache

    cache.clear()


def _client(user):
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(user=user)
    return client


@pytest.fixture
def couple(make_user):
    guillaume = make_user('guillaume', first_name='Guillaume')
    pauline = make_user('pauline', first_name='Pauline')
    link = HouseholdMember.objects.create(owner=guillaume, user=pauline, status=HouseholdMember.STATUS_ACCEPTED)
    return guillaume, pauline, link


def _add(client, **data):
    res = client.post(BASKET_URL, data, format='json')
    assert res.status_code == 201, res.data
    return res.data


def _shared_dinner(couple, make_recipe):
    """Guillaume a un dîner avec Risotto ; Pauline y rejoint avec sa Salade (même repas, propriétaire Guillaume)."""
    guillaume, pauline, link = couple
    day = user_today(guillaume) + timedelta(days=1)
    g_line = _add(_client(guillaume), recipe_id=make_recipe(guillaume, 'Risotto').id, date=day.isoformat())
    p_line = _add(_client(pauline), recipe_id=make_recipe(pauline, 'Salade').id, date=day.isoformat())
    assert p_line['meal_plan']['id'] == g_line['meal_plan']['id']
    return day, g_line, p_line, link


# ---------------------------------------------------------------------------
# Retrait du lien : la ligne repasse sur un repas de son propriétaire
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('remover', ['pauline', 'guillaume'])
def test_unlink_reschedules_line_on_owner_own_meal(couple, make_recipe, remover):
    guillaume, pauline, _ = couple
    day, g_line, p_line, link = _shared_dinner(couple, make_recipe)

    res = _client(pauline if remover == 'pauline' else guillaume).delete(f'/api/household/members/{link.id}/')
    assert res.status_code == 200, res.data

    p_item = BasketItem.objects.get(id=p_line['id'])
    g_item = BasketItem.objects.get(id=g_line['id'])
    assert p_item.meal_plan.user_id == pauline.id
    assert (p_item.meal_plan.date, p_item.meal_plan.slot_key) == (day, 'dinner')
    assert g_item.meal_plan.user_id == guillaume.id and g_item.meal_plan_id != p_item.meal_plan_id
    # Le dîner de Guillaume ne garde que son plat ; celui de Pauline porte sa Salade.
    assert MealPlanRecipeBatch.objects.filter(meal_plan=g_item.meal_plan).count() == 1
    assert [b.recipe_batch.recipe.title for b in MealPlanRecipeBatch.objects.filter(meal_plan=p_item.meal_plan)] == [
        'Salade'
    ]
    # Elle reste datée et visible chez son propriétaire, accessible à lui seul.
    assert p_line['id'] in {i['id'] for i in _client(pauline).get(BASKET_URL).data['items']}
    assert _client(pauline).get(f'/api/meal-plans/{p_item.meal_plan_id}/').status_code == 200
    assert _client(guillaume).get(f'/api/meal-plans/{p_item.meal_plan_id}/').status_code == 404


def test_unlink_by_block_also_reschedules(couple, make_recipe):
    guillaume, pauline, _ = couple
    _day, _g_line, p_line, _ = _shared_dinner(couple, make_recipe)
    from accounts.services import household_service

    household_service.sever_household(guillaume, pauline)
    assert BasketItem.objects.get(id=p_line['id']).meal_plan.user_id == pauline.id
    assert week_owner_ids(pauline) == [pauline.id]


def test_unlink_leaves_cooked_and_posted_meals_alone(couple, make_recipe):
    guillaume, pauline, link = couple
    day, _g_line, p_line, _ = _shared_dinner(couple, make_recipe)
    MealPlan.objects.filter(id=p_line['meal_plan']['id']).update(confirmed=True)
    next_day = day + timedelta(days=1)
    g2 = _add(_client(guillaume), label='Soupe', date=next_day.isoformat())
    p2 = _add(_client(pauline), label='Tarte', date=next_day.isoformat(), meal_time='lunch')
    Post.objects.create(user=guillaume, meal_plan_id=p2['meal_plan']['id'], is_published=True)
    before = dict(BasketItem.objects.filter(user=pauline).values_list('id', 'meal_plan_id'))

    assert _client(pauline).delete(f'/api/household/members/{link.id}/').status_code == 200
    after = dict(BasketItem.objects.filter(user=pauline).values_list('id', 'meal_plan_id'))
    assert after == before  # confirmé / posté : historique intact
    assert BasketItem.objects.get(id=g2['id']).meal_plan.user_id == guillaume.id


def test_declining_a_pending_request_moves_nothing(make_user):
    guillaume, lea = make_user('guillaume'), make_user('lea')
    link = HouseholdMember.objects.create(owner=guillaume, user=lea, status=HouseholdMember.STATUS_PENDING)
    item = _add(_client(lea), label='Quiche', date=(user_today(lea) + timedelta(days=1)).isoformat())
    meal_id = item['meal_plan']['id']
    assert _client(lea).post(f'/api/household/requests/{link.id}/decline/').status_code == 200
    assert BasketItem.objects.get(id=item['id']).meal_plan_id == meal_id


# ---------------------------------------------------------------------------
# Droits élargis au foyer
# ---------------------------------------------------------------------------
def test_household_member_can_move_a_shared_meal_via_composer_slot(couple, make_user, make_recipe):
    guillaume, pauline, _ = couple
    day, g_line, _p_line, _ = _shared_dinner(couple, make_recipe)
    meal_id = g_line['meal_plan']['id']
    target = (day + timedelta(days=1)).isoformat()
    url = f'/api/meal-plans/{meal_id}/update-composer-slot/'

    res = _client(pauline).patch(url, {'date': target, 'meal_time': 'lunch'}, format='json')
    assert res.status_code == 200, res.data
    meal = MealPlan.objects.get(id=meal_id)
    assert (meal.user_id, meal.date.isoformat(), meal.meal_time) == (guillaume.id, target, 'lunch')

    stranger = _client(make_user('tom'))
    assert stranger.patch(url, {'date': target, 'meal_time': 'dinner'}, format='json').status_code in (403, 404)


def test_household_member_cannot_edit_partner_meal_without_shared_line(couple, make_meal_plan):
    guillaume, pauline, _ = couple
    private = make_meal_plan(guillaume, day=user_today(guillaume), meal_time='lunch')
    res = _client(pauline).patch(
        f'/api/meal-plans/{private.id}/update-composer-slot/',
        {'date': user_today(guillaume).isoformat(), 'meal_time': 'dinner'},
        format='json',
    )
    assert res.status_code in (403, 404)


def test_chat_meal_deletion_proposal_allowed_on_household_meal_only(couple, make_recipe, make_meal_plan):
    guillaume, pauline, _ = couple
    _day, g_line, _p_line, _ = _shared_dinner(couple, make_recipe)
    meal = MealPlan.objects.get(id=g_line['meal_plan']['id'])
    mprb = meal.meal_plan_recipe_batches.first()

    proposal = propose_meal_deletion_data(pauline, meal.id, mprb.recipe_batch_id)
    assert proposal.card_type == 'meal_deletion' and proposal.details['meal_plan_id'] == meal.id

    private = make_meal_plan(
        guillaume, day=user_today(guillaume), meal_time='lunch', recipes=[make_recipe(guillaume, 'X')]
    )
    pm = private.meal_plan_recipe_batches.first()
    with pytest.raises(ValueError):
        propose_meal_deletion_data(pauline, private.id, pm.recipe_batch_id)


# ---------------------------------------------------------------------------
# Mémo par requête de week_owner_ids
# ---------------------------------------------------------------------------
def test_basket_get_queries_the_household_link_once_per_request(couple, make_recipe):
    guillaume, pauline, _ = couple
    _add(_client(guillaume), recipe_id=make_recipe(guillaume, 'Risotto').id)
    _add(_client(pauline), label='Quiche')
    with CaptureQueriesContext(connection) as ctx:
        res = _client(pauline).get(BASKET_URL)
    assert res.status_code == 200 and len(res.data['items']) == 2
    # `account_partner_ids` : une seule requête (les lectures `household_for` du foyer des convives sont à part).
    partner_sql = [
        q['sql'] for q in ctx.captured_queries if '"owner_id" AS "owner_id"' in q['sql'] and 'U0' not in q['sql']
    ]
    assert len(partner_sql) == 1, partner_sql


def test_cache_is_inactive_outside_requests_and_cleared_on_link_changes(couple):
    guillaume, pauline, link = couple
    assert week_owner_ids(guillaume) == [guillaume.id, pauline.id]
    link.delete()
    assert week_owner_ids(guillaume) == [guillaume.id]


def test_cache_is_cleared_when_link_changes_inside_a_request(couple):
    from accounts import household_cache

    guillaume, pauline, link = couple
    token = household_cache._cache.set({})
    try:
        assert week_owner_ids(guillaume) == [guillaume.id, pauline.id]
        with CaptureQueriesContext(connection) as ctx:
            assert week_owner_ids(guillaume) == [guillaume.id, pauline.id]
        assert len(ctx.captured_queries) == 0
        link.delete()
        assert week_owner_ids(guillaume) == [guillaume.id]
    finally:
        household_cache._cache.reset(token)
