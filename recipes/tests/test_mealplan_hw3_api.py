"""HW3 : semaine du foyer partagée (moi + mes liens de foyer compte acceptés, union à la lecture)."""

from datetime import timedelta

import pytest

from accounts.models import HouseholdMember
from recipes.models import BasketItem, MealPlan, Post
from recipes.services.basket_service import user_today, week_owner_ids

pytestmark = pytest.mark.django_db

BASKET_URL = '/api/basket/'


@pytest.fixture(autouse=True)
def _clear_cache():
    from django.core.cache import cache

    cache.clear()


def _client(user):
    """Un client par personne (le fixture `api` est un client unique ré-authentifié)."""
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _link(a, b, status=HouseholdMember.STATUS_ACCEPTED):
    return HouseholdMember.objects.create(owner=a, user=b, status=status)


@pytest.fixture
def couple(make_user):
    guillaume = make_user('guillaume', first_name='Guillaume')
    pauline = make_user('pauline', first_name='Pauline')
    link = _link(guillaume, pauline)
    return guillaume, pauline, link


def _add(client, **data):
    return client.post(BASKET_URL, data, format='json')


def _week_ids(client):
    res = client.get(BASKET_URL)
    assert res.status_code == 200, res.data
    return {i['id']: i for i in res.data['items']}


# ---------------------------------------------------------------------------
# Lecture : une seule semaine pour le foyer
# ---------------------------------------------------------------------------
def test_linked_users_see_the_same_week_with_added_by(couple, make_recipe):
    guillaume, pauline, _ = couple
    g, p = _client(guillaume), _client(pauline)
    risotto = make_recipe(guillaume, 'Risotto')
    mine = _add(g, recipe_id=risotto.id)
    hers = _add(p, label='Quiche')
    assert mine.status_code == 201 and hers.status_code == 201
    assert mine.data['added_by'] is None  # ma ligne : rien à afficher

    seen_by_g = _week_ids(g)
    seen_by_p = _week_ids(p)
    assert set(seen_by_g) == set(seen_by_p) == {mine.data['id'], hers.data['id']}
    assert seen_by_g[hers.data['id']]['added_by']['first_name'] == 'Pauline'
    assert seen_by_g[hers.data['id']]['added_by']['id'] == pauline.id
    assert seen_by_g[mine.data['id']]['added_by'] is None
    assert seen_by_p[mine.data['id']]['added_by']['first_name'] == 'Guillaume'
    # Positions partagées : la ligne de Pauline vient après celle de Guillaume.
    assert seen_by_p[hers.data['id']]['position'] > seen_by_p[mine.data['id']]['position']
    # Les lignes gardent leur propriétaire.
    assert BasketItem.objects.get(id=hers.data['id']).user_id == pauline.id


def test_pending_link_and_named_entries_share_nothing(make_user, make_recipe):
    guillaume, lea = make_user('guillaume'), make_user('lea')
    _link(guillaume, lea, status=HouseholdMember.STATUS_PENDING)
    HouseholdMember.objects.create(owner=guillaume, name='Jules', is_child=True)
    assert week_owner_ids(guillaume) == [guillaume.id]

    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id).data
    lea_client = _client(lea)
    assert _week_ids(lea_client) == {}
    assert lea_client.get(f'{BASKET_URL}{line["id"]}/').status_code == 404
    assert _add(lea_client, recipe_id=risotto.id).status_code == 201  # pas de doublon entre eux


def test_unrelated_user_gets_404_on_household_lines_and_meals(couple, make_user, make_recipe):
    guillaume, _pauline, _ = couple
    stranger = make_user('tom')
    risotto = make_recipe(guillaume, 'Risotto')
    day = user_today(guillaume) + timedelta(days=1)
    line = _add(_client(guillaume), recipe_id=risotto.id, date=day.isoformat()).data
    s = _client(stranger)
    assert s.get(f'{BASKET_URL}{line["id"]}/').status_code == 404
    assert s.post(f'{BASKET_URL}{line["id"]}/schedule/', {'date': day.isoformat()}, format='json').status_code == 404
    assert s.delete(f'{BASKET_URL}{line["id"]}/').status_code == 404
    assert s.get(f'/api/meal-plans/{line["meal_plan"]["id"]}/').status_code == 404
    assert BasketItem.objects.filter(id=line['id']).exists()


