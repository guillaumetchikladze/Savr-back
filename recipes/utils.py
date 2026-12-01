from datetime import timedelta
from decimal import Decimal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from django.db.models import Q


def get_meal_plan_people_count(meal_plan, group_meal_plans=None, cache=None):
    """
    Nombre de personnes d'un repas : 1 (cuisinier) + foyer non exclu + invités sans compte (guest_count)
    + invitations acceptées / en attente (dédupliquées avec le foyer). Source unique des portions qui
    « suivent » et des quantités de courses : `recipes.services.diners_service`.
    `cache` : mémo foyer par requête (`diners_service.context_cache(serializer.context)`).
    """
    if group_meal_plans and len(group_meal_plans) > 1:
        total_guest_count = sum(mp.guest_count or 0 for mp in group_meal_plans)
        all_participants = []
        for mp in group_meal_plans:
            invitations = mp.invitations.all() if hasattr(mp, 'invitations') else []
            for inv in invitations:
                all_participants.append({'user': inv.invitee, 'status': inv.status})
        active_participants_by_user = {}
        for p in all_participants:
            if p.get('status') in ['accepted', 'pending']:
                user_id = (
                    p['user'].id
                    if hasattr(p['user'], 'id')
                    else p['user']['id']
                    if isinstance(p['user'], dict)
                    else None
                )
                if user_id:
                    existing = active_participants_by_user.get(user_id)
                    if not existing or (p.get('status') == 'accepted' and existing != 'accepted'):
                        active_participants_by_user[user_id] = p.get('status')
        return len(group_meal_plans) + len(active_participants_by_user) + total_guest_count
    from .services.diners_service import meal_plan_people_count

    return meal_plan_people_count(meal_plan, cache)


def get_batch_portions(meal_plan, mprb, people_count=None):
    """
    Retourne le nombre effectif de portions pour ce batch dans ce repas.
    Si mprb.portions est renseigné, on le retourne ; sinon people_count (nombre de personnes).
    """
    if mprb.portions is not None:
        return mprb.portions
    if people_count is not None:
        return people_count
    return get_meal_plan_people_count(meal_plan)


def household_week_meal_q(user):
    """
    Repas de la semaine du foyer (HW3, `.claude-work/specs/household-week.md`) **d'un autre** membre :
    repas d'un compte lié à `user` (lien de foyer accepté) qui porte au moins une ligne de la semaine du
    foyer (`BasketItem` d'un compte du foyer). Les autres repas du partenaire (sans ligne) restent privés.
    `None` si `user` n'a aucun compte lié (aucune requête de plus dans les filtres).
    Pas de transitivité : seuls « moi + mes liens acceptés » (`basket_service.week_owner_ids`).
    """
    from django.db.models import Exists, OuterRef

    from .models import BasketItem
    from .services.basket_service import week_owner_ids

    user_id = user if isinstance(user, int) else getattr(user, 'id', None)
    owner_ids = week_owner_ids(user_id)
    partners = [i for i in owner_ids if i != user_id]
    if not partners:
        return None
    lines = BasketItem.objects.filter(meal_plan_id=OuterRef('pk'), user_id__in=owner_ids)
    return Q(user_id__in=partners) & Exists(lines)


def owned_or_household_meal_q(user):
    """Repas que `user` peut gérer comme le sien : les siens + ceux de la semaine du foyer (HW3)."""
    user_id = user if isinstance(user, int) else user.id
    q = Q(user_id=user_id)
    household = household_week_meal_q(user_id)
    return q | household if household is not None else q


def is_household_meal(user, meal_plan) -> bool:
    """Repas d'un autre membre du foyer, de la semaine partagée (HW3) : même droits que le propriétaire."""
    from .models import MealPlan

    if meal_plan is None or meal_plan.user_id == user.id:
        return False
    household = household_week_meal_q(user)
    return household is not None and MealPlan.objects.filter(household, id=meal_plan.id).exists()


