"""
Mémo par requête HTTP des comptes liés au foyer (`household_service.account_partner_ids`, HW3b).

`week_owner_ids` est appelé plusieurs fois par requête (basket, repas, accès recette…) : un `contextvar`
activé par `HouseholdRequestCacheMiddleware` évite les requêtes répétées. Hors requête (tâches, services,
websocket, tests directs) le mémo n'est pas actif : aucune donnée périmée possible. Toute écriture sur
`HouseholdMember` (signaux) vide le mémo, donc retirer un lien en cours de requête est vu tout de suite.
"""

from __future__ import annotations

from contextvars import ContextVar

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import HouseholdMember

_cache: ContextVar[dict | None] = ContextVar('household_partner_ids_cache', default=None)


def get(user_id: int) -> list[int] | None:
    cache = _cache.get()
    return None if cache is None else cache.get(user_id)


def put(user_id: int, ids: list[int]) -> None:
    cache = _cache.get()
    if cache is not None:
        cache[user_id] = ids


def clear() -> None:
    cache = _cache.get()
    if cache is not None:
        cache.clear()


@receiver([post_save, post_delete], sender=HouseholdMember, dispatch_uid='household_partner_cache_clear')
def _clear_on_change(sender, **kwargs):
    clear()


class HouseholdRequestCacheMiddleware:
    """Active le mémo `account_partner_ids` le temps d'une requête HTTP."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = _cache.set({})
        try:
            return self.get_response(request)
        finally:
            _cache.reset(token)