# ---------------------------------------------------------------------------
# Écriture : chacun modifie toutes les lignes du foyer
# ---------------------------------------------------------------------------
def test_partner_can_edit_schedule_unschedule_and_remove_my_line(couple, make_recipe):
    guillaume, pauline, _ = couple
    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id).data
    p = _client(pauline)

    patched = p.patch(f'{BASKET_URL}{line["id"]}/', {'servings': 3}, format='json')
    assert patched.status_code == 200 and patched.data['servings'] == 3

    day = user_today(pauline) + timedelta(days=2)
    scheduled = p.post(f'{BASKET_URL}{line["id"]}/schedule/', {'date': day.isoformat()}, format='json')
    assert scheduled.status_code == 200, scheduled.data
    assert scheduled.data['status'] == 'planned'
    meal = MealPlan.objects.get(id=scheduled.data['meal_plan']['id'])
    assert meal.user_id == guillaume.id  # le repas créé appartient au propriétaire de la ligne

    # Pauline gère ce repas comme le sien (détail, ajout de recettes) ; il n'est pas « invité ».
    detail = p.get(f'/api/meal-plans/{meal.id}/')
    assert detail.status_code == 200
    assert detail.data['is_household'] is True
    tarte = make_recipe(pauline, 'Tarte')
    added = p.post(f'/api/meal-plans/{meal.id}/add-recipes/', {'recipe_ids': [tarte.id]}, format='json')
    assert added.status_code == 200 and added.data['added_recipe_ids'] == [tarte.id]
    assert _client(guillaume).get(f'/api/meal-plans/{meal.id}/').data['is_household'] is False

    unscheduled = p.delete(f'{BASKET_URL}{line["id"]}/schedule/')
    assert unscheduled.status_code == 200 and unscheduled.data['status'] == 'todo'

    assert p.delete(f'{BASKET_URL}{line["id"]}/').status_code == 204
    assert not BasketItem.objects.filter(id=line['id']).exists()


def test_scheduling_on_the_same_slot_joins_the_household_meal(couple, make_recipe):
    guillaume, pauline, _ = couple
    day = user_today(guillaume) + timedelta(days=1)
    risotto = make_recipe(guillaume, 'Risotto')
    salade = make_recipe(pauline, 'Salade')
    g_line = _add(_client(guillaume), recipe_id=risotto.id, date=day.isoformat(), meal_time='dinner').data
    p_line = _add(_client(pauline), recipe_id=salade.id, date=day.isoformat(), meal_time='dinner').data
    assert p_line['meal_plan']['id'] == g_line['meal_plan']['id']  # « jeudi soir » = un seul repas
    assert MealPlan.objects.filter(date=day, slot_key='dinner').count() == 1


def test_meal_lists_do_not_include_partner_meals_and_unrelated_meals_stay_private(couple, make_recipe, make_meal_plan):
    guillaume, pauline, _ = couple
    day = user_today(guillaume) + timedelta(days=1)
    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id, date=day.isoformat()).data
    private_meal = make_meal_plan(guillaume, day=day, meal_time='lunch', recipes=[risotto])  # sans ligne
    p = _client(pauline)

    assert p.get(f'/api/meal-plans/{line["meal_plan"]["id"]}/').status_code == 200
    assert p.get(f'/api/meal-plans/{private_meal.id}/').status_code == 404
    listed = p.get('/api/meal-plans/', {'minimal': 'true'})
    assert listed.status_code == 200
    rows = listed.data if isinstance(listed.data, list) else listed.data.get('results', [])
    assert all(r['id'] != line['meal_plan']['id'] for r in rows)


