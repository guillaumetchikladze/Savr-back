from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    """Custom User model"""

    email = models.EmailField(unique=True)
    username = models.CharField(max_length=150, unique=True)
    avatar_url = models.URLField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Gamification fields
    level = models.IntegerField(default=1)
    experience_points = models.IntegerField(default=0)

    # Shopping list preferences
    default_shopping_list_days = models.IntegerField(
        default=7, help_text='Nombre de jours par défaut pour la liste de courses'
    )

    # Préférences alimentaires (listes de libellés, ex. tags)
    food_dislikes = models.JSONField(default=list, blank=True)
    allergies = models.JSONField(default=list, blank=True)
    # Régimes: enum strings, séparé des listes (pas d’auto-mapping côté user prefs).
    # Exemples attendus: ["vegetarian", "vegan", "gluten_free", "halal", "kosher"]
    regimes = models.JSONField(default=list, blank=True)
    is_vegetarian = models.BooleanField(
        default=False,
        help_text='Régime végétarien (repérage viande/poisson côté recettes, en complément des listes).',
    )
    onboarding_completed = models.BooleanField(default=False)
    # « J'ai cuisiné » : l'app publie directement (sans confirmation) quand True. Le backend ne fait
    # que stocker la préférence (aucune publication silencieuse côté serveur).
    auto_publish_cooked = models.BooleanField(default=False)
    auto_publish_cooked_set_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Date du dernier choix explicite (null = jamais demandé).',
    )
    # « Ta cuisine » (recipes/services/equipment_catalog.py) : {keys, burners, induction, ovens}. Null = jamais
    # renseigné (on retombe sur la cuisine d'un compte du foyer, sinon cuisine inconnue).
    kitchen_equipment = models.JSONField(
        null=True,
        blank=True,
        help_text='Équipements de cuisine : {"keys": [...], "burners": 4, "induction": false, "ovens": 1}.',
    )
    kitchen_equipment_set_at = models.DateTimeField(
        null=True, blank=True, help_text='Dernier enregistrement de « Ta cuisine » (null = jamais renseigné).'
    )
    # Badges météo (opt-in « Ta ville », jamais de GPS) : ville déclarée, géocodée une fois (Open-Meteo, tâche Celery).
    city = models.CharField(max_length=120, blank=True, default='', help_text='Ville déclarée (badges météo).')
    city_label = models.CharField(
        max_length=160, blank=True, default='', help_text='Ville géocodée (« Lyon, France »).'
    )
    city_latitude = models.FloatField(null=True, blank=True)
    city_longitude = models.FloatField(null=True, blank=True)
    city_geocoded_at = models.DateTimeField(null=True, blank=True)

    # Waitlist / access gate — null = en attente de validation admin
    validated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Date de validation admin. Null = compte en liste d'attente.",
    )

    PLAN_FREE = 'free'
    PLAN_PREMIUM = 'premium'
    PLAN_CHOICES = [
        (PLAN_FREE, 'Free'),
        (PLAN_PREMIUM, 'Premium'),
    ]
    plan = models.CharField(
        max_length=20,
        choices=PLAN_CHOICES,
        default=PLAN_FREE,
        help_text="Plan d'abonnement (socle paywall).",
    )

    # Favorite recipes
    favorite_recipes = models.ManyToManyField(
        'recipes.Recipe', related_name='favorited_by', blank=True, help_text="Recettes favorites de l'utilisateur"
    )

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['username']

    def __str__(self):
        return self.email

    @property
    def is_validated(self):
        return self.validated_at is not None

    def has_feature(self, feature_name: str) -> bool:
        """Entitlement check — AI gated by plan when AI_PAYWALL_ENABLED."""
        from django.conf import settings as django_settings

        if feature_name == 'ai':
            if not getattr(django_settings, 'AI_PAYWALL_ENABLED', False):
                return True
            return self.plan == self.PLAN_PREMIUM
        return False

    @property
    def followers_count(self):
        """Nombre d'amis (followers)"""
        return self.followers.count()

    @property
    def following_count(self):
        """Nombre d'utilisateurs suivis"""
        return self.following.count()


