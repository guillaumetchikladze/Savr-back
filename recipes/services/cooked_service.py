"""
« J'ai cuisiné » : log canonique d'un plat cuisiné (fondation du feed, des stats et du Récap).

Définition unique de « cuisiné » (stats, badges, Récap) — voir `cooked_meal_plans()` :
    un MealPlan **possédé** par l'utilisateur avec `confirmed=True`.
    - la date du « cuisiné » est `MealPlan.date` ;
    - le contenu est `MealPlan.meal_plan_recipe_batches` (recettes) et/ou `custom_label`
      / `Post.label` (plat libre) ;
    - le Post (publié ou non) est optionnel : on peut cuisiner sans publier.
    Les invités d'un repas ne « cuisinent » pas le repas de l'hôte (ils loguent le leur).

Tous les chemins qui signifient « j'ai cuisiné » posent `confirmed=True` :
    - POST /posts/cooked/ (ce module) ;
    - POST /meal-plans/{id}/publish-post/ ;
    - POST /recipe-batches/{id}/publish-post/ (legacy) et POST /posts/{id}/publish/ ;
    - fin du mode cuisine : POST /recipe-batches/{id}/complete_cooking/ et
      POST /cooking-progress/{id}/complete/ (repas choisi par `pick_meal_plan_for_batch`) ;
    - POST /meal-plans/{id}/confirm/.

Panier « Cette semaine » (`basket_service`) : une envie n'est pas un repas. `POST /posts/cooked/` avec
`basket_item_id` (ou un plat qui correspond à une envie non datée de la semaine) passe par ce même
flux ; l'envie est ensuite rattachée au repas confirmé et le post porte `inspired_by_post`
(« À mon tour »).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date as date_type
from datetime import datetime, timedelta

from django.contrib.auth.models import AbstractBaseUser
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from recipes.models import (
    BasketItem,
    CookingProgress,
    MealPlan,
    MealPlanRecipeBatch,
    Post,
    PostPhoto,
    Recipe,
    RecipeBatch,
)
from recipes.services.meal_plan_service import (
    add_recipes_to_meal_plan,
    complete_recipe_batch_workflow,
    infer_meal_time_from_hour,
)
from recipes.utils import can_manage_meal_plan, get_accessible_meal_plan_filter

MAX_POST_PHOTOS = 20
LABEL_MAX_LENGTH = 120
# « Ce que tu as changé » (ckd2 lot 3b), par recette du repas (`MealPlanRecipeBatch.changes`).
CHANGES_MAX_LENGTH = 500
# Un menu (ckd2 lot 3c) : entrée, plat, dessert… plusieurs recettes dans un seul repas, un seul post.
MAX_DISHES = 8
_DISH_KEYS = ('recipe_id', 'import_url', 'recipe_text', 'label', 'changes')
_STANDARD_SLOTS = ('breakfast', 'lunch', 'dinner')
_ALLOWED_MEAL_TIMES = (*_STANDARD_SLOTS, 'other')


# ---------------------------------------------------------------------------
# Définition « cuisiné » (stats)
# ---------------------------------------------------------------------------
def cooked_meal_plans(
    user: AbstractBaseUser,
    start: date_type | None = None,
    end: date_type | None = None,
) -> QuerySet[MealPlan]:
    """Repas cuisinés par `user` (source unique pour stats / badges / Récap). Bornes incluses."""
    return _cooked_filter(MealPlan.objects.filter(user=user), start, end)


def cooked_meal_plans_of_users(
    user_ids,
    start: date_type | None = None,
    end: date_type | None = None,
) -> QuerySet[MealPlan]:
    """Même définition que `cooked_meal_plans`, pour plusieurs utilisateurs en une requête (feed)."""
    return _cooked_filter(MealPlan.objects.filter(user_id__in=list(user_ids)), start, end)


def _cooked_filter(qs: QuerySet[MealPlan], start, end) -> QuerySet[MealPlan]:
    qs = qs.filter(confirmed=True)
    if start:
        qs = qs.filter(date__gte=start)
    if end:
        qs = qs.filter(date__lte=end)
    return qs


def pick_meal_plan_for_batch(user_id: int, batch_id: int) -> MealPlan | None:
    """
    Repas « propriétaire » de l'utilisateur auquel rattacher une cuisson de batch :
    le plus proche à partir d'aujourd'hui, sinon le plus récent passé.
    """
    base = MealPlan.objects.filter(user_id=user_id, meal_plan_recipe_batches__recipe_batch_id=batch_id).distinct()
    today = timezone.localdate()
    found = base.filter(date__gte=today).order_by('date', 'meal_time').first() or base.order_by('-date', '-id').first()
    if found is None:
        # Semaine du foyer (HW3) : je cuisine le plat d'un repas prévu par l'autre membre.
        from recipes.utils import household_week_meal_q

        household = household_week_meal_q(user_id)
        if household is not None:
            shared = MealPlan.objects.filter(household, meal_plan_recipe_batches__recipe_batch_id=batch_id).distinct()
            found = (
                shared.filter(date__gte=today).order_by('date', 'meal_time').first()
                or shared.order_by('-date', '-id').first()
            )
    return found


def confirm_meal_plan_for_cooked_batch(user: AbstractBaseUser, batch: RecipeBatch) -> MealPlan | None:
    """Fin du mode cuisine / publication legacy d'un batch → le repas choisi devient « cuisiné »."""
    meal_plan = pick_meal_plan_for_batch(user.id, batch.id)
    if meal_plan and not meal_plan.confirmed:
        MealPlan.objects.filter(pk=meal_plan.pk).update(confirmed=True, updated_at=timezone.now())
        meal_plan.confirmed = True
    return meal_plan


def unconfirm_meal_plans_for_uncooked_batch(user: AbstractBaseUser, batch: RecipeBatch) -> int:
    """
    Inverse de `confirm_meal_plan_for_cooked_batch` (« Annuler la cuisson ») : les repas de
    l'utilisateur contenant ce batch redeviennent « non cuisinés » s'ils n'ont ni post ni
    autre batch cuisiné.
    """
    other_cooked = MealPlanRecipeBatch.objects.filter(
        meal_plan_id=OuterRef('pk'), recipe_batch__is_cooked=True
    ).exclude(recipe_batch_id=batch.id)
    from recipes.utils import owned_or_household_meal_q

    qs = (
        MealPlan.objects.filter(
            owned_or_household_meal_q(user), confirmed=True, meal_plan_recipe_batches__recipe_batch_id=batch.id
        )
        .annotate(_has_post=Exists(Post.objects.filter(meal_plan_id=OuterRef('pk'))))
        .annotate(_other_cooked=Exists(other_cooked))
        .filter(_has_post=False, _other_cooked=False)
    )
    ids = list(qs.values_list('id', flat=True))
    if ids:
        MealPlan.objects.filter(id__in=ids).update(confirmed=False, updated_at=timezone.now())
    return len(ids)


