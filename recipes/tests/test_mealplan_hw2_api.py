"""HW2 : une seule porte d'entrée (la ligne de la semaine), détection de doublon, backfill, garde-fous."""

from datetime import date, timedelta
from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models import Notification
from chat.services import kitchen_tools
from recipes.models import BasketItem, MealPlan, MealPlanRecipeBatch, Post
from recipes.services.basket_service import backfill_basket_lines, current_week_start, user_today

pytestmark = pytest.mark.django_db

BASKET_URL = '/api/basket/'


@pytest.fixture(autouse=True)
def _clear_cache():
    from django.core.cache import cache

    cache.clear()


def _post(client, **data):
    return client.post(BASKET_URL, data, format='json')


# ---------------------------------------------------------------------------
# POST /basket/ : 409 already_planned, allow_duplicate
# ---------------------------------------------------------------------------
def test_adding_a_recipe_already_in_the_week_returns_409_with_the_line(api, user, make_recipe):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    first = _post(client, recipe_id=risotto.id)
    assert first.status_code == 201, first.data

    dup = _post(client, recipe_id=risotto.id)
    assert dup.status_code == 409
    assert dup.data['code'] == 'already_planned'
    planned = dup.data['planned']
    assert planned['basket_item_id'] == first.data['id'] and planned['date'] is None
    assert BasketItem.objects.filter(user=user).count() == 1

    forced = _post(client, recipe_id=risotto.id, allow_duplicate=True)
    assert forced.status_code == 201
    assert BasketItem.objects.filter(user=user, recipe=risotto).count() == 2


def test_duplicate_of_a_line_dated_within_7_days_and_free_text(api, user, make_recipe):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    day = user_today(user) + timedelta(days=6)  # souvent la semaine prochaine : fenêtre de 7 jours
    dated = _post(client, recipe_id=risotto.id, date=day.isoformat())
    assert dated.status_code == 201, dated.data

    dup = _post(client, recipe_id=risotto.id)
    assert dup.status_code == 409
    assert dup.data['planned']['date'] == day.isoformat()

    assert _post(client, label='Soupe de potiron').status_code == 201
    free_dup = _post(client, label='  soupe de POTIRON ')
    assert free_dup.status_code == 409 and free_dup.data['planned']['recipe_id'] is None


def test_cooked_line_is_not_a_duplicate(api, user, make_recipe):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    item = _post(client, recipe_id=risotto.id).data
    cooked = client.post('/api/posts/cooked/', {'basket_item_id': item['id'], 'publish': False}, format='json')
    assert cooked.status_code in (200, 201), cooked.data
    assert _post(client, recipe_id=risotto.id).status_code == 201


def test_adding_to_another_week_checks_that_week(api, user, make_recipe):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    assert _post(client, recipe_id=risotto.id).status_code == 201
    later = current_week_start(user) + timedelta(days=21)
    # Semaine dans 3 semaines : la ligne de la semaine courante ne compte pas…
    assert _post(client, recipe_id=risotto.id, week=later.isoformat()).status_code == 201
    # … mais une ligne de cette semaine-là, oui.
    dup = _post(client, recipe_id=risotto.id, week=(later + timedelta(days=2)).isoformat())
    assert dup.status_code == 409 and dup.data['planned']['week_start'] == later.isoformat()


def test_409_releases_the_client_request_id(api, user, make_recipe):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    assert _post(client, recipe_id=risotto.id).status_code == 201
    assert _post(client, recipe_id=risotto.id, client_request_id='gesture-1').status_code == 409
    retry = _post(client, recipe_id=risotto.id, client_request_id='gesture-1', allow_duplicate=True)
    assert retry.status_code == 201, retry.data
    replay = _post(client, recipe_id=risotto.id, client_request_id='gesture-1', allow_duplicate=True)
    assert replay.status_code == 200 and replay.data['id'] == retry.data['id']


def test_planifier_one_line_per_date_same_slot_is_deduplicated(api, user, make_recipe):
    """« Planifier » (page recette) : POST /basket/ daté ; même créneau rejoué → la même ligne (200)."""
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    today = user_today(user)
    d1, d2 = today + timedelta(days=1), today + timedelta(days=2)
    a = _post(client, recipe_id=risotto.id, date=d1.isoformat())
    assert a.status_code == 201 and a.data['meal_plan']['meal_time'] == 'dinner'
    assert _post(client, recipe_id=risotto.id, date=d2.isoformat()).status_code == 409
    b = _post(client, recipe_id=risotto.id, date=d2.isoformat(), meal_time='lunch', allow_duplicate=True)
    assert b.status_code == 201 and b.data['meal_plan']['meal_time'] == 'lunch'
    again = _post(client, recipe_id=risotto.id, date=d1.isoformat())
    assert again.status_code == 200 and again.data['id'] == a.data['id']
    assert BasketItem.objects.filter(user=user).count() == 2
    assert MealPlan.objects.filter(user=user).count() == 2