# ---------------------------------------------------------------------------
# Détection (HW1/HW2) à l'échelle du foyer
# ---------------------------------------------------------------------------
def test_duplicate_detection_across_household(couple, make_recipe):
    guillaume, pauline, _ = couple
    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id).data

    dup = _add(_client(pauline), recipe_id=risotto.id)
    assert dup.status_code == 409
    assert dup.data['code'] == 'already_planned'
    assert dup.data['planned']['basket_item_id'] == line['id']
    assert dup.data['planned']['added_by']['first_name'] == 'Guillaume'
    assert _add(_client(pauline), recipe_id=risotto.id, allow_duplicate=True).status_code == 201


def test_planned_for_recipe_and_cook_now_find_partner_line(couple, make_recipe):
    guillaume, pauline, _ = couple
    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id).data
    p = _client(pauline)

    planned = p.get(f'{BASKET_URL}planned-for-recipe/', {'recipe_id': risotto.id})
    assert planned.status_code == 200
    assert planned.data['planned']['basket_item_id'] == line['id']
    assert planned.data['planned']['user_id'] == guillaume.id

    cooked_now = p.post(f'{BASKET_URL}cook-now/', {'recipe_id': risotto.id}, format='json')
    assert cooked_now.status_code == 200, cooked_now.data
    assert cooked_now.data['created'] is False
    assert cooked_now.data['basket_item']['id'] == line['id']
    assert BasketItem.objects.filter(recipe=risotto).count() == 1


def test_partner_private_recipe_is_usable_from_the_shared_week(couple, make_recipe):
    guillaume, pauline, _ = couple
    secret = make_recipe(guillaume, 'Sauce secrète', is_public=False)
    line = _add(_client(guillaume), recipe_id=secret.id).data
    p = _client(pauline)
    assert p.get(f'/api/recipes/{secret.id}/').status_code == 200
    res = p.post(f'{BASKET_URL}cook-now/', {'basket_item_id': line['id']}, format='json')
    assert res.status_code == 200, res.data


# ---------------------------------------------------------------------------
# « J'ai cuisiné » : une ligne, cochée pour tout le foyer ; le post est à celui qui logue
# ---------------------------------------------------------------------------
def test_partner_logs_cooked_on_my_dated_line(couple, make_recipe):
    guillaume, pauline, _ = couple
    today = user_today(guillaume)
    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id, date=today.isoformat()).data
    meal_id = line['meal_plan']['id']

    res = _client(pauline).post(
        '/api/posts/cooked/',
        {'basket_item_id': line['id'], 'meal_plan_id': meal_id, 'publish': False},
        format='json',
    )
    assert res.status_code in (200, 201), res.data
    post = Post.objects.get(meal_plan_id=meal_id)
    assert post.user_id == pauline.id
    meal = MealPlan.objects.get(id=meal_id)
    assert meal.confirmed is True and meal.user_id == guillaume.id
    assert _week_ids(_client(guillaume))[line['id']]['status'] == 'cooked'
    assert _week_ids(_client(pauline))[line['id']]['status'] == 'cooked'


def test_partner_logs_cooked_on_my_undated_line(couple, make_recipe):
    guillaume, pauline, _ = couple
    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id).data
    res = _client(pauline).post('/api/posts/cooked/', {'basket_item_id': line['id'], 'publish': False}, format='json')
    assert res.status_code in (200, 201), res.data
    assert _week_ids(_client(guillaume))[line['id']]['status'] == 'cooked'


def test_guest_still_cannot_log_the_host_meal(couple, make_user, make_recipe):
    from recipes.models import MealInvitation

    guillaume, _pauline, _ = couple
    friend = make_user('tom')
    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id, date=user_today(guillaume).isoformat()).data
    meal = MealPlan.objects.get(id=line['meal_plan']['id'])
    MealInvitation.objects.create(inviter=guillaume, invitee=friend, meal_plan=meal, status='accepted')
    res = _client(friend).post('/api/posts/cooked/', {'meal_plan_id': meal.id, 'publish': False}, format='json')
    assert res.status_code == 403 and res.data['code'] == 'not_meal_plan_owner'