# ---------------------------------------------------------------------------
# Titre affichable « X a cuisiné {titre} »
# ---------------------------------------------------------------------------
def join_titles_fr(titles: list[str]) -> str:
    titles = [t for t in titles if t]
    if len(titles) <= 1:
        return titles[0] if titles else ''
    return f'{", ".join(titles[:-1])} et {titles[-1]}'


def meal_plan_recipe_titles(meal_plan: MealPlan | None) -> list[str]:
    if not meal_plan:
        return []
    titles = []
    for mprb in meal_plan.meal_plan_recipe_batches.all():
        recipe = getattr(getattr(mprb, 'recipe_batch', None), 'recipe', None)
        if recipe and recipe.title and recipe.title not in titles:
            titles.append(recipe.title)
    return titles


def meal_plan_display_title(meal_plan: MealPlan | None) -> str | None:
    if not meal_plan:
        return None
    titles = meal_plan_recipe_titles(meal_plan)
    if titles:
        return join_titles_fr(titles)
    return (meal_plan.custom_label or '').strip() or None


def post_display_title(post: Post) -> str | None:
    """Libellé du plat : label libre > recettes du repas > recette du batch > libellé du repas."""
    label = (post.label or '').strip()
    if label:
        return label
    meal_plan = post.meal_plan if post.meal_plan_id else None
    titles = meal_plan_recipe_titles(meal_plan)
    if not titles and post.recipe_batch_id and post.recipe_batch and post.recipe_batch.recipe:
        titles = [post.recipe_batch.recipe.title]
    if titles:
        return join_titles_fr(titles)
    if meal_plan:
        return (meal_plan.custom_label or '').strip() or None
    return None


# ---------------------------------------------------------------------------
# POST /posts/cooked/
# ---------------------------------------------------------------------------
class CookedError(Exception):
    def __init__(self, message: str, status_code: int = 400, code: str = 'invalid'):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


@dataclass
class CookedResult:
    post: Post
    created: bool
    # Mise en forme / import de la recette en arrière-plan (ckd2 lot 2) : {request_id, kind, status[, code]}.
    recipe_job: dict | None = None
    # Menu (ckd2 lot 3c) : un suivi par plat qui en a un, {recipe_id, request_id, kind, status[, code]}.
    recipe_jobs: list | None = None


def _parse_int(value, field: str) -> int | None:
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise CookedError(f'{field} must be an integer')
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise CookedError(f'{field} must be an integer') from exc


def _resolve_local_datetime(cooked_at) -> datetime:
    """
    Heure « murale » du cuisiné. Un `cooked_at` ISO avec offset garde l'heure locale de l'appareil
    (pas de conversion vers le fuseau serveur) ; sans offset = heure locale ; absent = maintenant.
    """
    now = timezone.localtime()
    if cooked_at in (None, ''):
        return now
    parsed = parse_datetime(str(cooked_at)) if not isinstance(cooked_at, datetime) else cooked_at
    if parsed is None:
        raise CookedError('cooked_at must be an ISO 8601 datetime')
    aware = parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed)
    if aware > timezone.now() + timedelta(hours=12):
        raise CookedError('cooked_at cannot be in the future')
    return parsed if timezone.is_aware(parsed) else timezone.localtime(aware)


def unshared_cooked_batch(user: AbstractBaseUser, batch_id) -> RecipeBatch | None:
    """
    Ancien batch cuisiné de `user` resté « pas encore partagé » dans son carnet (même règle que
    `carnet_service._batch_source`) : dans aucun repas cuisiné, rattaché à aucun de ses posts. Sinon None.
    """
    if batch_id is None:
        return None
    in_cooked_meal = MealPlanRecipeBatch.objects.filter(recipe_batch_id=OuterRef('pk'), meal_plan__confirmed=True)
    own_post = Post.objects.filter(user_id=user.id).filter(
        Q(recipe_batch_id=OuterRef('pk')) | Q(meal_plan__meal_plan_recipe_batches__recipe_batch_id=OuterRef('pk'))
    )
    return (
        RecipeBatch.objects.filter(id=batch_id, created_by_id=user.id, is_cooked=True)
        .exclude(Exists(in_cooked_meal))
        .exclude(Exists(own_post))
        .select_related('recipe')
        .first()
    )


def _batch_cooked_datetime(user: AbstractBaseUser, batch: RecipeBatch) -> datetime:
    """Moment du plat d'un ancien batch, tel que le carnet le date (dernier repas, sinon sa création)."""
    local = timezone.localtime(batch.created_at)
    last_day = (
        MealPlanRecipeBatch.objects.filter(recipe_batch_id=batch.id, meal_plan__user_id=user.id)
        .order_by('-meal_plan__date')
        .values_list('meal_plan__date', flat=True)
        .first()
    )
    return local.replace(year=last_day.year, month=last_day.month, day=last_day.day) if last_day else local


def validate_attachable_photos(user: AbstractBaseUser, photo_ids, extra_allowed: Q | None = None) -> list[PostPhoto]:
    """Photos uploadées par l'utilisateur, non brouillon, pas encore rattachées à un post (ordre conservé)."""
    if photo_ids in (None, ''):
        return []
    if not isinstance(photo_ids, list):
        raise CookedError('photo_ids must be a list')
    try:
        ids = [int(pid) for pid in photo_ids]
    except (TypeError, ValueError) as exc:
        raise CookedError('photo_ids must contain integers') from exc
    if len(ids) > MAX_POST_PHOTOS:
        raise CookedError(f'You can select up to {MAX_POST_PHOTOS} photos')
    if len(set(ids)) != len(ids):
        raise CookedError('photo_ids must not contain duplicates')
    allowed = Q(uploaded_by=user) & (Q(meal_plan__isnull=True) | Q(meal_plan__user=user))
    if extra_allowed is not None:
        allowed |= extra_allowed
    photos = {p.id: p for p in PostPhoto.objects.filter(id__in=ids, is_draft=False, post__isnull=True).filter(allowed)}
    if len(photos) != len(ids):
        raise CookedError('Some photos are invalid or already attached to a post')
    return [photos[pid] for pid in ids]


def attach_photos(post: Post, photos: list[PostPhoto]) -> None:
    """Rattache des photos au post (à la suite des existantes) et au repas du post."""
    if not photos:
        return
    start = (post.photos.order_by('-order').values_list('order', flat=True).first() or 0) + 1
    for offset, photo in enumerate(photos):
        photo.post = post
        photo.order = start + offset
        update_fields = ['post', 'order']
        if post.meal_plan_id and photo.meal_plan_id != post.meal_plan_id and not photo.recipe_batch_id:
            photo.meal_plan_id = post.meal_plan_id
            update_fields.append('meal_plan')
        photo.save(update_fields=update_fields)
    # Upload direct S3 : la taille d'affichage est lue en tâche de fond (cadre du post côté app).
    from .photo_dimensions import schedule_photo_dimensions

    schedule_photo_dimensions(photos)