# ---------------------------------------------------------------------------
# « À mon tour », carry-over, chat plan_week
# ---------------------------------------------------------------------------
def test_my_turn_on_a_dish_already_planned_is_409_without_notification(api, user, make_user, follow, make_recipe):
    lea = make_user('lea')
    follow(user, lea)
    quiche = make_recipe(lea, 'Quiche', is_public=True)
    mp = MealPlan.objects.create(user=lea, date=date(2026, 11, 2), meal_time='dinner', confirmed=True)
    from recipes.models import RecipeBatch

    batch = RecipeBatch.objects.create(recipe=quiche, created_by=lea)
    MealPlanRecipeBatch.objects.create(meal_plan=mp, recipe_batch=batch, order=0)
    post = Post.objects.create(user=lea, meal_plan=mp, recipe_batch=batch, is_published=True)

    client = api.as_user(user)
    mine = _post(client, recipe_id=quiche.id)
    assert mine.status_code == 201

    resp = client.post(f'/api/posts/{post.id}/my-turn/', format='json')
    assert resp.status_code == 409 and resp.data['planned']['basket_item_id'] == mine.data['id']
    assert not Notification.objects.filter(user=lea, notification_type='a_mon_tour').exists()

    forced = client.post(f'/api/posts/{post.id}/my-turn/', {'allow_duplicate': True}, format='json')
    assert forced.status_code == 201 and forced.data['created']


def test_carry_over_merges_dishes_already_in_the_target_week(api, user, make_recipe):
    client = api.as_user(user)
    risotto, quiche = make_recipe(user, 'Risotto'), make_recipe(user, 'Quiche')
    last_week = (current_week_start(user) - timedelta(days=7)).isoformat()
    old_risotto = _post(client, recipe_id=risotto.id, week=last_week).data
    _post(client, recipe_id=quiche.id, week=last_week)
    current_risotto = _post(client, recipe_id=risotto.id).data

    resp = client.post('/api/basket/carry-over/', {}, format='json')
    assert resp.status_code == 201, resp.data
    assert resp.data['carried_over_count'] == 1
    assert [d['id'] for d in resp.data['already_planned']] == [old_risotto['id']]
    assert resp.data['already_planned'][0]['planned']['basket_item_id'] == current_risotto['id']
    titles = sorted(i['display_title'] for i in resp.data['week']['items'])
    assert titles == ['Quiche', 'Risotto']  # pas de 2e risotto
    assert resp.data['week']['previous_week']['open_count'] == 0  # plus de proposition « Reprendre »
    assert BasketItem.objects.get(id=old_risotto['id']).carried_over_to_id == current_risotto['id']


def test_carry_over_allow_duplicate_copies_everything(api, user, make_recipe):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    last_week = (current_week_start(user) - timedelta(days=7)).isoformat()
    _post(client, recipe_id=risotto.id, week=last_week)
    _post(client, recipe_id=risotto.id)
    resp = client.post('/api/basket/carry-over/', {'allow_duplicate': True}, format='json')
    assert resp.data['carried_over_count'] == 1 and resp.data['already_planned'] == []
    assert BasketItem.objects.filter(user=user, week_start=current_week_start(user), recipe=risotto).count() == 2


def test_chat_plan_week_skips_duplicates_and_reports_them(user, make_recipe):
    risotto, quiche = make_recipe(user, 'Risotto'), make_recipe(user, 'Quiche')
    first = kitchen_tools.plan_week_for_user(user, recipe_ids=[risotto.id], labels=['Soupe'])
    assert len(first.added) == 2

    second = kitchen_tools.plan_week_for_user(user, recipe_ids=[risotto.id, quiche.id], labels=['soupe'])
    assert [a.display_title for a in second.added] == ['Quiche']
    skipped = {s.label: s for s in second.skipped}
    assert skipped['Risotto'].reason == 'already_planned'
    assert skipped['Risotto'].basket_item_id == first.added[0].basket_item_id
    assert skipped['soupe'].reason == 'already_planned'  # même plat libre, casse près
    assert 'déjà' in second.message

    forced = kitchen_tools.plan_week_for_user(user, recipe_ids=[risotto.id], allow_duplicates=True)
    assert len(forced.added) == 1


def test_agent_has_no_bare_meal_plan_tools():
    from chat.services.agent_factory import AGENT_INSTRUCTIONS, AGENT_TOOLS

    names = {t.name for t in AGENT_TOOLS}
    assert 'create_meal_plan_slot' not in names and 'add_recipe_to_meal_plan' not in names
    assert 'create_meal_plan_slot' not in AGENT_INSTRUCTIONS and 'add_recipe_to_meal_plan' not in AGENT_INSTRUCTIONS
    assert 'already_planned' in AGENT_INSTRUCTIONS


