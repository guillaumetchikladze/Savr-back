"""HW4 « On reçoit » : copains invités d'office sur une ligne datée, carte « Chez X » chez l'invité."""

from datetime import timedelta

import pytest

from accounts.models import HouseholdMember, Notification
from notifications.text import DAYS_FR
from recipes.models import MealInvitation, MealPlan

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
def people(make_user, follow):
    guillaume = make_user('guillaume', first_name='Guillaume')
    pauline = make_user('pauline', first_name='Pauline')  # foyer de Guillaume
    lea = make_user('lea', first_name='Léa')  # amie mutuelle
    tom = make_user('tom', first_name='Tom')  # suit Guillaume
    stranger = make_user('zoe', first_name='Zoé')
    HouseholdMember.objects.create(owner=guillaume, user=pauline, status='accepted')
    follow(guillaume, pauline)
    follow(pauline, guillaume)
    follow(guillaume, lea)
    follow(lea, guillaume)
    follow(tom, guillaume)
    return {'guillaume': guillaume, 'pauline': pauline, 'lea': lea, 'tom': tom, 'stranger': stranger}


def _day(user):
    from recipes.services.basket_service import user_today

    return user_today(user) + timedelta(days=1)


def _dated_line(client, recipe, day):
    res = client.post(BASKET_URL, {'recipe_id': recipe.id, 'date': day.isoformat()}, format='json')
    assert res.status_code == 201, res.data
    return res.data


def _put_guests(client, line_id, capture, **data):
    with capture(execute=True):
        return client.put(f'{BASKET_URL}{line_id}/guests/', data, format='json')


def _hosted(client, day):
    res = client.get(BASKET_URL, {'week': day.isoformat()})
    assert res.status_code == 200, res.data
    return res.data


def test_host_invites_friends_and_guests_in_one_call(people, make_recipe, django_capture_on_commit_callbacks):
    g = _client(people['guillaume'])
    day = _day(people['guillaume'])
    line = _dated_line(g, make_recipe(people['guillaume'], 'Risotto'), day)
    lea, tom, pauline, stranger = people['lea'], people['tom'], people['pauline'], people['stranger']

    res = _put_guests(
        g,
        line['id'],
        django_capture_on_commit_callbacks,
        user_ids=[lea.id, tom.id, pauline.id, stranger.id],
        guest_count=2,
    )

    assert res.status_code == 200, res.data
    # Foyer jamais invité, pas ami → ignorés (et signalés).
    assert sorted(res.data['ignored_user_ids']) == sorted([pauline.id, stranger.id])
    invs = MealInvitation.objects.filter(meal_plan_id=line['meal_plan']['id'])
    assert {(i.invitee_id, i.status, i.source) for i in invs} == {
        (lea.id, 'accepted', 'direct'),
        (tom.id, 'accepted', 'direct'),
    }
    diners = res.data['diners']
    assert diners['guests'] == 2
    assert [u['first_name'] for u in diners['invited_accepted']] == ['Léa', 'Tom']
    assert diners['invited_pending'] == []
    assert diners['total'] == 1 + 1 + 2 + 2  # moi + Pauline + Léa, Tom + 2 sans compte
    assert MealPlan.objects.get(id=line['meal_plan']['id']).guest_count == 2

    # Notifiés sans bouton accepter : « Chez Guillaume · jeudi soir ».
    moment = f'{DAYS_FR[day.weekday()]} soir'
    notif = Notification.objects.get(user=lea, notification_type='meal_hosted')
    assert notif.title == f'Chez Guillaume · {moment}'
    assert notif.message.startswith(f'Guillaume t’invite {moment}.')
    assert Notification.objects.filter(user=tom, notification_type='meal_hosted').count() == 1
    assert not Notification.objects.filter(user__in=[pauline, stranger], notification_type='meal_hosted').exists()


def test_removing_a_friend_deletes_the_invitation_and_keeps_guest_count(
    people, make_recipe, django_capture_on_commit_callbacks
):
    g = _client(people['guillaume'])
    line = _dated_line(g, make_recipe(people['guillaume'], 'Risotto'), _day(people['guillaume']))
    lea, tom = people['lea'], people['tom']
    _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids=[lea.id, tom.id], guest_count=3)

    res = _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids=[lea.id])

    assert res.status_code == 200, res.data
    assert set(MealInvitation.objects.values_list('invitee_id', flat=True)) == {lea.id}
    assert res.data['diners']['guests'] == 3  # guest_count absent → inchangé
    # Léa n'est pas re-notifiée.
    assert Notification.objects.filter(user=lea, notification_type='meal_hosted').count() == 1

    cleared = _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids=[], guest_count=0)
    assert cleared.status_code == 200
    assert not MealInvitation.objects.exists()
    assert cleared.data['diners']['total'] == 2  # moi + Pauline


def test_undated_cooked_or_invalid_lines_are_refused(people, make_recipe, django_capture_on_commit_callbacks):
    g = _client(people['guillaume'])
    lea = people['lea']
    undated = g.post(BASKET_URL, {'label': 'Quiche'}, format='json').data
    res = _put_guests(g, undated['id'], django_capture_on_commit_callbacks, user_ids=[lea.id])
    assert res.status_code == 400 and res.data['code'] == 'not_dated'

    line = _dated_line(g, make_recipe(people['guillaume'], 'Risotto'), _day(people['guillaume']))
    bad = _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids='lea')
    assert bad.status_code == 400 and bad.data['code'] == 'invalid_guest_ids'
    missing = _put_guests(g, line['id'], django_capture_on_commit_callbacks, guest_count=1)
    assert missing.status_code == 400

    MealPlan.objects.filter(id=line['meal_plan']['id']).update(confirmed=True)
    cooked = _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids=[lea.id])
    assert cooked.status_code == 400 and cooked.data['code'] == 'already_cooked'
    assert not MealInvitation.objects.exists()