def clean_changes(value) -> str:
    """« Ce que tu as changé » : texte libre nettoyé (espaces de bord), plafonné ; '' si absent."""
    if value is None:
        return ''
    if not isinstance(value, str):
        raise CookedError('changes must be a string', 400, 'invalid_changes')
    return value.strip()[:CHANGES_MAX_LENGTH].strip()


def set_batch_changes(meal_plan: MealPlan, batch_id: int, changes: str, undo: dict | None = None) -> None:
    """Pose « Ce que tu as changé » sur la recette `batch_id` du repas ; l'ancienne valeur va dans `undo`."""
    if not changes:
        return
    mprb = MealPlanRecipeBatch.objects.filter(meal_plan=meal_plan, recipe_batch_id=batch_id).first()
    if mprb is None or mprb.changes == changes:
        return
    if undo is not None:
        undo.setdefault('changes', []).append({'mprb_id': mprb.id, 'previous': mprb.changes})
    mprb.changes = changes
    mprb.save(update_fields=['changes', 'updated_at'])


def _meal_plan_batches(meal_plan: MealPlan) -> list[RecipeBatch]:
    return [
        mprb.recipe_batch
        for mprb in meal_plan.meal_plan_recipe_batches.select_related('recipe_batch__recipe').order_by('order')
        if mprb.recipe_batch_id
    ]


def _find_same_day_cooked_post(user, target_date, recipe: Recipe | None, label: str) -> Post | None:
    """Idempotence naturelle : un même plat ne se logue qu'une fois par jour (double tap, retry)."""
    qs = Post.objects.filter(user=user, meal_plan__user=user, meal_plan__date=target_date)
    if recipe:
        return qs.filter(meal_plan__meal_plan_recipe_batches__recipe_batch__recipe=recipe).order_by('id').first()
    if label:
        return (
            qs.filter(Q(label__iexact=label) | Q(meal_plan__custom_label__iexact=label[:80]))
            .filter(meal_plan__meal_plan_recipe_batches__isnull=True)
            .order_by('id')
            .first()
        )
    return None


def _resolve_or_create_meal_plan(user, target_date, meal_time: str, local_dt: datetime, recipe, label):
    """Réutilise un repas existant pertinent, sinon crée le créneau (standard si libre, sinon « other »)."""
    has_post = Exists(Post.objects.filter(meal_plan_id=OuterRef('pk')))
    owned_today = MealPlan.objects.filter(user=user, date=target_date).annotate(_has_post=has_post)

    # 1) Repas planifié ce jour-là qui contient déjà la recette (créneau inféré en priorité).
    if recipe:
        candidates = list(
            owned_today.filter(_has_post=False, meal_plan_recipe_batches__recipe_batch__recipe=recipe).distinct()
        )
        if candidates:
            candidates.sort(key=lambda mp: (mp.slot_key != meal_time, mp.id))
            return candidates[0], False

    # 2) Créneau standard inféré : réutilisé s'il est vide (pas de recette, pas de post, pas d'autre plat).
    if meal_time in _STANDARD_SLOTS:
        existing = owned_today.filter(slot_key=meal_time).first()
        if existing is None:
            return (
                MealPlan.objects.create(
                    user=user,
                    date=target_date,
                    meal_time=meal_time,
                    slot_key=meal_time,
                    custom_label=(label or '')[:80],
                    meal_type='recipe',
                    confirmed=False,
                ),
                True,
            )
        # Sur un créneau standard, custom_label non vide = plat libre déjà prévu (pas un nom de créneau).
        existing_label = (existing.custom_label or '').strip().lower()
        same_dish = not existing_label or (bool(label) and existing_label == label[:80].lower())
        if (
            not existing._has_post
            and same_dish
            and not MealPlanRecipeBatch.objects.filter(meal_plan_id=existing.id).exists()
        ):
            return existing, False

    # 3) Nouveau créneau « other » (le créneau standard est déjà pris par un autre repas).
    return (
        MealPlan.objects.create(
            user=user,
            date=target_date,
            meal_time='other',
            slot_key=str(uuid.uuid4()),
            custom_label=(label or 'Repas')[:80],
            scheduled_time=local_dt.time().replace(second=0, microsecond=0),
            meal_type='recipe',
            confirmed=False,
        ),
        True,
    )


def _publish_if_requested(post: Post, publish: bool) -> Post:
    if publish and not post.is_published:
        from .dish_guests import apply_held_guests

        with transaction.atomic():
            post.is_published = True
            post.save(update_fields=['is_published', 'updated_at'])
            apply_held_guests(post)  # convives d'un plat resté « rien que pour toi » (ckd2 lot 3)
    return post