# ---------------------------------------------------------------------------
# HW1 follow-ups : apply-to-dates, « J'ai cuisiné » d'une ligne datée un autre jour
# ---------------------------------------------------------------------------
def test_meal_plan_apply_to_dates_never_overwrites_a_cooked_or_posted_meal(api, user, make_recipe, make_meal_plan):
    client = api.as_user(user)
    risotto, salade, gratin = make_recipe(user, 'Risotto'), make_recipe(user, 'Salade'), make_recipe(user, 'Gratin')
    today = user_today(user)
    source = make_meal_plan(user, day=today + timedelta(days=1), meal_time='dinner', recipes=[risotto])
    cooked = make_meal_plan(user, day=today, meal_time='dinner', recipes=[salade], confirmed=True)
    posted_day = today - timedelta(days=1)
    posted = make_meal_plan(user, day=posted_day, meal_time='dinner', recipes=[gratin])
    Post.objects.create(user=user, meal_plan=posted, is_published=False)
    free_day = today + timedelta(days=2)
    free = make_meal_plan(user, day=free_day, meal_time='dinner', recipes=[salade])

    resp = client.post(
        f'/api/meal-plans/{source.id}/apply-to-dates/',
        {'date_keys': [today.isoformat(), posted_day.isoformat(), free_day.isoformat()], 'meal_time': 'dinner'},
        format='json',
    )
    assert resp.status_code == 201, resp.data
    ids = [m['id'] for m in resp.data]
    assert cooked.id not in ids and posted.id not in ids and free.id in ids
    # Repas cuisiné / posté intacts.
    assert list(cooked.meal_plan_recipe_batches.values_list('recipe_batch__recipe_id', flat=True)) == [salade.id]
    assert list(posted.meal_plan_recipe_batches.values_list('recipe_batch__recipe_id', flat=True)) == [gratin.id]
    for mp in MealPlan.objects.filter(id__in=ids).exclude(id=free.id):
        assert mp.meal_time == 'other' and not mp.confirmed
        assert list(mp.meal_plan_recipe_batches.values_list('recipe_batch__recipe_id', flat=True)) == [risotto.id]
    # Repas libre : remplacé comme avant.
    assert list(free.meal_plan_recipe_batches.values_list('recipe_batch__recipe_id', flat=True)) == [risotto.id]


def test_cooked_on_a_line_planned_another_day_redates_it_to_today_and_undo_restores(api, user, make_recipe):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    today = user_today(user)
    planned_day = today + timedelta(days=3)
    item = _post(client, recipe_id=risotto.id, date=planned_day.isoformat()).data
    planned_meal_id = item['meal_plan']['id']

    resp = client.post('/api/posts/cooked/', {'basket_item_id': item['id'], 'publish': False}, format='json')
    assert resp.status_code == 201, resp.data
    line = BasketItem.objects.select_related('meal_plan').get(id=item['id'])
    assert line.meal_plan.date == today and line.meal_plan.confirmed
    assert MealPlanRecipeBatch.objects.filter(meal_plan=line.meal_plan, recipe_batch__recipe=risotto).count() == 1
    # Le repas de jeudi (créé pour la ligne, vide) n'existe plus et rien n'est confirmé à sa date.
    assert not MealPlan.objects.filter(id=planned_meal_id).exists()
    assert not MealPlan.objects.filter(user=user, date=planned_day, confirmed=True).exists()

    post_id = resp.data.get('id') or resp.data.get('post', {}).get('id')
    undo = client.delete(f'/api/posts/{post_id}/?undo_cooked=true')
    assert undo.status_code in (200, 204), getattr(undo, 'data', None)
    line.refresh_from_db()
    assert line.meal_plan is not None and line.meal_plan.date == planned_day and not line.meal_plan.confirmed
    assert line.meal_plan.meal_time == 'dinner'
    assert not MealPlan.objects.filter(user=user, date=today).exists()