class AllowedEmail(models.Model):
    """Emails pré-approuvés : auto-validés à l'inscription."""

    email = models.EmailField(unique=True)
    note = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Email autorisé'
        verbose_name_plural = 'Emails autorisés'

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.email


class FollowRequest(models.Model):
    """Demande de suivi en attente d'acceptation."""

    STATUS_CHOICES = [
        ('pending', 'En attente'),
        ('accepted', 'Acceptée'),
        ('declined', 'Refusée'),
    ]

    requester = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='sent_follow_requests',
        verbose_name='Demandeur',
    )
    target = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='received_follow_requests',
        verbose_name='Cible',
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending',
        verbose_name='Statut',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['requester', 'target']
        ordering = ['-created_at']
        verbose_name = 'Demande de suivi'
        verbose_name_plural = 'Demandes de suivi'
        indexes = [
            models.Index(fields=['target', 'status'], name='followreq_target_status_idx'),
            models.Index(fields=['requester', 'status'], name='followreq_requester_status_idx'),
        ]

    def __str__(self):
        return f'{self.requester.username} → {self.target.username} ({self.status})'


class Follow(models.Model):
    """Relation de suivi entre utilisateurs (devenir ami)"""

    follower = models.ForeignKey(User, on_delete=models.CASCADE, related_name='following', verbose_name='Ami')
    following = models.ForeignKey(User, on_delete=models.CASCADE, related_name='followers', verbose_name='Suivi')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['follower', 'following']
        ordering = ['-created_at']
        verbose_name = "Relation d'ami"
        verbose_name_plural = "Relations d'amis"

    def __str__(self):
        return f'{self.follower.username} suit {self.following.username}'


class Notification(models.Model):
    """Notification in-app. Textes et types : registre unique `notifications/registry.py` (via `notify()`)."""

    NOTIFICATION_TYPES = [
        ('follow', 'Nouvel ami'),
        ('follow_request', "Demande d'ami"),
        ('recipe_reminder', 'Rappel de recette'),
        ('recipe_shared', 'Recette partagée'),
        ('achievement', 'Nouveau succès'),
        ('meal_invitation', 'Invitation à un repas'),
        ('photo_during_cooking', 'Photo pendant la cuisine'),
        ('photo_after_cooking', 'Photo après la cuisine'),
        ('photo_at_meal_time', "Photo à l'heure du repas"),
        ('post_miam', 'Miam sur votre post'),
        ('post_comment', 'Commentaire sur votre post'),
        ('post_comment_mention', 'Vous êtes mentionné dans un commentaire'),
        ('post_repost', 'Repost de votre post'),
        ('shopping_list_invitation', 'Liste de courses partagée'),
        ('a_mon_tour', 'À mon tour'),
        ('a_mon_tour_cooked', 'À mon tour : plat refait'),
        ('household_request', 'Demande de foyer'),
        ('household_accepted', 'Foyer : demande acceptée'),
        ('table_invitation', 'Invitation à une tablée'),
        ('table_joined', 'Tablée : nouveau membre'),
        ('post_guest', 'Ajouté·e comme convive d’un plat'),
        ('meal_hosted', 'Invité·e à un repas (« On reçoit »)'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications', verbose_name='Utilisateur')
    notification_type = models.CharField(max_length=50, choices=NOTIFICATION_TYPES, verbose_name='Type de notification')
    title = models.CharField(max_length=200, verbose_name='Titre')
    message = models.TextField(verbose_name='Message')
    related_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='sent_notifications',
        blank=True,
        null=True,
        verbose_name='Utilisateur lié',
    )
    is_read = models.BooleanField(default=False, verbose_name='Lu')
    related_post_id = models.IntegerField(null=True, blank=True, verbose_name='ID du post lié')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='Créé le')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Notification'
        verbose_name_plural = 'Notifications'
        indexes = [
            models.Index(fields=['user', 'created_at'], name='notif_user_created_at_idx'),
            models.Index(fields=['user', 'is_read'], name='notif_user_is_read_idx'),
        ]

    def __str__(self):
        return f'{self.title} - {self.user.username}'