def log_cooked(
    user: AbstractBaseUser,
    *,
    recipe_id=None,
    label: str | None = None,
    meal_plan_id=None,
    cooked_at=None,
    meal_time: str | None = None,
    comment: str | None = None,
    photo_ids=None,
    cooking_time_minutes=None,
    publish: bool = True,
    basket_item_id=None,
    recipe_text: str | None = None,
    import_url: str | None = None,
    guest_ids=None,
    household_guest_ids=None,
    changes=None,
    dishes=None,
    recipe_batch_id=None,
) -> CookedResult:
    """
    « J'ai cuisiné X » en 1 appel : repas (réutilisé ou créé, confirmé), recette liée et batches
    cuisinés, Post (publié si `publish`). Idempotent par repas et par (jour, plat).
    Valide tout avant d'écrire ; les écritures sont atomiques.

    Toujours une recette (ckd2 lot 2, `cooked_recipe`) : sans `recipe_id`, le plat devient une recette
    (sa propre recette du même nom, une recette déjà importée depuis `import_url`, sinon une nouvelle
    recette au nom du plat) ; `recipe_text` / `import_url` la complètent en arrière-plan, le nom seul
    aussi (ingrédients et étapes proposés par l'IA à partir du nom, lot 2 ter).

    Convives (ckd2 lot 3, `dish_guests`) : `guest_ids` (amis, « Avec qui » / @Léa) ajoutés directement,
    notifiés ; `household_guest_ids` (foyer préajouté d'un plat du planning, `meal_plan_id`) muets.
    Plat non publié : gardés sur `Post.held_guests`, ajoutés à la publication.

    « Ce que tu as changé » (ckd2 lot 3b) : `changes` va sur la recette du plat dans le repas
    (`MealPlanRecipeBatch.changes`), seulement pour une recette suivie (trouvée, prévue, lien) — jamais
    pour une recette écrite ou un nom seul (c'est sa recette). Annuler le retire avec le log.

    Menu (ckd2 lot 3c) : `dishes` = [{recipe_id | import_url | recipe_text | label, changes}] ; un seul plat
    revient au corps simple (le `label` du plat sert de nom si `label` est vide) ; deux et plus → `_log_menu` :
    un repas, une recette par plat (dans l'ordre), un post dont `label` est le titre du repas.

    Ancien batch du carnet (pvo1) : `recipe_batch_id` d'un batch cuisiné « pas encore partagé »
    (`unshared_cooked_batch`), sans repas : ce batch entre dans le repas créé et devient celui du post
    (pas un nouveau batch), donc il ne réapparaît plus dans le carnet ; sans `cooked_at`, le plat garde
    la date du batch (celle du carnet). Ignoré si le plat choisi est une autre recette, avec un repas,
    ou si le batch n'est pas éligible (un autre, déjà partagé…).
    """
    from . import cooked_recipe, dish_guests

    parsed_dishes = _parse_dishes(dishes)
    if len(parsed_dishes) == 1:
        dish = parsed_dishes[0]
        recipe_id = dish.get('recipe_id')
        import_url = dish.get('import_url')
        recipe_text = dish.get('recipe_text')
        changes = dish.get('changes')
        label = label if (label or '').strip() else dish.get('label')
    elif len(parsed_dishes) > 1:
        return _log_menu(
            user,
            dishes=parsed_dishes,
            label=label,
            meal_plan_id=meal_plan_id,
            cooked_at=cooked_at,
            meal_time=meal_time,
            comment=comment,
            photo_ids=photo_ids,
            cooking_time_minutes=cooking_time_minutes,
            publish=publish,
            basket_item_id=basket_item_id,
            guest_ids=guest_ids,
            household_guest_ids=household_guest_ids,
        )

    # ---- Validation (aucune écriture) ----
    label = (label or '').strip()[:LABEL_MAX_LENGTH]
    comment = (comment or '').strip()
    changes = clean_changes(changes)

    recipe = None
    rid = _parse_int(recipe_id, 'recipe_id')
    if rid is not None:
        from .recipe_access import usable_recipe

        recipe = usable_recipe(user, rid)  # jamais la recette privée d'un autre
        if not recipe:
            raise CookedError(f'Recipe {rid} not found', 404, 'recipe_not_found')

    meal_plan = None
    mid = _parse_int(meal_plan_id, 'meal_plan_id')
    if mid is not None:
        meal_plan = MealPlan.objects.filter(get_accessible_meal_plan_filter(user), id=mid).first()
        if not meal_plan:
            raise CookedError('Meal plan not found', 404, 'meal_plan_not_found')
        if not can_manage_meal_plan(user, meal_plan):
            # Invité : on ne modifie pas le repas de l'hôte ; l'app logue sans meal_plan_id.
            # Membre du foyer (HW3) : repas de la semaine partagée → il le cuisine (le post est le sien).
            raise CookedError('Only the meal plan owner can log it as cooked', 403, 'not_meal_plan_owner')

    basket_item = None
    if basket_item_id not in (None, ''):
        basket_item = _basket_item_or_error(user, basket_item_id)
        if meal_plan is None and basket_item.meal_plan_id:
            meal_plan = basket_item.meal_plan  # envie déjà datée : on cuisine son repas
        elif meal_plan is None and recipe is None and not label:
            recipe = basket_item.recipe
            label = '' if recipe else basket_item.label[:LABEL_MAX_LENGTH]

    # ---- Ancien batch du carnet (pvo1) : lié au post plutôt que doublé ----
    linked_batch = None
    bid = _parse_int(recipe_batch_id, 'recipe_batch_id')
    if bid is not None and meal_plan is None:
        linked_batch = unshared_cooked_batch(user, bid)
        if linked_batch is not None and recipe is None and not (label or recipe_text or import_url):
            recipe = linked_batch.recipe
        if linked_batch is not None and (recipe is None or recipe.id != linked_batch.recipe_id):
            linked_batch = None  # un autre plat a été choisi dans la feuille

    # ---- Recette du plat (ckd2 lot 2) ----
    recipe_text = '' if recipe else cooked_recipe.clean_recipe_text(recipe_text)
    url = '' if recipe else cooked_recipe.clean_import_url(import_url)
    if url is None:
        raise CookedError('import_url must be a valid http(s) URL', 400, 'invalid_import_url')
    host = cooked_recipe.link_host(url) if url else ''
    if url:
        recipe_text = ''  # le lien prime : une seule recette par plat
        if cooked_recipe.is_default_link_label(label, host):
            label = ''  # « Recette de marmiton.org » posé par l'app : pas un nom choisi
        recipe = cooked_recipe.find_imported_recipe(user, url)  # déjà importée : liée tout de suite
        if recipe:
            url = ''

    # Recette posée au collage (lot 2 bis, `POST /recipes/import-link/`) : publiée avec le post ; son
    # import encore en cours est renvoyé en `recipe_job` (le fil prendra le titre importé).
    link_recipe = recipe if cooked_recipe.is_unposted_link_recipe(user, recipe) else None
    link_job = cooked_recipe.running_link_job(user, recipe)
    if recipe is not None and recipe.import_source_url and label:
        if cooked_recipe.is_default_link_label(label, cooked_recipe.link_host(recipe.import_source_url)):
            label = ''  # « Recette de marmiton.org » : pas un nom choisi, le titre importé prime

    if not (recipe or label or meal_plan or recipe_text or url):
        raise CookedError('recipe_id, label or meal_plan_id is required', 400, 'missing_dish')

    new_recipe = None  # (titre, plan, nom choisi ?) de la recette à créer dans la transaction
    reused_named_recipe = False  # sa recette du même nom (nom seul) : complétée si restée vide
    meal_has_recipes = bool(meal_plan) and MealPlanRecipeBatch.objects.filter(meal_plan=meal_plan).exists()
    if recipe is None and not meal_has_recipes:
        dish_name = label or (meal_plan.custom_label.strip() if meal_plan else '')
        plan = cooked_recipe.CookedRecipePlan(recipe_text=recipe_text, import_url=url, host=host)
        if not (recipe_text or url):
            recipe = cooked_recipe.find_own_recipe_named(user, dish_name)  # un plat refait = même recette
            reused_named_recipe = recipe is not None
        if recipe is None and (dish_name or recipe_text or url):
            title = dish_name or (
                cooked_recipe.default_link_title(host) if url else cooked_recipe.WRITTEN_RECIPE_DEFAULT_TITLE
            )
            new_recipe = (title, plan, bool(dish_name))
    if recipe_text or reused_named_recipe or (new_recipe is not None and not url):
        changes = ''  # sa propre recette (écrite ou au nom du plat) : rien à « changer »

    if meal_time not in (None, ''):
        meal_time = str(meal_time).strip().lower()
        if meal_time not in _ALLOWED_MEAL_TIMES:
            raise CookedError(f'meal_time must be one of: {", ".join(_ALLOWED_MEAL_TIMES)}')
    if linked_batch is not None and cooked_at in (None, ''):
        local_dt = _batch_cooked_datetime(user, linked_batch)  # le plat garde sa date du carnet
    else:
        local_dt = _resolve_local_datetime(cooked_at)
    if not meal_time:
        meal_time = infer_meal_time_from_hour(local_dt.hour)

    # Ligne datée un autre jour que celui du cuisiné (HW2) : « J'ai cuisiné » le risotto prévu jeudi, un
    # mardi → la ligne est re-datée au jour du cuisiné (`schedule_item`, dans la transaction) au lieu de
    # confirmer le repas de jeudi. Seulement quand le repas vient de la ligne (pas de `meal_plan_id`).
    redate_from = _redate_origin(basket_item, meal_plan if mid is None else None, local_dt.date())

    extra_photos = Q(meal_plan_id=meal_plan.id) if meal_plan else None
    photos = validate_attachable_photos(user, photo_ids, extra_allowed=extra_photos)

    try:
        guest_plan = dish_guests.plan_guests(
            user, guest_ids, household_guest_ids, from_planning=mid is not None and meal_plan is not None
        )
    except dish_guests.GuestError as exc:
        raise CookedError(exc.message, 400, exc.code) from exc

    cooking_time = _parse_int(cooking_time_minutes, 'cooking_time_minutes')
    if cooking_time is not None:
        cooking_time = max(0, cooking_time)

    if basket_item is None:
        basket_item = _basket_item_or_error(
            user, None, meal_plan=meal_plan, cooked_on=local_dt.date(), recipe=recipe, label=label
        )

    # ---- Idempotence ----
    if meal_plan and redate_from is None:
        existing = Post.objects.filter(meal_plan=meal_plan).order_by('-is_published', 'id').first()
        if existing:
            _link_basket_item_to_existing(basket_item, existing)
            return CookedResult(_publish_if_requested(existing, publish), False)
        has_dish = bool(recipe or label or new_recipe or meal_plan.custom_label.strip())
        if not has_dish and not MealPlanRecipeBatch.objects.filter(meal_plan=meal_plan).exists():
            raise CookedError('label or recipe_id is required for an empty meal', 400, 'missing_dish')
    else:
        existing = _find_same_day_cooked_post(user, local_dt.date(), recipe, label)
        if existing:
            _link_basket_item_to_existing(basket_item, existing)
            return CookedResult(_publish_if_requested(existing, publish), False)

    # ---- Écritures ----
    recipe_job = link_job
    created_recipe = None
    with transaction.atomic():
        if new_recipe is not None:
            title, plan, named = new_recipe
            recipe = created_recipe = cooked_recipe.create_cooked_recipe(user, title=title, plan=plan)
            recipe_job = cooked_recipe.enqueue_cooked_recipe_job(user, recipe, plan=plan, keep_title=named)
            if recipe_job is None and named:
                recipe_job = cooked_recipe.enqueue_recipe_completion(user, recipe)  # nom seul (lot 2 ter)
        elif reused_named_recipe:
            recipe_job = cooked_recipe.enqueue_recipe_completion(user, recipe)  # sa recette restée vide
        if redate_from is not None:
            meal_plan = _redate_basket_item(user, basket_item, local_dt.date(), meal_time)
            meal_plan_created = False
        elif meal_plan:
            meal_plan_created = False
        else:
            meal_plan, meal_plan_created = _resolve_or_create_meal_plan(
                user, local_dt.date(), meal_time, local_dt, recipe, label
            )
        undo = {
            'meal_plan_created': meal_plan_created,
            'meal_plan_was_confirmed': False if meal_plan_created else meal_plan.confirmed,
            'meal_type': meal_plan.meal_type,
            'custom_label': meal_plan.custom_label,
            'added_recipe_ids': [],
            'uncooked_batch_ids': [],
        }
        if created_recipe is not None:
            undo['created_recipe_id'] = created_recipe.id
        if link_recipe is not None:
            undo['link_recipe_id'] = link_recipe.id

        if recipe and basket_item and basket_item.recipe_id == recipe.id:
            # Envie du panier : sa recette entre dans le repas avec son batch (liste de courses conservée).
            from recipes.services.basket_service import attach_batch_to_meal_plan

            if attach_batch_to_meal_plan(basket_item, meal_plan):
                undo['added_recipe_ids'].append(recipe.id)
        if (
            linked_batch is not None
            and not MealPlanRecipeBatch.objects.filter(meal_plan=meal_plan, recipe_batch__recipe=recipe).exists()
        ):
            # Ancien batch du carnet : il entre dans le repas (Annuler l'en retire sans le supprimer).
            _attach_existing_batch(meal_plan, linked_batch)
            undo['added_recipe_ids'].append(recipe.id)
            undo['kept_batch_ids'] = [linked_batch.id]
        elif recipe:
            result = add_recipes_to_meal_plan(user, meal_plan.id, [recipe.id])
            undo['added_recipe_ids'] += list(result.added_recipe_ids)

        batches = _meal_plan_batches(meal_plan)
        undo['uncooked_batch_ids'] = [b.id for b in batches if not b.is_cooked]
        for batch in batches:
            complete_recipe_batch_workflow(user, batch)

        update_fields = ['confirmed', 'updated_at']
        meal_plan.confirmed = True
        if batches and meal_plan.meal_type != 'recipe':
            meal_plan.meal_type = 'recipe'
            update_fields.append('meal_type')
        if label and not batches and meal_plan.custom_label != label[:80]:
            # Les clients ≤ 1.0.8 affichent `meal_plan.custom_label` pour un post sans recette.
            meal_plan.custom_label = label[:80]
            update_fields.append('custom_label')
        meal_plan.save(update_fields=update_fields)

        inspired_by = None
        if basket_item is not None:
            from recipes.services.basket_service import mark_item_cooked

            undo['basket_item'] = mark_item_cooked(basket_item, meal_plan, meal_plan_created=meal_plan_created)
            if redate_from is not None:
                undo['basket_item']['redated_from'] = redate_from  # Annuler la remet sur son jour prévu
            inspired_by = basket_item.inspired_by_post if basket_item.inspired_by_post_id else None

        cover = next((b for b in batches if recipe and b.recipe_id == recipe.id), batches[0] if batches else None)
        if cover is not None:
            set_batch_changes(meal_plan, cover.id, changes, undo)
        post = Post.objects.create(
            user=user,
            meal_plan=meal_plan,
            recipe_batch=cover,
            label=label,
            comment=comment,
            cooking_time_minutes=cooking_time,
            is_published=bool(publish),
            cooked_undo=undo,
            inspired_by_post=inspired_by,
            held_guests=None if publish else dish_guests.hold_guests(guest_plan),
        )
        attach_photos(post, photos)
        if publish and guest_plan:
            undo['guests'] = dish_guests.add_guests(user, post, guest_plan)
            if undo['guests']:
                Post.objects.filter(pk=post.pk).update(cooked_undo=undo)

    if inspired_by is not None:
        from recipes.services.basket_service import notify_inspiration_cooked

        notify_inspiration_cooked(post)
    return CookedResult(post, True, recipe_job)