def can_manage_meal_plan(user, meal_plan) -> bool:
    """Propriétaire, ou membre du foyer pour un repas de la semaine partagée (jamais un simple invité)."""
    return meal_plan is not None and (meal_plan.user_id == user.id or is_household_meal(user, meal_plan))


def household_recipe_filter(user):
    """
    Recettes (même privées) des lignes et repas de la semaine du foyer (HW3) : un membre du foyer ouvre et
    cuisine la recette que l'autre a prévue. `None` sans compte lié.
    """
    from .models import BasketItem, MealPlan, MealPlanRecipeBatch
    from .services.basket_service import week_owner_ids

    owner_ids = week_owner_ids(user)
    if len(owner_ids) < 2:
        return None
    household = household_week_meal_q(user)
    in_lines = BasketItem.objects.filter(user_id__in=owner_ids, recipe__isnull=False).values('recipe_id')
    in_meals = MealPlanRecipeBatch.objects.filter(meal_plan__in=MealPlan.objects.filter(household)).values(
        'recipe_batch__recipe_id'
    )
    return Q(id__in=in_lines) | Q(id__in=in_meals)


def get_accessible_meal_plan_filter(user, *, household=True):
    """
    Q object : meal plans accessibles (propriétaire OU invité accepted/pending OU, `household`, repas de la
    semaine du foyer d'un compte lié : `household_week_meal_q`, HW3).

    `household=False` pour les **listes** (planning, carnet, candidats à publier…) : un membre du foyer voit
    et gère les repas de la semaine partagée par leur id, sans qu'ils deviennent « les siens » ailleurs.

    Utilise Exists (pas de JOIN invitations) pour éviter DISTINCT / row explosion.
    Préférer get_accessible_meal_plans_queryset() pour les listes bornées par date.
    """
    from django.db.models import Exists, OuterRef, Q

    from .models import MealInvitation

    invited = MealInvitation.objects.filter(
        meal_plan_id=OuterRef('pk'),
        invitee=user,
        status__in=['accepted', 'pending'],
    )
    q = Q(user=user) | Exists(invited)
    if household:
        household_q = household_week_meal_q(user)
        if household_q is not None:
            q |= household_q
    return q


def get_accessible_meal_plans_queryset(user, date_gte=None, date_lte=None):
    """
    QuerySet meal plans accessibles, optimisé pour une fenêtre de dates.

    Stratégie index-friendly:
    - owned: filtre user (+ date) via mealplan_user_date_idx
    - invited: ids via mealinv_invitee_status_idx puis IN
    Évite le Exists corrélé ligne-à-ligne (coûteux sur grandes fenêtres).
    """
    from .models import MealInvitation, MealPlan

    invited_qs = MealInvitation.objects.filter(
        invitee=user,
        status__in=['accepted', 'pending'],
    )
    if date_gte:
        invited_qs = invited_qs.filter(meal_plan__date__gte=date_gte)
    if date_lte:
        invited_qs = invited_qs.filter(meal_plan__date__lte=date_lte)

    qs = MealPlan.objects.filter(Q(user=user) | Q(id__in=invited_qs.values('meal_plan_id')))
    if date_gte:
        qs = qs.filter(date__gte=date_gte)
    if date_lte:
        qs = qs.filter(date__lte=date_lte)
    return qs


def merge_date_bounds(*aggregates):
    """Fusionne plusieurs {min_date, max_date} (ignore None)."""
    mins = [a.get('min_date') for a in aggregates if a and a.get('min_date') is not None]
    maxs = [a.get('max_date') for a in aggregates if a and a.get('max_date') is not None]
    return {
        'min_date': min(mins) if mins else None,
        'max_date': max(maxs) if maxs else None,
    }


def get_invited_recipe_filter(user):
    """
    Recettes privées accessibles via un meal plan auquel l'utilisateur est invité.
    N'inclut pas les recettes publiques (gérées ailleurs) ni celles dont il est auteur.
    """
    return Q(
        batches__meal_plan_recipe_batches__meal_plan__invitations__invitee=user,
        batches__meal_plan_recipe_batches__meal_plan__invitations__status__in=['accepted', 'pending'],
    )


