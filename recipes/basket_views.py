"""
API du panier « Cette semaine » (envies non datées). Contrat front : `.claude-work/specs/basket.md`.

    GET    /basket/?week=YYYY-MM-DD          semaine (défaut : courante, fuseau de l'utilisateur)
    POST   /basket/                          {recipe_id | label, servings?, week?, guest_count?, excluded_household_ids?,
                                              date?, meal_time?, allow_duplicate?}  date → envie datée tout de suite
                                              (tout ou rien) ; plat déjà dans ta semaine → 409 already_planned
    PATCH  /basket/{id}/                     {servings?, label?, guest_count?, excluded_household_ids?}
    POST   /basket/diners/                   {week?, guest_count?, excluded_household_ids?}  en-tête « Pour N »
    DELETE /basket/{id}/
    POST   /basket/reorder/                  {item_ids, week?}
    POST   /basket/{id}/schedule/            {date, meal_time? | meal_plan_id}  → repas planifié normal
    DELETE /basket/{id}/schedule/            → de nouveau sans date
    POST   /basket/carry-over/               {from_week?, to_week?, item_ids?, allow_duplicate?}
    POST   /basket/shopping-list/            {item_ids? | week?, shopping_list_id? | name?}
    PUT    /basket/{id}/guests/              {user_ids, guest_count?}  « On reçoit » (HW4) : amis invités d'office
                                              (invitations acceptées) + invités sans compte ; ligne datée seulement
    GET|POST /basket/{id}/sub-recipe-modes/  {modes: {recipe_ingredient_id: "buy" | "make"}, replace?}
    GET    /basket/planned-for-recipe/?recipe_id= | ?dish_key=   ligne prévue (semaine courante + 7 jours)
    POST   /basket/cook-now/                 {recipe_id | basket_item_id}  ligne datée aujourd'hui → mode cuisine

Cuisiner une envie : `POST /posts/cooked/` avec `basket_item_id` (flux « J'ai cuisiné » canonique).
« À mon tour » : `POST|DELETE /posts/{id}/my-turn/` (PostViewSet).

Semaine du foyer (HW3) : toutes ces routes lisent et modifient la semaine de « moi + mes liens de foyer
compte acceptés » (`basket.week_owner_ids`) ; une ligne d'un autre membre s'ouvre par son id (404 sinon),
porte `added_by` et garde son propriétaire.

Copains (HW4) : `GET /basket/` ajoute `hosted_by_others` (repas d'autres foyers où le lecteur est invité,
invitation acceptée) : cartes « Chez Guillaume · jeudi soir » en lecture seule, hors lignes, doublons et
courses. « Je ne viens pas » : `POST /meal-invitations/{id}/decline/`.
"""

from __future__ import annotations

from datetime import timedelta
from functools import wraps

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from accounts.permissions import IsValidated
from core.idempotency import REPLAY_HEADER, _claim, _json_body, idempotent, request_fingerprint

from .models import BasketItem
from .serializers import ShoppingListSerializer, UserLightSerializer
from .services import basket_service as basket
from .services.basket_service import AlreadyPlanned, BasketError
from .services.diners_service import basket_item_composition, context_cache, diners_payload
from .services.hosting_service import hosted_invitations, hosted_payload, set_line_guests


def already_planned_response(exc: AlreadyPlanned, request) -> Response:
    """409 `already_planned` (HW2) : la ligne existante, de quoi écrire « Elle est déjà prévue jeudi. »."""
    today = basket.user_today(request.user)
    return Response(
        {'error': exc.message, 'code': exc.code, 'planned': planned_payload(exc.item, request, today)},
        status=status.HTTP_409_CONFLICT,
    )


def _basket_errors(view):
    @wraps(view)
    def wrapper(self, request, *args, **kwargs):
        try:
            return view(self, request, *args, **kwargs)
        except AlreadyPlanned as exc:
            return already_planned_response(exc, request)
        except BasketError as exc:
            return Response({'error': exc.message, 'code': exc.code}, status=exc.status_code)

    return wrapper