def _attach_existing_batch(meal_plan: MealPlan, batch: RecipeBatch) -> None:
    last = MealPlanRecipeBatch.objects.filter(meal_plan=meal_plan).order_by('-order').values_list('order', flat=True)
    MealPlanRecipeBatch.objects.create(
        meal_plan=meal_plan,
        recipe_batch=batch,
        portions=None,
        is_portions_overridden=False,
        order=(last.first() or 0) + 1,
    )


def _parse_dishes(dishes) -> list[dict]:
    """`dishes` du corps (ckd2 lot 3c) : liste de plats non vides, 8 au plus ; [] si absent."""
    if dishes in (None, '', []):
        return []
    if not isinstance(dishes, list) or not all(isinstance(d, dict) for d in dishes):
        raise CookedError('dishes must be a list of objects', 400, 'invalid_dishes')
    if len(dishes) > MAX_DISHES:
        raise CookedError(f'A meal has at most {MAX_DISHES} dishes', 400, 'too_many_dishes')
    out = []
    for dish in dishes:
        clean = {k: dish.get(k) for k in _DISH_KEYS if dish.get(k) not in (None, '')}
        if any(k in clean for k in ('recipe_id', 'import_url', 'recipe_text', 'label')):
            out.append(clean)
    return out


@dataclass
class _DishPlan:
    """Un plat du menu, validé sans rien écrire ; matérialisé dans la transaction (`_materialize_dish`)."""

    recipe: Recipe | None = None
    new_recipe: tuple | None = None  # (titre, CookedRecipePlan, nom choisi ?)
    link_recipe: Recipe | None = None  # posée au collage, publiée avec le post
    job: dict | None = None  # import au collage encore en cours
    complete_named: bool = False  # sa recette du même nom restée vide : complétée
    changes: str = ''