def test_menu_cooked_on_a_line_planned_another_day_redates_it_and_undo_restores(api, user, make_recipe):
    client = api.as_user(user)
    risotto, salade = make_recipe(user, 'Risotto'), make_recipe(user, 'Salade')
    today = user_today(user)
    planned_day = today + timedelta(days=3)
    item = _post(client, recipe_id=risotto.id, date=planned_day.isoformat()).data
    planned_meal_id = item['meal_plan']['id']

    resp = client.post(
        '/api/posts/cooked/',
        {
            'basket_item_id': item['id'],
            'publish': False,
            'dishes': [{'recipe_id': risotto.id}, {'recipe_id': salade.id}],
        },
        format='json',
    )
    assert resp.status_code == 201, resp.data
    line = BasketItem.objects.select_related('meal_plan').get(id=item['id'])
    assert line.meal_plan.date == today and line.meal_plan.confirmed
    recipe_ids = set(
        MealPlanRecipeBatch.objects.filter(meal_plan=line.meal_plan).values_list('recipe_batch__recipe_id', flat=True)
    )
    assert recipe_ids == {risotto.id, salade.id}
    assert not MealPlan.objects.filter(id=planned_meal_id).exists()
    assert not MealPlan.objects.filter(user=user, date=planned_day, confirmed=True).exists()

    post_id = resp.data['id']
    undo = client.delete(f'/api/posts/{post_id}/?undo_cooked=true')
    assert undo.status_code in (200, 204), getattr(undo, 'data', None)
    line.refresh_from_db()
    assert line.meal_plan is not None and line.meal_plan.date == planned_day and not line.meal_plan.confirmed
    assert not MealPlan.objects.filter(user=user, date=today).exists()


def test_cooked_on_a_line_planned_today_confirms_its_meal(api, user, make_recipe):
    client = api.as_user(user)
    risotto = make_recipe(user, 'Risotto')
    today = user_today(user)
    item = _post(client, recipe_id=risotto.id, date=today.isoformat(), meal_time='lunch').data
    resp = client.post('/api/posts/cooked/', {'basket_item_id': item['id'], 'publish': False}, format='json')
    assert resp.status_code == 201, resp.data
    meal = MealPlan.objects.get(id=item['meal_plan']['id'])
    assert meal.confirmed and meal.meal_time == 'lunch'


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------
def test_backfill_creates_one_line_per_recipe_of_future_unconfirmed_meals(user, make_user, make_recipe, make_meal_plan):
    today = date(2026, 12, 2)  # mercredi
    risotto, salade, gratin = make_recipe(user, 'Risotto'), make_recipe(user, 'Salade'), make_recipe(user, 'Gratin')
    future = make_meal_plan(user, day=today + timedelta(days=5), meal_time='dinner', recipes=[risotto, salade])
    todays = make_meal_plan(user, day=today, meal_time='lunch', recipes=[gratin], guest_count=2)
    make_meal_plan(user, day=today - timedelta(days=1), meal_time='dinner', recipes=[risotto])  # passé
    make_meal_plan(user, day=today + timedelta(days=1), meal_time='dinner', recipes=[risotto], confirmed=True)
    posted = make_meal_plan(user, day=today + timedelta(days=2), meal_time='dinner', recipes=[risotto])
    Post.objects.create(user=user, meal_plan=posted, is_published=False)
    make_meal_plan(user, day=today + timedelta(days=3), meal_time='dinner', custom_label='Pizza')  # sans recette
    linked = make_meal_plan(user, day=today + timedelta(days=4), meal_time='lunch', recipes=[gratin])
    BasketItem.objects.create(user=user, week_start=date(2026, 12, 7), recipe=gratin, label='Gratin', meal_plan=linked)
    other = make_user('pauline')
    make_meal_plan(other, day=today + timedelta(days=2), meal_time='dinner', recipes=[make_recipe(other, 'Tarte')])

    dry = backfill_basket_lines(today=today, dry_run=True)
    assert dry['created'] == 4 and dry['already_linked'] == 1 and dry['users'] == 2
    assert BasketItem.objects.count() == 1

    out = StringIO()
    call_command('backfill_basket_lines', '--today', today.isoformat(), stdout=out)
    assert '4 ligne(s) créée(s)' in out.getvalue()
    lines = BasketItem.objects.filter(meal_plan=future).order_by('position')
    assert [i.recipe_id for i in lines] == [risotto.id, salade.id]
    for line in lines:
        assert line.week_start == date(2026, 12, 7) and not line.owns_meal_plan and line.recipe_batch_id
        assert MealPlanRecipeBatch.objects.filter(meal_plan=future, recipe_batch_id=line.recipe_batch_id).exists()
    today_line = BasketItem.objects.get(meal_plan=todays)
    assert today_line.week_start == date(2026, 11, 30) and today_line.guest_count == 2
    assert BasketItem.objects.filter(user=other).count() == 1

    again = backfill_basket_lines(today=today)
    assert again['created'] == 0 and again['already_linked'] == 5
    assert BasketItem.objects.count() == 5

    # Retirer une ligne du backfill retire la recette du repas sans supprimer le repas.
    from recipes.services.basket_service import remove_item

    remove_item(lines[0])
    assert MealPlan.objects.filter(id=future.id).exists()
    assert list(future.meal_plan_recipe_batches.values_list('recipe_batch__recipe_id', flat=True)) == [salade.id]