class PushDevice(models.Model):
    """Appareil capable de recevoir des notifications push Expo."""

    PLATFORM_CHOICES = [
        ('android', 'Android'),
        ('ios', 'iOS'),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='push_devices',
        verbose_name='Utilisateur',
    )
    expo_push_token = models.CharField(max_length=255, unique=True)
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        verbose_name = 'Appareil push'
        verbose_name_plural = 'Appareils push'

    def __str__(self):
        return f'{self.user.email} - {self.platform} - {self.expo_push_token}'


class UserBlock(models.Model):
    """Blocage unilatéral : blocker ne voit plus blocked, et inversement côté contenu."""

    blocker = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='blocks_initiated',
        verbose_name='Bloqueur',
    )
    blocked = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='blocks_received',
        verbose_name='Bloqué',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['blocker', 'blocked']
        ordering = ['-created_at']
        verbose_name = 'Blocage utilisateur'
        verbose_name_plural = 'Blocages utilisateurs'
        indexes = [
            models.Index(fields=['blocker', 'created_at'], name='userblock_blocker_created_idx'),
            models.Index(fields=['blocked'], name='userblock_blocked_idx'),
        ]

    def __str__(self):
        return f'{self.blocker.username} bloque {self.blocked.username}'


class LoyaltyCard(models.Model):
    """Carte de fidélité associée à un utilisateur, numéro chiffré côté serveur."""

    BARCODE_TYPE_CHOICES = [
        ('ean13', 'EAN-13'),
        ('code128', 'Code 128'),
        ('qr', 'QR Code'),
    ]

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='loyalty_cards',
        verbose_name='Propriétaire',
    )
    name = models.CharField(max_length=100, verbose_name='Nom de la carte')
    emoji = models.CharField(
        max_length=16,
        blank=True,
        verbose_name='Emoji',
        help_text='Petit emoji pour identifier la carte dans l’UI',
    )
    barcode_type = models.CharField(
        max_length=32,
        choices=BARCODE_TYPE_CHOICES,
        default='code128',
        verbose_name='Type de code barre',
    )
    encrypted_number = models.TextField(
        verbose_name='Numéro chiffré',
        help_text='Numéro de carte chiffré avec une clé serveur (non lisible en base).',
    )
    number_last4 = models.CharField(
        max_length=8,
        blank=True,
        verbose_name='4 derniers chiffres',
        help_text='4 derniers chiffres pour affichage (non sensible).',
    )
    is_active = models.BooleanField(default=True, verbose_name='Active')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Carte de fidélité'
        verbose_name_plural = 'Cartes de fidélité'
        indexes = [
            models.Index(fields=['owner', 'is_active'], name='loyaltycard_owner_active_idx'),
        ]

    def __str__(self):
        suffix = f' • ••••{self.number_last4}' if self.number_last4 else ''
        return f'{self.name}{suffix} ({self.owner.email})'