def _plan_dish(user, dish: dict) -> _DishPlan:
    """Même règles qu'un plat seul (ckd2 lot 2) : recette trouvée, lien, recette écrite, nom seul."""
    from . import cooked_recipe
    from .recipe_access import usable_recipe

    plan = _DishPlan(changes=clean_changes(dish.get('changes')))
    name = str(dish.get('label') or '').strip()[:LABEL_MAX_LENGTH]
    rid = _parse_int(dish.get('recipe_id'), 'recipe_id')
    if rid is not None:
        plan.recipe = usable_recipe(user, rid)
        if plan.recipe is None:
            raise CookedError(f'Recipe {rid} not found', 404, 'recipe_not_found')
        if cooked_recipe.is_unposted_link_recipe(user, plan.recipe):
            plan.link_recipe = plan.recipe
        plan.job = cooked_recipe.running_link_job(user, plan.recipe)
        return plan
    url = cooked_recipe.clean_import_url(dish.get('import_url'))
    if url is None:
        raise CookedError('import_url must be a valid http(s) URL', 400, 'invalid_import_url')
    if url:
        host = cooked_recipe.link_host(url)
        plan.recipe = cooked_recipe.find_imported_recipe(user, url)
        if plan.recipe is None:
            if cooked_recipe.is_default_link_label(name, host):
                name = ''
            title = name or cooked_recipe.default_link_title(host)
            plan.new_recipe = (title, cooked_recipe.CookedRecipePlan(import_url=url, host=host), bool(name))
        return plan
    text = cooked_recipe.clean_recipe_text(dish.get('recipe_text'))
    plan.changes = ''  # sa propre recette (écrite ou au nom du plat) : rien à « changer »
    if text:
        title = name or cooked_recipe.WRITTEN_RECIPE_DEFAULT_TITLE
        plan.new_recipe = (title, cooked_recipe.CookedRecipePlan(recipe_text=text), bool(name))
        return plan
    plan.recipe = cooked_recipe.find_own_recipe_named(user, name)
    if plan.recipe is not None:
        plan.complete_named = True
    else:
        plan.new_recipe = (name, cooked_recipe.CookedRecipePlan(), True)
    return plan


def _materialize_dish(user, plan: _DishPlan, undo: dict) -> tuple[Recipe, dict | None]:
    """Écritures d'un plat du menu (dans la transaction) : recette créée / publiée, suivi éventuel."""
    from . import cooked_recipe

    job = plan.job
    if plan.link_recipe is not None:
        undo.setdefault('link_recipe_ids', []).append(plan.link_recipe.id)
    if plan.new_recipe is not None:
        title, recipe_plan, named = plan.new_recipe
        recipe = cooked_recipe.create_cooked_recipe(user, title=title, plan=recipe_plan)
        undo.setdefault('created_recipe_ids', []).append(recipe.id)
        job = cooked_recipe.enqueue_cooked_recipe_job(user, recipe, plan=recipe_plan, keep_title=named)
        if job is None and named:
            job = cooked_recipe.enqueue_recipe_completion(user, recipe)  # nom seul (lot 2 ter)
        return recipe, job
    if plan.complete_named:
        job = cooked_recipe.enqueue_recipe_completion(user, plan.recipe)
    return plan.recipe, job