def added_by_payload(item, request, context: dict | None = None) -> dict | None:
    """
    « ajouté par Pauline » (HW3, semaine du foyer) : l'auteur de la ligne quand ce n'est pas le lecteur,
    `null` sinon (cas courant, aucune requête). `first_name` pour l'étiquette, `display_name` en secours.
    """
    if not item.user_id or item.user_id == request.user.id:
        return None
    author = item.user
    data = dict(UserLightSerializer(author, context=context if context is not None else {'request': request}).data)
    data['first_name'] = (author.first_name or '').strip()
    return data


def basket_item_payload(
    item, request, *, week_now=None, cooked_posts: dict | None = None, context: dict | None = None
) -> dict:
    week_now = week_now or basket.current_week_start(request.user)
    recipe = item.recipe if item.recipe_id else None
    meal_plan = item.meal_plan if item.meal_plan_id else None
    original = item.inspired_by_post if item.inspired_by_post_id else None
    if cooked_posts is None:
        cooked_posts = basket.cooked_post_ids([item])
    context = context if context is not None else {'request': request}
    composition = basket_item_composition(item, context_cache(context))
    return {
        'id': item.id,
        'week_start': item.week_start.isoformat(),
        'position': item.position,
        'status': basket.item_status(item, week_now),
        'source': 'my_turn' if item.inspired_by_post_id else 'manual',
        'display_title': item.display_title,
        'label': item.label,
        'servings': item.servings,
        'guest_count': item.guest_count,
        'excluded_household_ids': list(item.excluded_household_ids or []),
        'diners': diners_payload(composition, context),
        'servings_suggested': composition.total,
        'recipe': (
            {
                'id': recipe.id,
                'title': recipe.title,
                'image_url': recipe.image_url,
                'servings': recipe.servings,
                'prep_time': recipe.prep_time,
                'cook_time': recipe.cook_time,
            }
            if recipe
            else None
        ),
        'recipe_batch_id': item.recipe_batch_id,
        # Choix acheter / faire maison explicites (sous-recettes) ; absent = default_mode de la ligne.
        'sub_recipe_modes': dict(item.recipe_batch.sub_recipe_modes or {}) if item.recipe_batch_id else {},
        'meal_plan': (
            {
                'id': meal_plan.id,
                'date': meal_plan.date.isoformat(),
                'meal_time': meal_plan.meal_time,
                'slot_key': meal_plan.slot_key,
                'custom_label': meal_plan.custom_label,
                'confirmed': meal_plan.confirmed,
            }
            if meal_plan
            else None
        ),
        'cooked_post_id': cooked_posts.get(meal_plan.id) if meal_plan else None,
        'inspired_by': (
            {
                'post_id': original.id,
                'user': UserLightSerializer(original.user, context=context).data if original.user_id else None,
            }
            if original
            else None
        ),
        'carried_over_to_id': item.carried_over_to_id,
        'added_by': added_by_payload(item, request, context),
        'created_at': item.created_at.isoformat(),
    }


def planned_payload(item, request, today) -> dict:
    """Résumé d'une ligne prévue (HW1) : de quoi écrire « Cuisiner (prévu jeudi) » sans recalcul côté app."""
    meal_plan = item.meal_plan if item.meal_plan_id else None
    day = meal_plan.date if meal_plan else None
    return {
        'basket_item_id': item.id,
        'recipe_id': item.recipe_id,
        'label': item.display_title,
        'week_start': item.week_start.isoformat(),
        'status': basket.item_status(item, basket.monday_of(today)),
        'date': day.isoformat() if day else None,
        'is_today': day == today if day else False,
        'meal_time': meal_plan.meal_time if meal_plan else None,
        'slot_key': meal_plan.slot_key if meal_plan else None,
        'custom_label': meal_plan.custom_label if meal_plan else None,
        'meal_plan_id': meal_plan.id if meal_plan else None,
        'recipe_batch_id': item.recipe_batch_id,
        'user_id': item.user_id,
        'added_by': added_by_payload(item, request),
    }