def canonicalize_import_url(url: str) -> str:
    """
    Normalise une URL d'import pour faciliter la déduplication.

    - Met le schéma et le host en minuscules
    - Supprime les ports par défaut (80/443)
    - Normalise le path (supprime le slash final sauf pour '/')
    - Supprime le fragment (#...)
    - Supprime uniquement les paramètres de tracking (utm_*, gclid, fbclid, mc_cid, mc_eid)
      et conserve tous les autres paramètres (id, recipeId, etc.)
    - Trie les paramètres de query par (clé, valeur) pour rendre l'ordre indifférent
    """
    if not url:
        return url

    url = url.strip()
    try:
        parsed = urlparse(url)
    except Exception:
        # Si l'URL est invalide, on retourne la version trim pour ne pas masquer l'erreur en amont
        return url

    scheme = (parsed.scheme or '').lower()
    netloc = (parsed.netloc or '').lower()

    # Supprimer les ports par défaut
    if netloc.endswith(':80') and scheme == 'http':
        netloc = netloc[:-3]
    elif netloc.endswith(':443') and scheme == 'https':
        netloc = netloc[:-4]

    # Normaliser le path
    path = parsed.path or ''

    # Cas particulier Instagram : /reel/{id} et /p/{id} doivent être considérés comme équivalents
    if 'instagram.com' in netloc or 'instagr.am' in netloc:
        segments = [s for s in path.split('/') if s]
        if len(segments) >= 2:
            # Unifier toutes les variantes (/reel/, /p/, /tv/, ...) vers /p/{id}
            slug = segments[1]
            path = f'/p/{slug}'

    # Supprimer le slash final sauf pour '/'
    if path != '/' and path.endswith('/'):
        path = path[:-1]

    # Filtrer les paramètres de query
    tracking_keys = {'gclid', 'fbclid', 'mc_cid', 'mc_eid'}
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    filtered_pairs = []

    if 'instagram.com' in netloc or 'instagr.am' in netloc:
        # Pour Instagram, aucun paramètre de query n'est utile pour identifier la recette.
        # On les supprime donc tous (utm_*, igsh, etc.).
        filtered_pairs = []
    else:
        # Pour les autres sites, ne supprimer que les paramètres de tracking connus.
        for key, value in query_pairs:
            key_lower = key.lower()
            if key_lower.startswith('utm_') or key_lower in tracking_keys:
                continue
            filtered_pairs.append((key, value))

    # Trier les paramètres de query pour rendre l'ordre indifférent
    if filtered_pairs:
        filtered_pairs.sort(key=lambda kv: (kv[0], kv[1]))
        query = urlencode(filtered_pairs, doseq=True)
    else:
        query = ''

    # Supprimer le fragment
    fragment = ''

    normalized = urlunparse((scheme, netloc, path, parsed.params, query, fragment))
    return normalized


def shopping_list_item_quantity_is_stale(quantity, now, hide_after: timedelta) -> bool:
    """
    True si cette sous-ligne (ShoppingListItemQuantity) est entièrement cochée
    et cochée depuis plus de hide_after — même règle que le masquage 24h des lignes
    dans with_quantities (évite d'exposer d'anciens batchs une fois le besoin réapparu).
    """
    qty = Decimal(str(quantity.quantity or 0))
    checked = Decimal(str(quantity.checked_quantity or 0))
    if qty - checked > Decimal('0'):
        return False
    if not quantity.checked_at:
        return False
    try:
        return now - quantity.checked_at > hide_after
    except Exception:
        return False


def meal_plan_slot_api_fields(meal_plan):
    """
    Champs custom_label + meal_time_display alignés sur MealPlanSerializer.get_meal_time_display,
    pour les entrées `meals` des payloads recipe-batches (le client affiche le nom du créneau perso).
    """
    custom = (getattr(meal_plan, 'custom_label', None) or '').strip()
    if meal_plan.meal_time == 'other' and custom:
        display = custom
    else:
        display = meal_plan.get_meal_time_display()
    return {
        'custom_label': custom or None,
        'meal_time_display': display,
    }