def _log_menu(
    user,
    *,
    dishes: list[dict],
    label,
    meal_plan_id,
    cooked_at,
    meal_time,
    comment,
    photo_ids,
    cooking_time_minutes,
    publish,
    basket_item_id,
    guest_ids,
    household_guest_ids,
) -> CookedResult:
    """
    Un menu (ckd2 lot 3c, ~1 % des posts) : plusieurs plats, un repas, un post. Chaque plat devient une
    recette du repas (dans l'ordre), avec son « Ce que tu as changé » sur son `MealPlanRecipeBatch`.
    `label` = « Le repas » (titre libre) ; vide, le post s'appelle « Pâtes au canard et tarte aux pommes ».
    Annuler défait tout (recettes créées comprises), comme un plat seul.
    """
    from . import dish_guests

    # ---- Validation (aucune écriture) ----
    label = (label or '').strip()[:LABEL_MAX_LENGTH]
    comment = (comment or '').strip()
    plans = [_plan_dish(user, d) for d in dishes]

    meal_plan = None
    mid = _parse_int(meal_plan_id, 'meal_plan_id')
    if mid is not None:
        meal_plan = MealPlan.objects.filter(get_accessible_meal_plan_filter(user), id=mid).first()
        if not meal_plan:
            raise CookedError('Meal plan not found', 404, 'meal_plan_not_found')
        if not can_manage_meal_plan(user, meal_plan):
            raise CookedError('Only the meal plan owner can log it as cooked', 403, 'not_meal_plan_owner')

    if meal_time not in (None, ''):
        meal_time = str(meal_time).strip().lower()
        if meal_time not in _ALLOWED_MEAL_TIMES:
            raise CookedError(f'meal_time must be one of: {", ".join(_ALLOWED_MEAL_TIMES)}')
    local_dt = _resolve_local_datetime(cooked_at)
    if not meal_time:
        meal_time = infer_meal_time_from_hour(local_dt.hour)

    extra_photos = Q(meal_plan_id=meal_plan.id) if meal_plan else None
    photos = validate_attachable_photos(user, photo_ids, extra_allowed=extra_photos)
    try:
        guest_plan = dish_guests.plan_guests(user, guest_ids, household_guest_ids, from_planning=meal_plan is not None)
    except dish_guests.GuestError as exc:
        raise CookedError(exc.message, 400, exc.code) from exc
    cooking_time = _parse_int(cooking_time_minutes, 'cooking_time_minutes')
    if cooking_time is not None:
        cooking_time = max(0, cooking_time)

    first_recipe = next((p.recipe for p in plans if p.recipe is not None), None)
    basket_item = _basket_item_or_error(user, basket_item_id) if basket_item_id not in (None, '') else None
    if basket_item is None:
        basket_item = _basket_item_or_error(
            user, None, meal_plan=meal_plan, cooked_on=local_dt.date(), recipe=first_recipe, label=label
        )

    # Ligne datée un autre jour que le cuisiné : re-datée au jour du cuisiné (comme pour un plat seul).
    redate_from = _redate_origin(
        basket_item, basket_item.meal_plan if mid is None and basket_item else None, local_dt.date()
    )

    # ---- Idempotence (le reste : Idempotency-Key) ----
    if meal_plan:
        existing = Post.objects.filter(meal_plan=meal_plan).order_by('-is_published', 'id').first()
        if existing:
            _link_basket_item_to_existing(basket_item, existing)
            return CookedResult(_publish_if_requested(existing, publish), False)

    # ---- Écritures ----
    undo: dict = {'added_recipe_ids': [], 'uncooked_batch_ids': []}
    recipe_jobs: list[dict] = []
    with transaction.atomic():
        recipes: list[tuple[Recipe, str]] = []
        for plan in plans:
            recipe, job = _materialize_dish(user, plan, undo)
            recipes.append((recipe, plan.changes))
            if job:
                recipe_jobs.append({'recipe_id': recipe.id, **job})
        if redate_from is not None:
            meal_plan = _redate_basket_item(user, basket_item, local_dt.date(), meal_time)
            meal_plan_created = False
        elif meal_plan:
            meal_plan_created = False
        else:
            meal_plan, meal_plan_created = _resolve_or_create_meal_plan(
                user, local_dt.date(), meal_time, local_dt, recipes[0][0], label
            )
        undo.update(
            {
                'meal_plan_created': meal_plan_created,
                'meal_plan_was_confirmed': False if meal_plan_created else meal_plan.confirmed,
                'meal_type': meal_plan.meal_type,
                'custom_label': meal_plan.custom_label,
            }
        )
        recipe_ids = list(dict.fromkeys(r.id for r, _ in recipes))
        result = add_recipes_to_meal_plan(user, meal_plan.id, recipe_ids)
        undo['added_recipe_ids'] = list(result.added_recipe_ids)

        batches = _meal_plan_batches(meal_plan)
        undo['uncooked_batch_ids'] = [b.id for b in batches if not b.is_cooked]
        for batch in batches:
            complete_recipe_batch_workflow(user, batch)
        batch_of = {}
        for batch in batches:
            batch_of.setdefault(batch.recipe_id, batch)
        for recipe, changes in recipes:
            if recipe.id in batch_of:
                set_batch_changes(meal_plan, batch_of[recipe.id].id, changes, undo)

        meal_plan.confirmed = True
        meal_plan.meal_type = 'recipe'
        meal_plan.save(update_fields=['confirmed', 'meal_type', 'updated_at'])

        inspired_by = None
        if basket_item is not None:
            from recipes.services.basket_service import mark_item_cooked

            undo['basket_item'] = mark_item_cooked(basket_item, meal_plan, meal_plan_created=meal_plan_created)
            if redate_from is not None:
                undo['basket_item']['redated_from'] = redate_from  # Annuler la remet sur son jour prévu
            inspired_by = basket_item.inspired_by_post if basket_item.inspired_by_post_id else None

        post = Post.objects.create(
            user=user,
            meal_plan=meal_plan,
            recipe_batch=batch_of.get(recipes[0][0].id),
            label=label,
            comment=comment,
            cooking_time_minutes=cooking_time,
            is_published=bool(publish),
            cooked_undo=undo,
            inspired_by_post=inspired_by,
            held_guests=None if publish else dish_guests.hold_guests(guest_plan),
        )
        attach_photos(post, photos)
        if publish and guest_plan:
            undo['guests'] = dish_guests.add_guests(user, post, guest_plan)
            if undo['guests']:
                Post.objects.filter(pk=post.pk).update(cooked_undo=undo)

    if inspired_by is not None:
        from recipes.services.basket_service import notify_inspiration_cooked

        notify_inspiration_cooked(post)
    first_job = {k: v for k, v in recipe_jobs[0].items() if k != 'recipe_id'} if recipe_jobs else None
    return CookedResult(post, True, first_job, recipe_jobs)


def _basket_item_or_error(user, basket_item_id, **match):
    from recipes.services.basket_service import BasketError, resolve_basket_item_for_cooked

    try:
        return resolve_basket_item_for_cooked(user, basket_item_id=basket_item_id, **match)
    except BasketError as exc:
        raise CookedError(exc.message, exc.status_code, exc.code) from exc


def _link_basket_item_to_existing(basket_item, post: Post) -> None:
    """Plat déjà logué aujourd'hui (double tap, autre chemin) : l'envie est cochée sur ce repas."""
    if basket_item is None or not post.meal_plan_id:
        return
    from recipes.services.basket_service import week_owner_ids

    if post.meal_plan.user_id not in week_owner_ids(basket_item.user_id):  # repas du foyer (HW3) compris
        return
    if basket_item.meal_plan_id is None:
        from recipes.services.basket_service import mark_item_cooked

        mark_item_cooked(basket_item, post.meal_plan, meal_plan_created=False)
    if basket_item.inspired_by_post_id and not post.inspired_by_post_id:
        Post.objects.filter(pk=post.pk).update(inspired_by_post_id=basket_item.inspired_by_post_id)
        post.inspired_by_post_id = basket_item.inspired_by_post_id