def _items_payload(items, request, week_now, context: dict | None = None) -> list[dict]:
    cooked_posts = basket.cooked_post_ids(items)
    context = context if context is not None else {'request': request}
    return [
        basket_item_payload(i, request, week_now=week_now, cooked_posts=cooked_posts, context=context) for i in items
    ]


CLIENT_REQUEST_ID_MAX_LENGTH = 64


def _client_request_key(client_request_id: str) -> str:
    """Clé `IdempotencyRecord` d'un `client_request_id` (espace distinct des en-têtes, par utilisateur)."""
    return f'basket:{client_request_id}'


def _conflict_response():
    return Response(
        {'error': 'idempotency_key_reused', 'detail': 'Cette clé a déjà servi pour une autre requête.'},
        status=status.HTTP_409_CONFLICT,
    )


class BasketViewSet(viewsets.ViewSet):
    """Panier « Cette semaine » : envies sans date, datables, cuisinables, reportables."""

    permission_classes = [IsValidated]  # compte validé (liste d'attente exclue)

    def _week_payload(self, request, week):
        user = request.user
        week_now = basket.current_week_start(user)
        items = basket.week_items(user, week)
        context = {'request': request}
        payload = _items_payload(items, request, week_now, context)
        counts = {s: 0 for s in ('todo', 'planned', 'cooked', 'carried_over', 'not_done')}
        for entry in payload:
            counts[entry['status']] += 1
        data = {
            'week_start': week.isoformat(),
            'week_end': (week + timedelta(days=6)).isoformat(),
            'is_current_week': week == week_now,
            'items': payload,
            'counts': counts,
            'diners': self._week_diners(user, week, context),
            'previous_week': None,
            'hosted_by_others': [hosted_payload(inv, context) for inv in hosted_invitations(user, week)],
        }
        if week == week_now:
            previous = week - timedelta(days=7)
            data['previous_week'] = {
                'week_start': previous.isoformat(),
                'open_count': basket.open_items_count(user, previous),
            }
        return data

    @staticmethod
    def _week_diners(user, week, context) -> dict:
        """En-tête « Pour N » : composition de la semaine (celle que prend une nouvelle envie)."""
        guests, excluded = basket.week_composition(user, week)
        item = BasketItem(user=user, guest_count=guests, excluded_household_ids=excluded)
        composition = basket_item_composition(item, context_cache(context))
        return {
            **diners_payload(composition, context),
            'excluded_household_ids': excluded,
            'servings_suggested': composition.total,
        }

    @_basket_errors
    def list(self, request):
        week = basket.parse_week(request.query_params.get('week'), request.user)
        return Response(self._week_payload(request, week))

    @_basket_errors
    @idempotent
    def create(self, request):
        """Ajout d'une envie (datée si `date`).

        `client_request_id` (optionnel, ≤ 64 car.) : même mécanisme que `X-Idempotency-Key`
        (`core.idempotency._claim`, clé `basket:<id>` par utilisateur, réservée AVANT la création dans
        la même transaction → deux requêtes concurrentes ne créent qu'une envie). Rejeu, même corps :
        200 + l'envie à jour (`Idempotent-Replayed: true`) ; même id, autre corps : 409
        `idempotency_key_reused` ; envie rejouée supprimée entre-temps : la réservation est reprise et
        l'envie recréée (201). Une erreur annule la réservation.
        """
        client_request_id = (request.data.get('client_request_id') or '').strip()
        if not client_request_id:
            return self._create(request)
        if len(client_request_id) > CLIENT_REQUEST_ID_MAX_LENGTH:
            raise BasketError(
                f'client_request_id doit faire au plus {CLIENT_REQUEST_ID_MAX_LENGTH} caractères.',
                400,
                'invalid_client_request_id',
            )

        user = request.user
        method, path = 'POST', request.path[:512]
        fingerprint = request_fingerprint(request)
        with transaction.atomic():
            record, fresh = _claim(user, _client_request_key(client_request_id), method, path, fingerprint)
            if not fresh:
                if (record.method, record.path, record.request_hash) != (method, path, fingerprint):
                    return _conflict_response()
                item_id = (record.response_body or {}).get('id') if isinstance(record.response_body, dict) else None
                existing = BasketItem.objects.filter(user=user, id=item_id).first() if item_id else None
                if existing is not None:
                    return Response(
                        basket_item_payload(basket.get_item(user, existing.id), request),
                        status=status.HTTP_200_OK,
                        headers={REPLAY_HEADER: 'true'},
                    )
                # L'envie rejouée a été supprimée (Caler → Annuler → Caler) : on reprend la réservation.
                record.status_code = None
                record.response_body = None
                record.created_at = timezone.now()
                record.save(update_fields=['status_code', 'response_body', 'created_at'])

            # Une BasketError ici annule aussi la réservation (transaction).
            response = self._create(request)
            record.status_code = response.status_code
            record.response_body = _json_body(response)
            record.save(update_fields=['status_code', 'response_body'])
            return response

    def _create(self, request):
        data = request.data
        # `date` (+ `meal_time`, défaut dîner) : ajout + datation en une fois (cartes « Complète ma semaine »).
        day = data.get('date')
        recipe_id = data.get('recipe_id')
        parsed_recipe_id = basket._parse_int(recipe_id, 'recipe_id') if recipe_id is not None else None

        # Dédoublonnage d'un créneau daté : (utilisateur, recette | libellé, date, moment) d'une envie non
        # cuisinée → l'existante est renvoyée (200). Les portions (`servings`) et les convives sont ignorés :
        # re-caler le même plat sur le même créneau ne crée pas de second repas. Envies cuisinées exclues.
        if day:
            existing = self._uncooked_slot_item(request.user, data, day, parsed_recipe_id)
            if existing is not None:
                return Response(basket_item_payload(existing, request), status=status.HTTP_200_OK)

        # Doublon (HW2) : le plat a déjà une ligne ouverte dans ta semaine → 409 `already_planned` (la
        # ligne existante), sauf `allow_duplicate: true` (« En ajouter une autre »). Le back prévient, l'app
        # choisit. Levé dans la transaction de `client_request_id` → la réservation est annulée.
        basket.check_duplicate(
            request.user,
            recipe_id=parsed_recipe_id,
            label=data.get('label'),
            week=day or data.get('week'),
            allow_duplicate=data.get('allow_duplicate'),
        )

        with transaction.atomic():
            item = basket.add_item(
                request.user,
                recipe_id=parsed_recipe_id,
                label=data.get('label'),
                servings=data.get('servings'),
                week=day or data.get('week'),
                guest_count=data.get('guest_count'),
                excluded_household_ids=data.get('excluded_household_ids'),
            )
            if day:
                basket.schedule_item(request.user, item, date=day, meal_time=data.get('meal_time'))
        item = basket.get_item(request.user, item.id)
        return Response(basket_item_payload(item, request), status=status.HTTP_201_CREATED)

    @staticmethod
    def _uncooked_slot_item(user, data, day, recipe_id):
        target_date = basket._parse_date(day, 'date')
        raw_meal_time = str(data.get('meal_time') or 'dinner').strip().lower()
        meal_time = raw_meal_time if raw_meal_time in basket._MEAL_TIMES else 'dinner'
        qs = BasketItem.objects.filter(
            user_id__in=basket.week_owner_ids(user), meal_plan__date=target_date, meal_plan__confirmed=False
        )
        if recipe_id is not None:
            qs = qs.filter(recipe_id=recipe_id)
        else:
            label = str(data.get('label') or '').strip()
            if not label:
                return None
            qs = qs.filter(recipe_id__isnull=True, label=label)
        return (
            qs.filter(Q(meal_plan__meal_time=meal_time) | Q(meal_plan__slot_key=meal_time))
            .select_related('user', 'recipe', 'meal_plan', 'recipe_batch', 'inspired_by_post')
            .first()
        )

    @_basket_errors
    def retrieve(self, request, pk=None):
        return Response(basket_item_payload(basket.get_item(request.user, pk), request))

    @_basket_errors
    def partial_update(self, request, pk=None):
        item = basket.get_item(request.user, pk)
        fields = ('servings', 'label', 'guest_count', 'excluded_household_ids')
        kwargs = {k: request.data.get(k) for k in fields if k in request.data}
        basket.update_item(item, **kwargs)
        return Response(basket_item_payload(basket.get_item(request.user, pk), request))

    @_basket_errors
    def destroy(self, request, pk=None):
        basket.remove_item(basket.get_item(request.user, pk))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['put'])
    @_basket_errors
    def guests(self, request, pk=None):
        """
        « On reçoit » (HW4) : `{user_ids: [...], guest_count?}` fixe en un appel les amis invités (liste
        complète ; invitations acceptées d'office, notifiées `meal_hosted` ; retirés → invitation supprimée)
        et les invités sans compte. Ligne datée seulement (400 `not_dated`). Réponse : l'envie (`diners`
        à jour) + `ignored_user_ids` (pas amis, foyer, bloqués).
        """
        item = basket.get_item(request.user, pk)
        data = request.data if isinstance(request.data, dict) else {}
        result = set_line_guests(
            request.user,
            item,
            user_ids=data.get('user_ids'),
            guest_count=data['guest_count'] if 'guest_count' in data else ...,
        )
        payload = basket_item_payload(basket.get_item(request.user, pk), request)
        payload['ignored_user_ids'] = result['ignored_user_ids']
        return Response(payload)

    @action(detail=True, methods=['get', 'post'], url_path='sub-recipe-modes')
    @_basket_errors
    def sub_recipe_modes(self, request, pk=None):
        """Acheter / faire maison par sous-recette pour cette envie (batch créé à la demande)."""
        from .services.sub_recipe_service import SubRecipeError
        from .sub_recipe_views import apply_modes, batch_modes_payload

        item = basket.get_item(request.user, pk)
        if not item.recipe_id:
            raise BasketError('Envie sans recette.', 400, 'no_recipe')
        batch = basket.ensure_batch(item)
        if request.method == 'POST':
            body = request.data if isinstance(request.data, dict) else {}
            try:
                apply_modes(batch, {'modes': body.get('modes'), 'replace': body.get('replace')})
            except SubRecipeError as exc:
                raise BasketError(exc.message, exc.status_code, exc.code) from exc
        return Response(batch_modes_payload(batch, request.user))

    @action(detail=False, methods=['get'], url_path='planned-for-recipe')
    @_basket_errors
    def planned_for_recipe(self, request):
        """Ligne ouverte de ta semaine pour cette recette / ce plat (HW1) : `{planned: {...} | null}`."""
        params = request.query_params
        recipe_id = basket._parse_int(params.get('recipe_id'), 'recipe_id')
        dish_key = (params.get('dish_key') or '').strip().lower() or None
        if recipe_id is None and not dish_key:
            raise BasketError('recipe_id or dish_key is required', 400, 'missing_dish')
        today = basket.user_today(request.user)
        item = basket.planned_line(request.user, recipe_id=recipe_id, dish_key=dish_key, today=today)
        return Response({'planned': planned_payload(item, request, today) if item else None})

    @action(detail=False, methods=['post'], url_path='cook-now')
    @_basket_errors
    def cook_now(self, request):
        """
        « Cuisiner maintenant » / « Cuisiner (prévu jeudi) » (HW1) : réutilise la ligne prévue de la recette
        (ou `basket_item_id`), sinon crée une ligne datée aujourd'hui ; la date aujourd'hui si besoin et
        renvoie le repas + batch pour lancer le mode cuisine. 201 si une ligne a été créée, 200 sinon.
        """
        from .serializers import MealPlanSerializer

        data = request.data
        result = basket.cook_now(
            request.user, recipe_id=data.get('recipe_id'), basket_item_id=data.get('basket_item_id')
        )
        item = basket.get_item(request.user, result.item.id)
        return Response(
            {
                'basket_item': basket_item_payload(item, request),
                'created': result.created_item,
                'rescheduled': result.rescheduled,
                'meal_plan_id': result.meal_plan.id,
                'recipe_batch_id': result.recipe_batch.id,
                'meal_plan': MealPlanSerializer(result.meal_plan, context={'request': request}).data,
            },
            status=status.HTTP_201_CREATED if result.created_item else status.HTTP_200_OK,
        )

    @action(detail=False, methods=['post'])
    @_basket_errors
    def reorder(self, request):
        week = basket.parse_week(request.data.get('week'), request.user)
        basket.reorder(request.user, week, request.data.get('item_ids'))
        return Response(self._week_payload(request, week))

    @action(detail=True, methods=['post', 'delete'])
    @_basket_errors
    def schedule(self, request, pk=None):
        item = basket.get_item(request.user, pk)
        if request.method == 'DELETE':
            basket.unschedule_item(item)
        else:
            data = request.data
            if not data.get('meal_plan_id') and not data.get('date'):
                raise BasketError('date or meal_plan_id is required')
            basket.schedule_item(
                request.user,
                item,
                date=data.get('date'),
                meal_time=data.get('meal_time'),
                meal_plan_id=data.get('meal_plan_id'),
            )
        return Response(basket_item_payload(basket.get_item(request.user, pk), request))

    @action(detail=False, methods=['post'])
    @_basket_errors
    def diners(self, request):
        """En-tête « Pour N » : stepper invités / membre du foyer décoché pour toutes les envies non datées."""
        data = request.data
        week = basket.parse_week(data.get('week'), request.user)
        kwargs = {k: data.get(k) for k in ('guest_count', 'excluded_household_ids') if k in data}
        basket.set_week_diners(request.user, week, **kwargs)
        return Response(self._week_payload(request, week))

    @action(detail=False, methods=['post'], url_path='carry-over')
    @_basket_errors
    def carry_over(self, request):
        data = request.data
        result = basket.carry_over(
            request.user,
            from_week=data.get('from_week'),
            to_week=data.get('to_week'),
            item_ids=data.get('item_ids'),
            allow_duplicate=data.get('allow_duplicate'),
        )
        created = result.created
        week_now = basket.current_week_start(request.user)
        if created:
            target = created[0].week_start
        elif result.merged:
            target = result.merged[0][1].week_start
        else:
            target = week_now
        today = basket.user_today(request.user)
        return Response(
            {
                'carried_over_count': len(created),
                # Déjà dans la semaine cible (HW2) : pas recopiées, rattachées à la ligne existante.
                'already_planned': [
                    {'id': original.id, 'planned': planned_payload(existing, request, today)}
                    for original, existing in result.merged
                ],
                'week': self._week_payload(request, target),
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @action(detail=False, methods=['post'], url_path='shopping-list')
    @_basket_errors
    def shopping_list(self, request):
        data = request.data
        user = request.user
        items = basket.items_for_shopping(user, item_ids=data.get('item_ids'), week=data.get('week'))
        result = basket.add_to_shopping_list(
            user, items, shopping_list_id=data.get('shopping_list_id'), name=data.get('name')
        )
        return Response(
            {
                'shopping_list': ShoppingListSerializer(result.shopping_list, context={'request': request}).data,
                'created_list': result.created_list,
                'added_item_ids': result.added_item_ids,
                'skipped': result.skipped,
            },
            status=status.HTTP_201_CREATED if result.created_list else status.HTTP_200_OK,
        )
