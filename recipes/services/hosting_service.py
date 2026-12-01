"""
« On reçoit » (HW4, `.claude-work/specs/household-week.md` principe 7) : des copains à un repas daté de la
semaine du foyer, sans acceptation.

- Hôte : `set_line_guests` fixe en un appel les amis avec compte et le nombre d'invités sans compte
  (`guest_count`) du repas d'une ligne **datée**. Tout membre du foyer qui gère le repas
  (`can_manage_meal_plan`) peut le faire.
- Un ami ajouté = une `MealInvitation` **acceptée** d'emblée (`source='direct'`, même modèle que « Avec qui »
  du cuisiné) : jamais de `pending` dans ce flux. Notifié `meal_hosted` (« Guillaume t'invite jeudi soir »,
  aucun bouton accepter).
- Qui : mêmes personnes que `guest-candidates` (amis, tablées), **sans le foyer** (le foyer de l'hôte et celui
  de qui édite ne sont jamais des invités) ; un id hors liste est ignoré et renvoyé dans `ignored_user_ids`.
- Un ami retiré par l'hôte : son invitation (acceptée ou en attente) est **supprimée** (pas `declined` :
  `declined` reste la réponse de l'invité, « Je ne viens pas »). Une invitation `declined` est gardée ; si
  l'hôte re-sélectionne la personne, elle redevient acceptée et est notifiée à nouveau.
- Invité : `hosted_by_others` dans `GET /basket/` (cartes « Chez Guillaume · jeudi soir », lecture seule,
  hors lignes, doublons et courses) ; « Je ne viens pas » = `POST /meal-invitations/{id}/decline/`.
"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Prefetch

from recipes.models import BasketItem, MealInvitation, MealPlan, MealPlanRecipeBatch
from recipes.services.basket_service import BasketError, parse_guest_count, week_owner_ids
from recipes.services.dish_guests import SOURCE_DIRECT, GuestError, first_name_of, guest_candidates, parse_guest_ids

User = get_user_model()

ACTIVE = ('accepted', 'pending')


def _excluded_household_ids(user, meal_plan) -> set[int]:
    """Foyer de l'hôte (propriétaire du repas) et de qui édite : jamais invités."""
    from accounts.services.household_service import household_member_ids_map

    ids = {user.id, meal_plan.user_id, *week_owner_ids(user), *week_owner_ids(meal_plan.user_id)}
    for members in household_member_ids_map([user.id, meal_plan.user_id]).values():
        ids |= members
    return ids


def set_line_guests(user, item: BasketItem, *, user_ids, guest_count=...) -> dict:
    """
    Fixe les invités du repas de la ligne datée `item`. `user_ids` : liste complète voulue (vide = aucun
    ami) ; `guest_count` : invités sans compte (absent = inchangé). Renvoie
    `{added_ids, removed_ids, ignored_user_ids}`. À appeler avec une ligne de la semaine du lecteur.
    """
    from recipes.utils import can_manage_meal_plan

    if not item.meal_plan_id:
        raise BasketError('Choisis un jour pour inviter des amis.', 400, 'not_dated')
    meal_plan = item.meal_plan
    if meal_plan.confirmed:
        raise BasketError('This dish is already cooked', 400, 'already_cooked')
    if not can_manage_meal_plan(user, meal_plan):
        raise BasketError('Seul le foyer qui reçoit peut gérer les invités.', 403, 'forbidden')
    if user_ids is None:
        raise BasketError('user_ids is required', 400, 'invalid_guest_ids')
    try:
        wanted = parse_guest_ids(user_ids, 'user_ids')
    except GuestError as exc:
        raise BasketError(exc.message, 400, exc.code) from None
    guests = parse_guest_count(guest_count) if guest_count is not ... else ...

    excluded = _excluded_household_ids(user, meal_plan)
    allowed = {c.user.id for c in guest_candidates(user) if not c.is_household}
    valid = [uid for uid in wanted if uid in allowed and uid not in excluded]
    ignored = [uid for uid in wanted if uid not in valid]

    added: list[int] = []
    removed: list[int] = []
    with transaction.atomic():
        existing = {
            inv.invitee_id: inv for inv in MealInvitation.objects.select_for_update().filter(meal_plan=meal_plan)
        }
        for uid in valid:
            inv = existing.get(uid)
            if inv is None:
                MealInvitation.objects.create(
                    inviter=user, invitee_id=uid, meal_plan=meal_plan, status='accepted', source=SOURCE_DIRECT
                )
                added.append(uid)
            elif inv.status == 'pending':
                # Ancienne invitation en attente (avant HW4) : acceptée d'office, déjà notifiée.
                inv.status = 'accepted'
                inv.save(update_fields=['status', 'updated_at'])
            elif inv.status == 'declined':
                # L'hôte re-sélectionne quelqu'un qui avait dit « Je ne viens pas » : de nouveau invité.
                inv.status = 'accepted'
                inv.inviter = user
                inv.save(update_fields=['status', 'inviter', 'updated_at'])
                added.append(uid)
        keep = set(valid)
        to_remove = [
            inv
            for uid, inv in existing.items()
            if uid not in keep and inv.status in ACTIVE and uid not in excluded and inv.source != 'household'
        ]
        if to_remove:
            MealInvitation.objects.filter(id__in=[inv.id for inv in to_remove]).delete()
            removed = [inv.invitee_id for inv in to_remove]
        if guests is not ...:
            meal_plan.guest_count = guests
            meal_plan.save(update_fields=['guest_count', 'updated_at'])

        if added:
            transaction.on_commit(lambda: _notify_hosted(user, meal_plan.id, added))
    return {'added_ids': added, 'removed_ids': removed, 'ignored_user_ids': ignored}