# ---------------------------------------------------------------------------
# Courses, report
# ---------------------------------------------------------------------------
def test_shopping_list_from_the_household_week(couple, make_recipe):
    guillaume, pauline, _ = couple
    risotto = make_recipe(guillaume, 'Risotto', ingredients=['riz'])
    quiche = make_recipe(pauline, 'Quiche', ingredients=['oeufs'])
    g_line = _add(_client(guillaume), recipe_id=risotto.id).data
    p_line = _add(_client(pauline), recipe_id=quiche.id).data

    res = _client(pauline).post(f'{BASKET_URL}shopping-list/', {}, format='json')
    assert res.status_code == 201, res.data
    assert set(res.data['added_item_ids']) == {g_line['id'], p_line['id']}


def test_carry_over_takes_the_household_lines_and_keeps_owners(couple, make_recipe):
    guillaume, pauline, _ = couple
    risotto = make_recipe(guillaume, 'Risotto')
    last_week = (user_today(guillaume) - timedelta(days=7)).isoformat()
    old = _add(_client(guillaume), recipe_id=risotto.id, week=last_week).data

    p = _client(pauline)
    assert p.get(BASKET_URL).data['previous_week']['open_count'] == 1
    res = p.post(f'{BASKET_URL}carry-over/', {}, format='json')
    assert res.status_code == 201, res.data
    copy = BasketItem.objects.get(id=old['id']).carried_over_to
    assert copy is not None and copy.user_id == guillaume.id


# ---------------------------------------------------------------------------
# Retirer un membre, non-transitivité
# ---------------------------------------------------------------------------
def test_unlinking_stops_sharing_and_lines_stay_with_their_owner(couple, make_recipe):
    guillaume, pauline, link = couple
    risotto = make_recipe(guillaume, 'Risotto')
    g_line = _add(_client(guillaume), recipe_id=risotto.id).data
    p_line = _add(_client(pauline), label='Quiche').data

    removed = _client(pauline).delete(f'/api/household/members/{link.id}/')
    assert removed.status_code == 200, removed.data

    g, p = _client(guillaume), _client(pauline)
    assert set(_week_ids(g)) == {g_line['id']}
    assert set(_week_ids(p)) == {p_line['id']}
    assert p.get(f'{BASKET_URL}{g_line["id"]}/').status_code == 404
    assert BasketItem.objects.get(id=g_line['id']).user_id == guillaume.id
    assert BasketItem.objects.get(id=p_line['id']).user_id == pauline.id
    assert _add(p, recipe_id=risotto.id).status_code == 201  # plus de doublon du foyer


def test_household_links_are_not_transitive(make_user, make_recipe):
    a, b, c = make_user('alice'), make_user('bob'), make_user('chloe')
    _link(a, b)
    _link(c, a)  # lien dans l'autre sens : réciproque une fois accepté
    assert sorted(week_owner_ids(a)) == sorted([a.id, b.id, c.id])
    assert sorted(week_owner_ids(b)) == sorted([a.id, b.id])

    c_line = _add(_client(c), label='Gratin').data
    b_line = _add(_client(b), label='Soupe').data
    assert set(_week_ids(_client(a))) == {c_line['id'], b_line['id']}
    assert set(_week_ids(_client(b))) == {b_line['id']}
    assert _client(b).get(f'{BASKET_URL}{c_line["id"]}/').status_code == 404
    assert _add(_client(b), label='Gratin').status_code == 201  # le gratin de Chloé n'est pas un doublon pour Bob


def test_partner_finishing_cooking_mode_marks_the_household_meal_cooked(couple, make_recipe):
    guillaume, pauline, _ = couple
    risotto = make_recipe(guillaume, 'Risotto')
    line = _add(_client(guillaume), recipe_id=risotto.id).data
    started = _client(pauline).post(f'{BASKET_URL}cook-now/', {'basket_item_id': line['id']}, format='json')
    assert started.status_code == 200, started.data
    batch_id = started.data['recipe_batch_id']

    done = _client(pauline).post(f'/api/recipe-batches/{batch_id}/complete_cooking/', {}, format='json')
    assert done.status_code in (200, 201), done.data
    assert MealPlan.objects.get(id=started.data['meal_plan_id']).confirmed is True
    assert _week_ids(_client(guillaume))[line['id']]['status'] == 'cooked'