def test_household_partner_manages_guests_strangers_get_404(people, make_recipe, django_capture_on_commit_callbacks):
    line = _dated_line(
        _client(people['guillaume']), make_recipe(people['guillaume'], 'Risotto'), _day(people['guillaume'])
    )
    lea = people['lea']
    # Pauline (foyer) n'est pas amie de Léa : seuls ses propres amis comptent → Léa ignorée.
    p = _client(people['pauline'])
    res = _put_guests(p, line['id'], django_capture_on_commit_callbacks, user_ids=[lea.id], guest_count=1)
    assert res.status_code == 200 and res.data['ignored_user_ids'] == [lea.id]
    assert res.data['diners']['guests'] == 1

    outsider = _put_guests(_client(lea), line['id'], django_capture_on_commit_callbacks, user_ids=[])
    assert outsider.status_code == 404


def test_old_pending_invitation_becomes_accepted_without_new_notification(
    people, make_recipe, django_capture_on_commit_callbacks
):
    g = _client(people['guillaume'])
    line = _dated_line(g, make_recipe(people['guillaume'], 'Risotto'), _day(people['guillaume']))
    lea = people['lea']
    inv = MealInvitation.objects.create(
        inviter=people['guillaume'], invitee=lea, meal_plan_id=line['meal_plan']['id'], status='pending'
    )

    res = _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids=[lea.id])

    assert res.status_code == 200
    inv.refresh_from_db()
    assert inv.status == 'accepted'
    assert not Notification.objects.filter(user=lea, notification_type='meal_hosted').exists()


def test_invited_friend_sees_read_only_card_and_can_decline(
    people, make_user, make_recipe, django_capture_on_commit_callbacks
):
    guillaume, lea = people['guillaume'], people['lea']
    g = _client(guillaume)
    day = _day(guillaume)
    risotto = make_recipe(guillaume, 'Risotto')
    line = _dated_line(g, risotto, day)
    _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids=[lea.id], guest_count=1)
    # Le partenaire de foyer de Léa ne voit rien.
    marc = make_user('marc', first_name='Marc')
    HouseholdMember.objects.create(owner=lea, user=marc, status='accepted')

    lc = _client(lea)
    week = _hosted(lc, day)
    assert week['items'] == []
    (card,) = week['hosted_by_others']
    inv = MealInvitation.objects.get(invitee=lea)
    assert card['invitation_id'] == inv.id and card['meal_plan_id'] == line['meal_plan']['id']
    assert card['date'] == day.isoformat() and card['meal_time'] == 'dinner'
    assert card['host']['id'] == guillaume.id and card['host']['first_name'] == 'Guillaume'
    assert card['title'] == f'Chez Guillaume · {DAYS_FR[day.weekday()]} soir'
    assert card['dishes'] == ['Risotto']
    assert card['diners_total'] == 1 + 1 + 1 + 1  # Guillaume + Pauline + Léa + 1 sans compte
    assert _hosted(_client(marc), day)['hosted_by_others'] == []
    # Pas son plat prévu : ni détection de doublon, ni ligne.
    assert lc.get(f'{BASKET_URL}planned-for-recipe/', {'recipe_id': risotto.id}).data['planned'] is None
    assert lc.post(BASKET_URL, {'recipe_id': risotto.id}, format='json').status_code == 201
    # Le foyer de l'hôte ne voit pas la carte (le repas est déjà dans sa semaine).
    assert _hosted(_client(people['pauline']), day)['hosted_by_others'] == []

    # « Je ne viens pas » (idempotent).
    first = lc.post(f'/api/meal-invitations/{inv.id}/decline/')
    again = lc.post(f'/api/meal-invitations/{inv.id}/decline/')
    assert first.status_code == 200 and again.status_code == 200
    inv.refresh_from_db()
    assert inv.status == 'declined'
    assert _hosted(lc, day)['hosted_by_others'] == []
    host_line = g.get(f'{BASKET_URL}{line["id"]}/').data
    assert host_line['diners']['invited_accepted'] == [] and host_line['diners']['total'] == 3
    # Personne d'autre ne peut refuser à sa place.
    assert _client(people['tom']).post(f'/api/meal-invitations/{inv.id}/decline/').status_code == 404

    # L'hôte la re-sélectionne : de nouveau invitée, notifiée une 2e fois.
    _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids=[lea.id])
    inv.refresh_from_db()
    assert inv.status == 'accepted'
    assert Notification.objects.filter(user=lea, notification_type='meal_hosted').count() == 2


def test_hosted_card_skips_cooked_meals_and_other_weeks(people, make_recipe, django_capture_on_commit_callbacks):
    guillaume, lea = people['guillaume'], people['lea']
    g = _client(guillaume)
    day = _day(guillaume)
    line = _dated_line(g, make_recipe(guillaume, 'Risotto'), day)
    _put_guests(g, line['id'], django_capture_on_commit_callbacks, user_ids=[lea.id])
    lc = _client(lea)
    assert len(_hosted(lc, day)['hosted_by_others']) == 1
    assert _hosted(lc, day + timedelta(days=7))['hosted_by_others'] == []
    MealPlan.objects.filter(id=line['meal_plan']['id']).update(confirmed=True)
    assert _hosted(lc, day)['hosted_by_others'] == []