def _notify_hosted(host, meal_plan_id: int, invitee_ids: list[int]) -> None:
    from notifications.services import notify

    meal_plan = MealPlan.objects.filter(id=meal_plan_id).select_related('user').first()
    if meal_plan is None:
        return
    owner = meal_plan.user or host
    for invitee in User.objects.filter(id__in=invitee_ids, is_active=True):
        notify(
            'meal_hosted',
            invitee,
            actor=host,
            context={
                'actor': first_name_of(owner),
                'meal_time': meal_plan.meal_time,
                'date': meal_plan.date,
                'custom_label': meal_plan.custom_label,
            },
            data={
                'user_id': owner.id,
                'meal_plan_id': meal_plan.id,
                'meal_plan_date': meal_plan.date.isoformat(),
                'meal_time': meal_plan.meal_time,
            },
        )


# ---------------------------------------------------------------------------
# Côté invité : « Chez Guillaume · jeudi soir »
# ---------------------------------------------------------------------------
def hosted_invitations(user, week) -> list[MealInvitation]:
    """
    Repas d'autres foyers de la semaine `week` où `user` a une invitation **acceptée** (repas pas encore
    cuisiné). Seulement l'invité lui-même : son partenaire de foyer ne voit rien. 3 requêtes.
    """
    owners = week_owner_ids(user)
    return list(
        MealInvitation.objects.filter(
            invitee=user,
            status='accepted',
            meal_plan__date__gte=week,
            meal_plan__date__lte=week + timedelta(days=6),
            meal_plan__confirmed=False,
        )
        .exclude(meal_plan__user_id__in=owners)
        .select_related('meal_plan__user')
        .prefetch_related(
            Prefetch(
                'meal_plan__meal_plan_recipe_batches',
                queryset=MealPlanRecipeBatch.objects.select_related('recipe_batch__recipe').order_by('order', 'id'),
            ),
            Prefetch('meal_plan__invitations', queryset=MealInvitation.objects.select_related('invitee')),
        )
        .order_by('meal_plan__date', 'meal_plan__meal_time', 'id')
    )


def _dishes(meal_plan) -> list[str]:
    titles = []
    for mprb in meal_plan.meal_plan_recipe_batches.all():
        recipe = mprb.recipe_batch.recipe if mprb.recipe_batch_id else None
        title = (getattr(recipe, 'title', '') or '').strip()
        if title and title not in titles:
            titles.append(title)
    label = (meal_plan.custom_label or '').strip()
    if not titles and label:
        titles.append(label)
    return titles


def hosted_payload(invitation: MealInvitation, context: dict) -> dict:
    from notifications.text import day_part
    from recipes.serializers import UserLightSerializer
    from recipes.services.diners_service import context_cache, meal_plan_composition

    meal_plan = invitation.meal_plan
    host = meal_plan.user
    host_data = dict(UserLightSerializer(host, context=context).data) if host else None
    if host_data is not None:
        host_data['first_name'] = first_name_of(host)
    return {
        'invitation_id': invitation.id,
        'meal_plan_id': meal_plan.id,
        'date': meal_plan.date.isoformat(),
        'meal_time': meal_plan.meal_time,
        'slot_key': meal_plan.slot_key,
        'custom_label': meal_plan.custom_label,
        'host': host_data,
        # « Chez Guillaume · jeudi soir » (créneau libre : « Chez Guillaume · jeudi »).
        'title': f'Chez {first_name_of(host) if host else "un ami"} · {day_part(meal_plan.meal_time, meal_plan.date)}',
        'dishes': _dishes(meal_plan),
        'diners_total': meal_plan_composition(meal_plan, context_cache(context)).total,
    }
