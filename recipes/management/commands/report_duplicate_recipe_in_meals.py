"""
Rapport (lecture seule) des repas qui contiennent plusieurs fois la même recette (HW1).

Cause : `create-batch-and-associate` vérifiait « déjà dans le repas ? » sur le batch qu'il venait de
créer, donc « Cuisiner maintenant » répété ajoutait la recette à chaque fois. Le correctif empêche les
nouveaux doublons ; ce rapport liste les anciens pour revue par le fondateur. **Aucune écriture.**

    python manage.py report_duplicate_recipe_in_meals [--user <id|username>] [--since YYYY-MM-DD] [--limit N]
"""

from datetime import date

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, Max, Min

from recipes.models import MealPlanRecipeBatch


class Command(BaseCommand):
    help = 'Liste (sans rien modifier) les repas contenant la même recette plus d’une fois.'

    def add_arguments(self, parser):
        parser.add_argument('--user', help='id ou username du propriétaire du repas')
        parser.add_argument('--since', help='repas datés à partir de YYYY-MM-DD')
        parser.add_argument('--limit', type=int, default=500, help='nombre maximum de lignes (défaut 500)')

    def handle(self, *args, **options):
        qs = MealPlanRecipeBatch.objects.all()
        if options.get('user'):
            User = get_user_model()
            raw = str(options['user'])
            user = User.objects.filter(id=int(raw)).first() if raw.isdigit() else None
            user = user or User.objects.filter(username=raw).first()
            if user is None:
                raise CommandError(f'Utilisateur introuvable : {raw}')
            qs = qs.filter(meal_plan__user=user)
        if options.get('since'):
            try:
                since = date.fromisoformat(options['since'])
            except ValueError as exc:
                raise CommandError('--since doit être une date YYYY-MM-DD') from exc
            qs = qs.filter(meal_plan__date__gte=since)

        rows = (
            qs.values(
                'meal_plan_id',
                'meal_plan__user__username',
                'meal_plan__date',
                'meal_plan__slot_key',
                'meal_plan__custom_label',
                'meal_plan__confirmed',
                'recipe_batch__recipe_id',
                'recipe_batch__recipe__title',
            )
            .annotate(n=Count('id'), first_batch=Min('recipe_batch_id'), last_batch=Max('recipe_batch_id'))
            .filter(n__gt=1)
            .order_by('-meal_plan__date', 'meal_plan_id', 'recipe_batch__recipe_id')
        )
        limit = max(int(options.get('limit') or 500), 1)
        total = rows.count()
        if not total:
            self.stdout.write('Aucun repas avec une recette en double.')
            return
        self.stdout.write(
            'meal_plan_id\tuser\tdate\tslot\tlabel\tconfirmed\trecipe_id\trecipe\tcount\tbatch_ids(min..max)'
        )
        for row in rows[:limit]:
            self.stdout.write(
                '\t'.join(
                    str(v)
                    for v in (
                        row['meal_plan_id'],
                        row['meal_plan__user__username'],
                        row['meal_plan__date'],
                        row['meal_plan__slot_key'],
                        row['meal_plan__custom_label'] or '',
                        row['meal_plan__confirmed'],
                        row['recipe_batch__recipe_id'],
                        row['recipe_batch__recipe__title'],
                        row['n'],
                        f'{row["first_batch"]}..{row["last_batch"]}',
                    )
                )
            )
        meals = len({r['meal_plan_id'] for r in rows})
        shown = min(limit, total)
        self.stdout.write(f'{total} doublon(s) recette × repas sur {meals} repas ({shown} affiché(s)). Rien modifié.')