class HouseholdMember(models.Model):
    """
    Foyer (« Foyer + invités », .claude-work/specs/household.md) : les personnes avec qui on mange
    au quotidien, incluses par défaut dans chaque repas et chaque envie du panier, sans invitation.

    Deux sortes d'entrées :
    - **compte** (`user` renseigné) : lien entre deux utilisateurs, consenti (`pending` → `accepted`
      par `user`). Une fois accepté, le lien est **réciproque** : chacun est dans le foyer de l'autre ;
    - **nominative** (`user` vide, ex. « Jules », enfant) : juste un nom, possédée par `owner`,
      partagée avec les comptes liés à `owner`. Acceptée d'office.

    L'`id` de l'entrée sert d'identifiant stable pour l'exclure d'un repas (`excluded_household_ids`).
    Les membres du foyer ne comptent jamais comme convives (stats « Régalés », badge « Hôte », ardoise).
    """

    STATUS_PENDING = 'pending'
    STATUS_ACCEPTED = 'accepted'
    STATUS_DECLINED = 'declined'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'En attente'),
        (STATUS_ACCEPTED, 'Accepté'),
        (STATUS_DECLINED, 'Refusé'),
    ]

    owner = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='household_entries', verbose_name='Ajouté par'
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='household_memberships',
        verbose_name='Compte lié',
    )
    name = models.CharField(max_length=60, blank=True, default='', help_text='Nom affiché (membre sans compte).')
    is_child = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_ACCEPTED)
    responded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at', 'id']
        verbose_name = 'Membre du foyer'
        verbose_name_plural = 'Membres du foyer'
        constraints = [
            models.UniqueConstraint(
                fields=['owner', 'user'],
                condition=models.Q(user__isnull=False),
                name='household_owner_user_uniq',
            ),
            models.CheckConstraint(
                condition=models.Q(user__isnull=True) | ~models.Q(user=models.F('owner')),
                name='household_not_self',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'status'], name='household_user_status_idx'),
        ]

    def __str__(self):
        target = self.user.username if self.user_id else self.name
        return f'{self.owner.username} ⌂ {target} ({self.status})'


class InviteCode(models.Model):
    """
    Lien d'invitation personnel (« Tes amis avant ton premier plat », .claude-work/specs/density.md).

    Un seul code actif par utilisateur (`is_active`), régénérable (l'ancien est désactivé, ses
    utilisations restent comptées dans `InviteRedemption`). Code non devinable (~50 bits, alphabet
    sans caractères ambigus), cf. `accounts.services.invite_service`.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='invite_codes', verbose_name='Parrain')
    code = models.CharField(max_length=16, unique=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = "Code d'invitation"
        verbose_name_plural = "Codes d'invitation"
        constraints = [
            models.UniqueConstraint(
                fields=['user'],
                condition=models.Q(is_active=True),
                name='invitecode_one_active_per_user',
            ),
        ]

    def __str__(self):
        return f'{self.code} ({self.user.username})'


class InviteRedemption(models.Model):
    """
    Utilisation d'un lien d'invitation : trace (parrain, invité, date) pour la mesure de densité
    (« % de nouveaux avec ≥ 3 amis à J7 », `manage.py density_report`). Une ligne par paire.
    `is_acquisition` : l'invité vient d'arriver grâce à ce lien (1re utilisation, compte récent).
    """

    code = models.ForeignKey(InviteCode, on_delete=models.SET_NULL, null=True, blank=True, related_name='redemptions')
    inviter = models.ForeignKey(User, on_delete=models.CASCADE, related_name='invites_sent', verbose_name='Parrain')
    invitee = models.ForeignKey(User, on_delete=models.CASCADE, related_name='invites_received', verbose_name='Invité')
    at_signup = models.BooleanField(default=False, help_text="Code fourni à l'inscription.")
    is_acquisition = models.BooleanField(default=False, help_text='Inscription due à ce lien (compte récent).')
    bypassed_waitlist = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Invitation utilisée'
        verbose_name_plural = 'Invitations utilisées'
        constraints = [
            models.UniqueConstraint(fields=['inviter', 'invitee'], name='inviteredemption_pair_uniq'),
        ]
        indexes = [
            models.Index(fields=['inviter', 'created_at'], name='inviteredemp_inviter_idx'),
            models.Index(fields=['invitee', 'created_at'], name='inviteredemp_invitee_idx'),
        ]

    def __str__(self):
        return f'{self.inviter.username} → {self.invitee.username}'
