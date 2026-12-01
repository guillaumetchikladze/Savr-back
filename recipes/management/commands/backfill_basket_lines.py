"""
Backfill HW2 : chaque repas futur non cuisiné qui contient des recettes reçoit ses lignes de semaine.

Avant HW2, « Planifier » (page recette), le « + » du planning et le chat créaient des `MealPlan` sans
`BasketItem` → invisibles dans « Cette semaine ». La ligne devient la seule porte d'entrée : on crée, pour
chaque recette d'un repas daté à partir d'aujourd'hui (`date >= today`), non confirmé et non posté, une
ligne datée sur ce repas (`week_start` = lundi de la date, `meal_plan` lié, `owns_meal_plan=False` → la
retirer de la semaine ne supprime jamais le repas, `recipe_batch` = celui du repas).

Idempotent : une recette qui a déjà une ligne sur ce repas est ignorée (relancer ne crée rien).

    python manage.py backfill_basket_lines [--dry-run] [--user <id|username>] [--today YYYY-MM-DD]
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from recipes.services.basket_service import backfill_basket_lines


class Command(BaseCommand):
    help = 'Crée les lignes « Cette semaine » des repas futurs non cuisinés qui n’en ont pas (HW2, idempotent).'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='compte sans rien écrire')
        parser.add_argument('--user', help='id ou username du propriétaire des repas')
        parser.add_argument('--today', help='date de référence YYYY-MM-DD (défaut : aujourd’hui)')

    def handle(self, *args, **options):
        user = None
        if options.get('user'):
            User = get_user_model()
            raw = str(options['user'])
            user = User.objects.filter(id=int(raw)).first() if raw.isdigit() else None
            user = user or User.objects.filter(username=raw).first()
            if user is None:
                raise CommandError(f'Utilisateur introuvable : {raw}')
        today = None
        if options.get('today'):
            try:
                today = date.fromisoformat(options['today'])
            except ValueError as exc:
                raise CommandError('--today doit être une date YYYY-MM-DD') from exc

        dry_run = bool(options.get('dry_run'))
        stats = backfill_basket_lines(today=today, user=user, dry_run=dry_run)
        prefix = '[dry-run] ' if dry_run else ''
        self.stdout.write(
            f'{prefix}{stats["meal_plans"]} repas examinés, {stats["created"]} ligne(s) '
            f'{"à créer" if dry_run else "créée(s)"}, {stats["already_linked"]} recette(s) déjà en ligne, '
            f'{stats["users"]} utilisateur(s).'
        )