def undo_cooked(post: Post) -> None:
    """
    « Annuler » juste après un log : supprime le post et restaure l'état du repas noté dans
    `cooked_undo` (repas créé → supprimé ; repas existant → confirmé/recettes/batches restaurés).
    Sans `cooked_undo` (autres flux) : suppression simple du post.
    """
    undo = post.cooked_undo or {}
    meal_plan = post.meal_plan
    user = post.user
    with transaction.atomic():
        if undo.get('guests'):
            from .dish_guests import undo_guests

            undo_guests(post, undo['guests'])  # convives ajoutés par ce log (ckd2 lot 3)
        post.delete()
        if not undo or not meal_plan or Post.objects.filter(meal_plan=meal_plan).exists():
            return

        if undo.get('basket_item'):
            from recipes.services.basket_service import restore_item_after_undo

            restore_item_after_undo(undo['basket_item'])

        kept = undo.get('kept_batch_ids') or []  # ancien batch du carnet (pvo1) : jamais supprimé
        if undo.get('meal_plan_created'):
            batch_ids = list(meal_plan.meal_plan_recipe_batches.values_list('recipe_batch_id', flat=True))
            meal_plan.delete()
            RecipeBatch.objects.filter(
                id__in=batch_ids, created_by=user, meal_plan_recipe_batches__isnull=True, basket_items__isnull=True
            ).exclude(id__in=kept).delete()
            _delete_created_recipes(user, undo)
            return

        added = undo.get('added_recipe_ids') or []
        if added:
            mprbs = MealPlanRecipeBatch.objects.filter(meal_plan=meal_plan, recipe_batch__recipe_id__in=added)
            batch_ids = list(mprbs.values_list('recipe_batch_id', flat=True))
            mprbs.delete()
            # Le batch d'une envie du panier reste (liste de courses) : l'envie redevient « à faire ».
            RecipeBatch.objects.filter(
                id__in=batch_ids, created_by=user, meal_plan_recipe_batches__isnull=True, basket_items__isnull=True
            ).exclude(id__in=kept).delete()

        for change in reversed(undo.get('changes') or []):  # « Ce que tu as changé » posé sur une recette prévue
            MealPlanRecipeBatch.objects.filter(id=change.get('mprb_id')).update(changes=change.get('previous') or '')

        uncooked = undo.get('uncooked_batch_ids') or []
        if uncooked:
            RecipeBatch.objects.filter(id__in=uncooked).update(is_cooked=False)
            CookingProgress.objects.filter(user=user, recipe_batch_id__in=uncooked, status='completed').update(
                status='abandoned'
            )

        meal_plan.confirmed = bool(undo.get('meal_plan_was_confirmed'))
        meal_plan.meal_type = undo.get('meal_type') or meal_plan.meal_type
        meal_plan.custom_label = undo.get('custom_label', meal_plan.custom_label) or ''
        meal_plan.save(update_fields=['confirmed', 'meal_type', 'custom_label', 'updated_at'])
        _delete_created_recipes(user, undo)
        _restore_redated_item(user, undo.get('basket_item'))


def _redate_origin(basket_item, line_meal_plan, cooked_on) -> dict | None:
    """
    Règle HW2 partagée (plat seul et menu) : `line_meal_plan` = repas de la ligne quand c'est elle qui
    désigne le repas (pas de `meal_plan_id` explicite). S'il est daté un autre jour que le cuisiné, non
    confirmé et sans post, renvoie son état d'origine `{date, meal_time}` (la ligne sera re-datée) ; sinon None.
    """
    if (
        basket_item is not None
        and line_meal_plan is not None
        and basket_item.meal_plan_id == line_meal_plan.id
        and not line_meal_plan.confirmed
        and line_meal_plan.date != cooked_on
        and not Post.objects.filter(meal_plan=line_meal_plan).exists()
    ):
        return {'date': line_meal_plan.date.isoformat(), 'meal_time': line_meal_plan.meal_time}
    return None


def _redate_basket_item(user, basket_item, cooked_on, meal_time: str) -> MealPlan:
    """
    Re-date la ligne au jour du cuisiné (HW2) et renvoie son nouveau repas. Créneau du log s'il est vide ce
    jour-là, sinon « other » (repas à elle, jamais mélangé au dîner déjà prévu : comme « Cuisiner maintenant »).
    """
    from recipes.services.basket_service import BasketError, schedule_item

    slot = meal_time if meal_time in _STANDARD_SLOTS else 'other'
    from recipes.services.basket_service import week_owner_ids

    owners = week_owner_ids(user)  # foyer (HW3) : jamais mélangé au dîner prévu de l'autre non plus
    if slot != 'other' and MealPlan.objects.filter(user_id__in=owners, date=cooked_on, slot_key=slot).exists():
        slot = 'other'
    try:
        schedule_item(user, basket_item, date=cooked_on.isoformat(), meal_time=slot)
    except BasketError as exc:
        raise CookedError(exc.message, exc.status_code, exc.code) from exc
    return basket_item.meal_plan


def _restore_redated_item(user, state: dict | None) -> None:
    """Annuler un « J'ai cuisiné » qui avait re-daté la ligne : elle retourne sur son jour prévu."""
    previous = (state or {}).get('redated_from')
    if not previous or not state.get('id'):
        return
    from recipes.services.basket_service import BasketError, schedule_item, week_owner_ids

    item = (
        BasketItem.objects.filter(id=state['id'], user_id__in=week_owner_ids(user)).select_related('meal_plan').first()
    )
    if item is None or (item.meal_plan_id and item.meal_plan.confirmed):
        return
    try:
        schedule_item(user, item, date=previous['date'], meal_time=previous.get('meal_time') or 'dinner')
    except BasketError:
        pass  # la ligne reste datée au jour du cuisiné, non cuisinée


def _delete_created_recipes(user, undo: dict) -> None:
    """Recettes posées par le log (plat seul, recette du collage, plats d'un menu — lot 3c)."""
    ids = [undo.get('created_recipe_id'), undo.get('link_recipe_id')]  # recette du collage (lot 2 bis)
    ids += list(undo.get('created_recipe_ids') or []) + list(undo.get('link_recipe_ids') or [])
    for recipe_id in ids:
        _delete_created_recipe(user, recipe_id)


def _delete_created_recipe(user, recipe_id) -> None:
    """Recette posée par ce log (ckd2 lot 2) : supprimée à l'annulation si plus rien ne l'utilise
    (sa mise en forme / son import en cours s'arrête : la demande part avec elle)."""
    if not recipe_id:
        return
    Recipe.objects.filter(id=recipe_id, created_by=user).exclude(
        Exists(RecipeBatch.objects.filter(recipe_id=OuterRef('pk')))
    ).delete()
