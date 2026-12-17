from django.utils import timezone
from rest_framework import serializers
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from .models import (
    Profile, PlayerStats, Club, Court, Booking, Match, MatchParticipant,
    MatchMessage, MatchComment, Rating, CourtRating, Notification, DeviceToken, CommunityPost,
    PostReply, CommunityGroup, FriendRequest, Friendship, PrivateMessage,
    BlockedUser, SavedClub, BookingRefund, ScheduleException
)
from . import slots as slot_rules



def _is_dashboard_user(user):
    """Admin ou compte club (même règle que views.is_manager_or_admin, sans import circulaire)."""
    if user.is_superuser or user.is_staff:
        return True
    profile = getattr(user, 'profile', None)
    return bool(profile and profile.role in ('admin', 'superadmin', 'manager'))


def get_user_avatar_url(profile, request=None):
    """Helper to get avatar URL, preferring external_avatar_url over local avatar."""
    if profile.external_avatar_url:
        return profile.external_avatar_url
    if profile.avatar:
        if request:
            return request.build_absolute_uri(profile.avatar.url)
        return profile.avatar.url
    return None


class UserSerializer(serializers.ModelSerializer):
    """Basic user serializer"""
    password = serializers.CharField(write_only=True, required=False, validators=[validate_password])

    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'first_name', 'last_name', 'password', 'date_joined', 'is_active', 'is_staff', 'is_superuser']
        read_only_fields = ['id', 'date_joined']

    def create(self, validated_data):
        password = validated_data.pop('password', None)
        user = User.objects.create_user(**validated_data)
        if password:
            user.set_password(password)
            user.save()
        return user

    def update(self, instance, validated_data):
        password = validated_data.pop('password', None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if password:
            instance.set_password(password)
        instance.save()
        return instance


class ProfileSerializer(serializers.ModelSerializer):
    """User profile serializer"""
    user = UserSerializer(read_only=True)
    is_staff = serializers.BooleanField(source='user.is_staff', read_only=True)
    is_active = serializers.BooleanField(source='user.is_active', read_only=True)
    avatar_url = serializers.SerializerMethodField()
    tier_name = serializers.SerializerMethodField()

    class Meta:
        model = Profile
        fields = [
            'id', 'user', 'is_staff', 'is_active', 'role', 'full_name', 'phone_number', 'avatar', 'avatar_url',
            'bio', 'location', 'skill_level', 'evaluation_type', 'is_verified', 'right_handed', 'is_completed',
            'public_skill_level', 'total_skill_ratings', 'rating_points', 'tier_level', 'tier_name',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'user', 'public_skill_level', 'total_skill_ratings', 'rating_points', 'tier_level', 'tier_name', 'created_at', 'updated_at']

    def get_avatar_url(self, obj):
        if obj.external_avatar_url:
            return obj.external_avatar_url
        if obj.avatar:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.avatar.url)
            return obj.avatar.url
        return None

    def get_tier_name(self, obj):
        return obj.get_tier_name()


class PlayerStatsSerializer(serializers.ModelSerializer):
    """Player statistics serializer"""
    user = UserSerializer(read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    win_rate = serializers.SerializerMethodField()
    public_skill_level = serializers.FloatField(source='user.profile.public_skill_level', read_only=True)
    total_skill_ratings = serializers.IntegerField(source='user.profile.total_skill_ratings', read_only=True)
    skill_level = serializers.IntegerField(source='user.profile.skill_level', read_only=True)

    matches_played = serializers.SerializerMethodField()
    matches_won = serializers.SerializerMethodField()
    matches_lost = serializers.SerializerMethodField()

    class Meta:
        model = PlayerStats
        fields = [
            'id', 'user', 'username', 'matches_played', 'matches_won', 'matches_lost',
            'win_rate', 'total_hours', 'favorite_clubs', 'achievements',
            'skill_progression', 'badges', 'city', 'favorite_club',
            'public_skill_level', 'total_skill_ratings', 'skill_level', 'updated_at'
        ]
        read_only_fields = ['id', 'user', 'username', 'win_rate', 'public_skill_level', 'total_skill_ratings', 'skill_level', 'updated_at']

    def get_matches_played(self, obj):
        from app.models import Match, MatchParticipant
        from django.db.models import Q
        user = obj.user
        if not user:
            return obj.matches_played
        participant_match_ids = MatchParticipant.objects.filter(
            user=user, status='confirmed'
        ).values_list('match_id', flat=True)

        completed_count = Match.objects.filter(
            status='completed'
        ).filter(
            Q(organizer=user) | Q(id__in=participant_match_ids)
        ).distinct().count()
        return max(obj.matches_played, completed_count)

    def get_matches_won(self, obj):
        from app.models import Match
        user = obj.user
        if not user:
            return obj.matches_won
        won_count = Match.objects.filter(
            status='completed', winners=user
        ).distinct().count()
        return max(obj.matches_won, won_count)

    def get_matches_lost(self, obj):
        from app.models import Match
        user = obj.user
        if not user:
            return obj.matches_lost
        lost_count = Match.objects.filter(
            status='completed', losers=user
        ).distinct().count()
        return max(obj.matches_lost, lost_count)

    def get_win_rate(self, obj):
        played = self.get_matches_played(obj)
        won = self.get_matches_won(obj)
        if played == 0:
            return 0.0
        return round((won / played) * 100, 1)


class CourtSerializer(serializers.ModelSerializer):
    """Court serializer"""
    club_name = serializers.CharField(source='club.name', read_only=True)
    current_price = serializers.SerializerMethodField()

    class Meta:
        model = Court
        fields = [
            'id', 'club', 'club_name', 'name', 'court_type', 'is_indoor',
            'is_available', 'prices', 'price_per_hour', 'current_price',
            'features', 'slot_duration', 'schedule', 'created_at', 'updated_at'
        ]
        # Le club vient de l'URL à la création et ne change jamais ensuite : un gestionnaire ne peut
        # pas déplacer un terrain vers le club d'un autre.
        read_only_fields = ['id', 'club', 'club_name', 'current_price', 'created_at', 'updated_at']

    def get_current_price(self, obj):
        return obj.get_current_price()

    def validate_slot_duration(self, value):
        if value < slot_rules.MIN_DURATION or value > slot_rules.MAX_DURATION:
            raise serializers.ValidationError('La durée d\'un créneau doit être comprise entre 30 minutes et 4 heures.')
        return value

    def validate_schedule(self, value):
        error = slot_rules.validate_hours(value or {})
        if error:
            raise serializers.ValidationError(error)
        return value or {}

    def validate_prices(self, value):
        if value in (None, ''):
            return {}
        if not isinstance(value, dict):
            raise serializers.ValidationError('Les tarifs sont illisibles.')
        for key in ('peak_start', 'peak_end'):
            if value.get(key) and not slot_rules._RANGE.match(f"{value[key]}-23:59"):
                raise serializers.ValidationError('Les heures pleines doivent être au format HH:MM.')
        for key in ('peak', 'weekend', 'off_peak'):
            if value.get(key) not in (None, ''):
                try:
                    if float(value[key]) < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    raise serializers.ValidationError('Les tarifs doivent être des nombres positifs.')
        return value

    def validate_price_per_hour(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError('Le tarif doit être un nombre positif.')
        return value


class ClubSerializer(serializers.ModelSerializer):
    """Club serializer with nested courts"""
    courts = CourtSerializer(many=True, read_only=True)
    distance = serializers.SerializerMethodField()
    price_range = serializers.SerializerMethodField()
    primary_photo = serializers.SerializerMethodField()

    class Meta:
        model = Club
        fields = [
            'id', 'name', 'address', 'city', 'postal_code', 'latitude', 'longitude',
            'phone', 'email', 'website', 'reservation_link', 'images', 'primary_photo', 'rating',
            'review_count', 'opening_hours', 'amenities', 'price_min', 'price_max',
            'currency', 'is_partner', 'is_draft', 'manager', 'courts', 'distance', 'price_range',
            'source', 'osm_id', 'created_at', 'updated_at'
        ]
        # source / osm_id : l'app y reconnaît un club enregistré depuis OpenStreetMap, le recensement ou Sirene, et
        # garde sa fiche riche (créneaux, infos) tant que le club n'est pas géré dans PadelUp.
        read_only_fields = ['id', 'review_count', 'distance', 'price_range', 'primary_photo', 'is_draft', 'source',
                            'osm_id', 'created_at', 'updated_at']

    def to_representation(self, obj):
        data = super().to_representation(obj)
        # Fiche du club (champs obligatoires, pourcentage) : pour le dashboard seulement.
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated and _is_dashboard_user(user):
            from .club_profile import completion
            data['profile_completion'] = completion(obj)
        return data

    def validate_manager(self, user):
        # Un compte club gère un seul club (et un club n'a qu'un compte, Club.manager).
        if user is None:
            return user
        others = Club.objects.filter(manager=user)
        if self.instance is not None:
            others = others.exclude(pk=self.instance.pk)
        if others.exists():
            raise serializers.ValidationError(
                f"Ce compte club gère déjà le club « {others.first().name} ». Un compte ne gère qu'un club."
            )
        return user

    def validate_opening_hours(self, value):
        # Les horaires du club donnent les créneaux des terrains qui n'ont pas les leurs (slots.py).
        error = slot_rules.validate_hours(value or {})
        if error:
            raise serializers.ValidationError(error)
        return value or {}

    def get_primary_photo(self, obj):
        """Return the first cloud-hosted image URL, or the local ImageField URL as fallback."""
        if obj.images:
            return obj.images[0]
        if obj.primary_photo:
            request = self.context.get('request')
            url = obj.primary_photo.url
            if request is not None:
                return request.build_absolute_uri(url)
            return url
        return None

    def get_distance(self, obj):
        request = self.context.get('request')
        if request and 'lat' in request.query_params and 'lng' in request.query_params:
            return obj.get_distance_from(
                request.query_params['lat'],
                request.query_params['lng']
            )
        return None

    def get_price_range(self, obj):
        return {
            'min': float(obj.price_min),
            'max': float(obj.price_max),
            'currency': obj.currency
        }


class BookingRefundSerializer(serializers.ModelSerializer):
    method_display = serializers.CharField(source='get_method_display', read_only=True)
    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = BookingRefund
        fields = ['id', 'amount', 'method', 'method_display', 'reason', 'created_by_name', 'created_at']
        read_only_fields = fields

    def get_created_by_name(self, obj):
        user = obj.created_by
        if not user:
            return None
        profile = getattr(user, 'profile', None)
        return (profile.full_name if profile and profile.full_name else None) or user.username


class BookingSerializer(serializers.ModelSerializer):
    """Booking serializer"""
    court_name = serializers.CharField(source='court.name', read_only=True)
    club_name = serializers.CharField(source='court.club.name', read_only=True)
    club_id = serializers.IntegerField(source='court.club_id', read_only=True)
    user_name = serializers.CharField(source='user.username', read_only=True)
    user_full_name = serializers.SerializerMethodField()
    user_email = serializers.CharField(source='user.email', read_only=True)
    user_phone = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    payment_status_display = serializers.CharField(source='get_payment_status_display', read_only=True)
    cancelled_by_club = serializers.SerializerMethodField()

    class Meta:
        model = Booking
        fields = [
            'id', 'court', 'court_name', 'club_id', 'club_name', 'user', 'user_name', 'user_full_name',
            'user_email', 'user_phone', 'date', 'start_time', 'end_time', 'duration', 'status', 'status_display',
            'total_amount', 'currency', 'payment_intent_id', 'payment_status', 'payment_status_display',
            'refunded_amount', 'cancelled_at', 'cancellation_reason', 'cancelled_by_club',
            'created_at', 'updated_at'
        ]
        # Le joueur choisit le terrain et l'heure ; le prix, le statut et le paiement sont fixés par le
        # serveur ou par le club (annulation, remboursement).
        read_only_fields = [
            'id', 'court_name', 'club_id', 'club_name', 'user', 'user_name', 'user_full_name', 'user_email',
            'user_phone', 'status', 'status_display', 'total_amount', 'currency', 'payment_intent_id',
            'payment_status', 'payment_status_display', 'refunded_amount', 'cancelled_at',
            'cancellation_reason', 'cancelled_by_club', 'created_at', 'updated_at'
        ]
        # Les conflits de créneau sont vérifiés dans la vue (chevauchements, sous verrou) : le validateur
        # automatique refusait aussi les créneaux libérés par une annulation.
        validators = []
        extra_kwargs = {'duration': {'required': False}, 'end_time': {'required': False}}

    def get_user_full_name(self, obj):
        profile = getattr(obj.user, 'profile', None)
        return (profile.full_name if profile else '') or obj.user.get_full_name() or obj.user.username

    def get_user_phone(self, obj):
        profile = getattr(obj.user, 'profile', None)
        return profile.phone_number if profile else ''

    def get_cancelled_by_club(self, obj):
        return bool(obj.status == 'cancelled' and obj.cancelled_by_id and obj.cancelled_by_id != obj.user_id)

    def create(self, validated_data):
        booking = super().create(validated_data)
        booking.total_amount = booking.calculate_total()
        booking.save()
        return booking


class BookingDetailSerializer(BookingSerializer):
    """Réservation avec l'historique des remboursements (fiche du dashboard)."""
    refunds = BookingRefundSerializer(many=True, read_only=True)

    class Meta(BookingSerializer.Meta):
        fields = BookingSerializer.Meta.fields + ['refunds']
        read_only_fields = BookingSerializer.Meta.read_only_fields + ['refunds']


class ScheduleExceptionSerializer(serializers.ModelSerializer):
    kind_display = serializers.CharField(source='get_kind_display', read_only=True)
    court_name = serializers.CharField(source='court.name', read_only=True, default=None)

    class Meta:
        model = ScheduleException
        fields = [
            'id', 'club', 'court', 'court_name', 'kind', 'kind_display', 'date', 'start_time', 'end_time',
            'price', 'reason', 'created_at'
        ]
        read_only_fields = ['id', 'club', 'court_name', 'kind_display', 'created_at']


class MatchParticipantSerializer(serializers.ModelSerializer):
    """Match participant serializer"""
    user_info = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    # Flutter-compatible fields at top level
    userId = serializers.IntegerField(source='user.id', read_only=True)
    userName = serializers.SerializerMethodField()
    userAvatar = serializers.SerializerMethodField()
    userSkillLevel = serializers.SerializerMethodField()
    userEvaluationType = serializers.SerializerMethodField()

    class Meta:
        model = MatchParticipant
        fields = [
            'id', 'match', 'user', 'user_name', 'user_info', 'status', 'status_display',
            'amount_paid', 'payment_status', 'payment_intent_id', 'joined_at',
            'userId', 'userName', 'userAvatar', 'userSkillLevel', 'userEvaluationType'
        ]
        read_only_fields = ['id', 'user_name', 'user_info', 'status_display', 'joined_at', 'userId', 'userName', 'userAvatar', 'userSkillLevel', 'userEvaluationType']

    def get_user_name(self, obj):
        if obj.user:
            if hasattr(obj.user, 'profile') and obj.user.profile.full_name and obj.user.profile.full_name.strip():
                return obj.user.profile.full_name.strip()
            full_name = obj.user.get_full_name()
            if full_name and full_name.strip():
                return full_name.strip()
            return obj.user.username
        return ''

    def get_userName(self, obj):
        return self.get_user_name(obj)

    def get_user_info(self, obj):
        if obj.user:
            request = self.context.get('request')
            avatar_url = get_user_avatar_url(obj.user.profile, request) if hasattr(obj.user, 'profile') else None
            full_name = obj.user.profile.full_name.strip() if hasattr(obj.user, 'profile') and obj.user.profile.full_name else ''
            if not full_name:
                full_name = obj.user.get_full_name().strip()
            display_name = full_name if full_name else obj.user.username
            return {
                'id': obj.user.id,
                'username': obj.user.username,
                'name': display_name,
                'full_name': display_name,
                'first_name': obj.user.first_name,
                'last_name': obj.user.last_name,
                'skill_level': obj.user.profile.skill_level if hasattr(obj.user, 'profile') else None,
                'evaluation_type': obj.user.profile.evaluation_type if hasattr(obj.user, 'profile') else 'new',
                'avatar': avatar_url
            }
        return None

    def get_userAvatar(self, obj):
        """Get user avatar URL for Flutter"""
        if obj.user and hasattr(obj.user, 'profile'):
            request = self.context.get('request')
            return get_user_avatar_url(obj.user.profile, request)
        return None

    def get_userSkillLevel(self, obj):
        """Get user skill level for Flutter"""
        if obj.user and hasattr(obj.user, 'profile'):
            return obj.user.profile.skill_level
        return None

    def get_userEvaluationType(self, obj):
        """Get user evaluation type for Flutter"""
        if obj.user and hasattr(obj.user, 'profile'):
            return obj.user.profile.evaluation_type
        return 'new'


class MatchSerializer(serializers.ModelSerializer):
    """Match serializer"""
    participants = MatchParticipantSerializer(many=True, read_only=True)
    organizer_info = serializers.SerializerMethodField()
    organizer_name = serializers.SerializerMethodField()
    organizer_avatar = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()
    club_name = serializers.CharField(source='club.name', read_only=True)
    court_name = serializers.CharField(source='court.name', read_only=True)
    participants_count = serializers.SerializerMethodField()
    comments_count = serializers.SerializerMethodField()
    share_link = serializers.SerializerMethodField()

    # Backward compatibility fields for booking-based matches
    date = serializers.SerializerMethodField()
    start_time = serializers.SerializerMethodField()
    end_time = serializers.SerializerMethodField()

    class Meta:
        model = Match
        fields = [
            'id', 'title', 'description', 'match_type', 'club', 'club_name',
            'court', 'court_name', 'booking', 'date_time', 'duration',
            'date', 'start_time', 'end_time',  # Backward compatibility
            'organizer', 'organizer_name', 'organizer_avatar', 'organizer_info', 'max_players',
            'min_skill_level', 'max_skill_level', 'price_per_player', 'currency',
            'evaluation_type', 'min_skill_level_new', 'max_skill_level_new',
            'min_skill_level_old', 'max_skill_level_old',
            'status', 'is_public', 'is_open', 'share_code', 'share_link',
            'participants', 'participants_count', 'comments_count', 'location', 'winners', 'losers',
            'created_at', 'updated_at', 'is_edited', 'edited_at'
        ]
        read_only_fields = [
            'id', 'organizer', 'organizer_name', 'organizer_avatar', 'organizer_info', 'club_name', 'court_name',
            'participants_count', 'comments_count', 'location', 'share_code', 'share_link',
            'date', 'start_time', 'end_time', 'created_at', 'updated_at', 'is_edited', 'edited_at'
        ]

    def get_organizer_name(self, obj):
        if hasattr(obj.organizer, 'profile') and obj.organizer.profile.full_name and obj.organizer.profile.full_name.strip():
            return obj.organizer.profile.full_name.strip()
        full_name = obj.organizer.get_full_name()
        if full_name and full_name.strip():
            return full_name.strip()
        return obj.organizer.username

    def get_organizer_avatar(self, obj):
        request = self.context.get('request')
        return get_user_avatar_url(obj.organizer.profile, request) if hasattr(obj.organizer, 'profile') else None

    def get_organizer_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.organizer.profile, request) if hasattr(obj.organizer, 'profile') else None
        full_name = obj.organizer.profile.full_name if hasattr(obj.organizer, 'profile') else None
        display_name = full_name or obj.organizer.get_full_name() or obj.organizer.username
        return {
            'id': obj.organizer.id,
            'username': obj.organizer.username,
            'full_name': full_name,
            'name': display_name,
            'skill_level': obj.organizer.profile.skill_level if hasattr(obj.organizer, 'profile') else None,
            'evaluation_type': obj.organizer.profile.evaluation_type if hasattr(obj.organizer, 'profile') else 'new',
            'avatar': avatar_url
        }

    def get_location(self, obj):
        return obj.get_location_info()

    def get_participants_count(self, obj):
        return obj.get_accepted_participants_count()

    def get_comments_count(self, obj):
        if not obj.is_public:
            return 0
        return obj.comments.count()

    def get_share_link(self, obj):
        if obj.share_code:
            return f'/match/share/{obj.share_code}'
        return None

    def get_date(self, obj):
        if obj.booking:
            return obj.booking.date
        if obj.date_time:
            local_dt = timezone.localtime(obj.date_time) if timezone.is_aware(obj.date_time) else obj.date_time
            return local_dt.date()
        return None

    def get_start_time(self, obj):
        if obj.booking:
            return obj.booking.start_time
        if obj.date_time:
            local_dt = timezone.localtime(obj.date_time) if timezone.is_aware(obj.date_time) else obj.date_time
            return local_dt.time()
        return None

    def get_end_time(self, obj):
        if obj.booking:
            return obj.booking.end_time
        if obj.date_time:
            from datetime import timedelta
            local_dt = timezone.localtime(obj.date_time) if timezone.is_aware(obj.date_time) else obj.date_time
            end_time = local_dt + timedelta(minutes=obj.duration)
            return end_time.time()
        return None

    def validate_date_time(self, value):
        """Ensure match date and time is in the future"""
        if value:
            from datetime import timedelta
            now = timezone.now()
            target_dt = value
            if not timezone.is_aware(target_dt):
                target_dt = timezone.make_aware(target_dt)
            # Allow a 60-second buffer for network and form submission latency
            if target_dt < (now - timedelta(seconds=60)):
                # If updating an existing match without changing its date_time, allow it
                if not self.instance or self.instance.date_time != value:
                    raise serializers.ValidationError("La date choisie est déjà passée. Veuillez choisir une date et une heure à venir.")
        return value

    def create(self, validated_data):
        match = super().create(validated_data)
        # Automatically add organizer as confirmed participant
        MatchParticipant.objects.create(
            match=match,
            user=match.organizer,
            status='confirmed'
        )
        return match


class MatchMessageSerializer(serializers.ModelSerializer):
    """Match chat message serializer"""
    sender_info = serializers.SerializerMethodField()
    sender_name = serializers.CharField(source='sender.username', read_only=True)

    class Meta:
        model = MatchMessage
        fields = ['id', 'match', 'sender', 'sender_name', 'sender_info', 'content', 'created_at']
        read_only_fields = ['id', 'sender_name', 'sender_info', 'created_at']

    def get_sender_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.sender.profile, request) if hasattr(obj.sender, 'profile') else None
        return {
            'id': obj.sender.id,
            'username': obj.sender.username,
            'avatar': avatar_url
        }


def check_is_admin(user):
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser or user.is_staff:
        return True
    try:
        return getattr(user, 'profile', None) and user.profile.role in ['admin', 'superadmin']
    except Exception:
        return False


class MatchCommentSerializer(serializers.ModelSerializer):
    """Match comment serializer with author info and nested replies"""
    author_info = serializers.SerializerMethodField()
    author_name = serializers.SerializerMethodField()
    match_title = serializers.SerializerMethodField()
    replies = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()

    class Meta:
        model = MatchComment
        fields = [
            'id', 'match', 'match_title', 'author', 'author_name', 'author_info',
            'content', 'parent_comment', 'replies', 'created_at', 'can_delete'
        ]
        read_only_fields = ['id', 'author', 'author_name', 'author_info', 'match_title', 'replies', 'created_at', 'can_delete']

    def get_match_title(self, obj):
        if obj.match:
            return obj.match.title or f"Match #{obj.match.id}"
        return ""

    def get_author_name(self, obj):
        profile = getattr(obj.author, 'profile', None)
        if profile and profile.full_name and profile.full_name.strip():
            return profile.full_name.strip()
        full_name = obj.author.get_full_name()
        if full_name and full_name.strip():
            return full_name.strip()
        return obj.author.username

    def get_author_info(self, obj):
        request = self.context.get('request')
        profile = getattr(obj.author, 'profile', None)
        avatar_url = get_user_avatar_url(profile, request) if profile else None
        skill_level = profile.skill_level if profile else 5
        tier_name = profile.get_tier_name() if profile and hasattr(profile, 'get_tier_name') else 'Intermédiaire'

        full_name = ''
        if profile and profile.full_name and profile.full_name.strip():
            full_name = profile.full_name.strip()
        elif obj.author.get_full_name() and obj.author.get_full_name().strip():
            full_name = obj.author.get_full_name().strip()
        display_name = full_name if full_name else obj.author.username

        return {
            'id': obj.author.id,
            'username': obj.author.username,
            'full_name': full_name,
            'display_name': display_name,
            'avatar': avatar_url,
            'skill_level': skill_level,
            'tier_name': tier_name,
        }

    def get_replies(self, obj):
        if obj.parent_comment is None:
            children = obj.replies.all().select_related('author__profile')
            return MatchCommentSerializer(children, many=True, context=self.context).data
        return []

    def get_can_delete(self, obj):
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return (obj.author == request.user or
                obj.match.organizer == request.user or
                check_is_admin(request.user))


class AdminCommentSerializer(serializers.ModelSerializer):
    """Admin moderation serializer for match comments"""
    author_info = serializers.SerializerMethodField()
    author_name = serializers.SerializerMethodField()
    match_info = serializers.SerializerMethodField()
    parent_info = serializers.SerializerMethodField()
    replies_count = serializers.SerializerMethodField()

    class Meta:
        model = MatchComment
        fields = [
            'id', 'match', 'match_info', 'author', 'author_name', 'author_info',
            'content', 'parent_comment', 'parent_info', 'replies_count',
            'created_at'
        ]

    def get_author_name(self, obj):
        profile = getattr(obj.author, 'profile', None)
        if profile and profile.full_name and profile.full_name.strip():
            return profile.full_name.strip()
        full_name = obj.author.get_full_name()
        if full_name and full_name.strip():
            return full_name.strip()
        return obj.author.username

    def get_author_info(self, obj):
        request = self.context.get('request')
        profile = getattr(obj.author, 'profile', None)
        avatar_url = get_user_avatar_url(profile, request) if profile else None
        skill_level = profile.skill_level if profile else 5
        tier_name = profile.get_tier_name() if profile and hasattr(profile, 'get_tier_name') else 'Intermédiaire'
        full_name = self.get_author_name(obj)

        return {
            'id': obj.author.id,
            'username': obj.author.username,
            'email': obj.author.email,
            'full_name': full_name,
            'display_name': full_name,
            'avatar': avatar_url,
            'skill_level': skill_level,
            'tier_name': tier_name,
        }

    def get_match_info(self, obj):
        if not obj.match:
            return None
        return {
            'id': obj.match.id,
            'title': obj.match.title or f"Match #{obj.match.id}",
            'date_time': obj.match.date_time,
            'club_name': obj.match.club.name if obj.match.club else None,
            'court_name': obj.match.court.name if obj.match.court else None,
            'is_public': obj.match.is_public,
            'status': obj.match.status,
        }

    def get_parent_info(self, obj):
        if not obj.parent_comment:
            return None
        parent_author = obj.parent_comment.author
        author_name = parent_author.username
        if hasattr(parent_author, 'profile') and parent_author.profile.full_name:
            author_name = parent_author.profile.full_name
        return {
            'id': obj.parent_comment.id,
            'author_name': author_name,
            'content_preview': obj.parent_comment.content[:80] + ('...' if len(obj.parent_comment.content) > 80 else ''),
        }

    def get_replies_count(self, obj):
        return obj.replies.count()


class RatingSerializer(serializers.ModelSerializer):
    """Player rating serializer"""
    rater_name = serializers.CharField(source='rater.username', read_only=True)
    rated_user_name = serializers.CharField(source='rated_user.username', read_only=True)

    class Meta:
        model = Rating
        fields = [
            'id', 'match', 'rater', 'rater_name', 'rated_user',
            'rated_user_name', 'rating', 'comment', 'created_at'
        ]
        read_only_fields = ['id', 'rater', 'rater_name', 'rated_user_name', 'created_at']


class CourtRatingSerializer(serializers.ModelSerializer):
    """Court rating serializer"""
    rater_name = serializers.CharField(source='rater.username', read_only=True)
    court_name = serializers.CharField(source='court.name', read_only=True)
    club_name = serializers.CharField(source='court.club.name', read_only=True)

    class Meta:
        model = CourtRating
        fields = [
            'id', 'court', 'court_name', 'club_name', 'match', 'rater',
            'rater_name', 'rating', 'comment', 'created_at'
        ]
        read_only_fields = ['id', 'court_name', 'club_name', 'rater_name', 'created_at']


class DeviceTokenSerializer(serializers.ModelSerializer):
    """Device token registration serializer"""
    class Meta:
        model = DeviceToken
        fields = ['token', 'device_type']


class NotificationSerializer(serializers.ModelSerializer):
    """Notification serializer"""
    match_info = serializers.SerializerMethodField()
    friend_request_info = serializers.SerializerMethodField()
    club_info = serializers.SerializerMethodField()
    type_display = serializers.CharField(source='get_type_display', read_only=True)

    class Meta:
        model = Notification
        fields = [
            'id', 'user', 'type', 'type_display', 'target', 'club', 'club_info',
            'match', 'match_info', 'friend_request', 'friend_request_info',
            'message', 'is_read', 'created_at'
        ]
        read_only_fields = ['id', 'type_display', 'match_info', 'friend_request_info', 'club_info', 'created_at']

    def get_match_info(self, obj):
        if obj.match:
            return {
                'id': obj.match.id,
                'title': obj.match.title,
                'date_time': obj.match.date_time
            }
        return None

    def get_friend_request_info(self, obj):
        if obj.friend_request:
            sender = obj.friend_request.sender
            receiver = obj.friend_request.receiver
            sender_full_name = f"{sender.first_name} {sender.last_name}".strip()
            receiver_full_name = f"{receiver.first_name} {receiver.last_name}".strip()
            return {
                'id': obj.friend_request.id,
                'sender_id': sender.id,
                'sender_username': sender.username,
                'sender_name': sender_full_name or sender.username,
                'sender_full_name': sender_full_name,
                'receiver_id': receiver.id,
                'receiver_username': receiver.username,
                'receiver_name': receiver_full_name or receiver.username,
                'receiver_full_name': receiver_full_name,
                'status': obj.friend_request.status
            }
        return None

    def get_club_info(self, obj):
        if obj.club:
            return {
                'id': obj.club.id,
                'name': obj.club.name,
                'city': obj.club.city
            }
        return None



class PostReplySerializer(serializers.ModelSerializer):
    """Post reply serializer with nested replies"""
    author_info = serializers.SerializerMethodField()
    author_name = serializers.CharField(source='author.username', read_only=True)
    author_avatar = serializers.SerializerMethodField()
    child_replies = serializers.SerializerMethodField()
    like_count = serializers.ReadOnlyField()
    is_liked = serializers.SerializerMethodField()

    class Meta:
        model = PostReply
        fields = [
            'id', 'post', 'author', 'author_name', 'author_info', 'author_avatar',
            'content', 'parent_reply', 'child_replies', 'likes', 'like_count',
            'is_liked', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'author_name', 'author_info', 'author_avatar', 'child_replies', 'like_count', 'is_liked', 'created_at', 'updated_at']

    def get_author_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.author.profile, request) if hasattr(obj.author, 'profile') else None
        return {
            'id': obj.author.id,
            'username': obj.author.username,
            'avatar': avatar_url
        }

    def get_author_avatar(self, obj):
        try:
            request = self.context.get('request')
            return get_user_avatar_url(obj.author.profile, request)
        except:
            return None

    def get_child_replies(self, obj):
        if obj.parent_reply is None:
            children = obj.child_replies.all()
            return PostReplySerializer(children, many=True, context=self.context).data
        return []

    def get_is_liked(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            return obj.likes.filter(id=request.user.id).exists()
        return False


class CommunityPostSerializer(serializers.ModelSerializer):
    """Community post serializer"""
    author_info = serializers.SerializerMethodField()
    author_name = serializers.CharField(source='author.username', read_only=True)
    category_display = serializers.CharField(source='get_category_display', read_only=True)
    group_name = serializers.CharField(source='group.name', read_only=True)
    replies = PostReplySerializer(many=True, read_only=True)
    like_count = serializers.ReadOnlyField()
    reply_count = serializers.ReadOnlyField()
    is_liked = serializers.SerializerMethodField()

    class Meta:
        model = CommunityPost
        fields = [
            'id', 'author', 'author_name', 'author_info', 'title', 'content',
            'category', 'category_display', 'city', 'group', 'group_name',
            'likes', 'like_count', 'reply_count', 'is_liked', 'replies',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'author_name', 'author_info', 'category_display', 'group_name', 'like_count', 'reply_count', 'is_liked', 'created_at', 'updated_at']

    def get_author_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.author.profile, request) if hasattr(obj.author, 'profile') else None
        return {
            'id': obj.author.id,
            'username': obj.author.username,
            'avatar': avatar_url
        }

    def get_is_liked(self, obj):
        request = self.context.get('request')
        if request and request.user.is_authenticated:
            return obj.likes.filter(id=request.user.id).exists()
        return False


class CommunityGroupSerializer(serializers.ModelSerializer):
    """Community group serializer"""
    creator_info = serializers.SerializerMethodField()
    creator_name = serializers.CharField(source='creator.username', read_only=True)
    club_name = serializers.CharField(source='club.name', read_only=True)
    member_count = serializers.SerializerMethodField()

    class Meta:
        model = CommunityGroup
        fields = [
            'id', 'name', 'description', 'theme', 'city', 'club', 'club_name',
            'creator', 'creator_name', 'creator_info', 'members', 'member_count',
            'is_public', 'created_at'
        ]
        read_only_fields = ['id', 'creator_name', 'creator_info', 'club_name', 'member_count', 'created_at']

    def get_creator_info(self, obj):
        return {
            'id': obj.creator.id,
            'username': obj.creator.username
        }

    def get_member_count(self, obj):
        return obj.members.count()


class FriendRequestSerializer(serializers.ModelSerializer):
    """Friend request serializer"""
    sender_info = serializers.SerializerMethodField()
    receiver_info = serializers.SerializerMethodField()
    sender_name = serializers.SerializerMethodField()
    receiver_name = serializers.SerializerMethodField()
    sender_profile = serializers.SerializerMethodField()
    receiver_profile = serializers.SerializerMethodField()

    class Meta:
        model = FriendRequest
        fields = [
            'id', 'sender', 'sender_name', 'sender_info', 'sender_profile',
            'receiver', 'receiver_name', 'receiver_info', 'receiver_profile',
            'status', 'message', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'sender_name', 'sender_info', 'sender_profile', 'receiver_name', 'receiver_info', 'receiver_profile', 'created_at', 'updated_at']

    def get_sender_name(self, obj):
        full_name = f"{obj.sender.first_name} {obj.sender.last_name}".strip()
        return full_name if full_name else obj.sender.username

    def get_receiver_name(self, obj):
        full_name = f"{obj.receiver.first_name} {obj.receiver.last_name}".strip()
        return full_name if full_name else obj.receiver.username

    def get_sender_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.sender.profile, request) if hasattr(obj.sender, 'profile') else None
        full_name = f"{obj.sender.first_name} {obj.sender.last_name}".strip()
        return {
            'id': obj.sender.id,
            'username': obj.sender.username,
            'first_name': obj.sender.first_name,
            'last_name': obj.sender.last_name,
            'full_name': full_name if full_name else obj.sender.username,
            'avatar': avatar_url
        }

    def get_receiver_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.receiver.profile, request) if hasattr(obj.receiver, 'profile') else None
        full_name = f"{obj.receiver.first_name} {obj.receiver.last_name}".strip()
        return {
            'id': obj.receiver.id,
            'username': obj.receiver.username,
            'first_name': obj.receiver.first_name,
            'last_name': obj.receiver.last_name,
            'full_name': full_name if full_name else obj.receiver.username,
            'avatar': avatar_url
        }

    def get_sender_profile(self, obj):
        try:
            profile = obj.sender.profile
            request = self.context.get('request')
            return {
                'skill_level': profile.skill_level,
                'evaluation_type': profile.evaluation_type,
                'avatar': get_user_avatar_url(profile, request)
            }
        except:
            return None

    def get_receiver_profile(self, obj):
        try:
            profile = obj.receiver.profile
            request = self.context.get('request')
            return {
                'skill_level': profile.skill_level,
                'evaluation_type': profile.evaluation_type,
                'avatar': get_user_avatar_url(profile, request)
            }
        except:
            return None


class FriendshipSerializer(serializers.ModelSerializer):
    """Friendship serializer"""
    friend = serializers.SerializerMethodField()

    class Meta:
        model = Friendship
        fields = ['id', 'user1', 'user2', 'friend', 'created_at']
        read_only_fields = ['id', 'friend', 'created_at']

    def get_friend(self, obj):
        request = self.context.get('request')
        if request and request.user:
            friend = obj.user2 if obj.user1 == request.user else obj.user1
            avatar_url = get_user_avatar_url(friend.profile, request) if hasattr(friend, 'profile') else None
            full_name = f"{friend.first_name} {friend.last_name}".strip()
            return {
                'id': friend.id,
                'username': friend.username,
                'first_name': friend.first_name,
                'last_name': friend.last_name,
                'full_name': full_name if full_name else friend.username,
                'email': friend.email,
                'skill_level': friend.profile.skill_level if hasattr(friend, 'profile') else None,
                'evaluation_type': friend.profile.evaluation_type if hasattr(friend, 'profile') else 'new',
                'avatar': avatar_url
            }
        return None


class PrivateMessageSerializer(serializers.ModelSerializer):
    """Private message serializer"""
    sender_info = serializers.SerializerMethodField()
    receiver_info = serializers.SerializerMethodField()
    sender_name = serializers.CharField(source='sender.username', read_only=True)
    receiver_name = serializers.CharField(source='receiver.username', read_only=True)

    class Meta:
        model = PrivateMessage
        fields = [
            'id', 'sender', 'sender_name', 'sender_info', 'receiver',
            'receiver_name', 'receiver_info', 'content', 'is_read', 'created_at'
        ]
        read_only_fields = ['id', 'sender_name', 'sender_info', 'receiver_name', 'receiver_info', 'created_at']

    def get_sender_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.sender.profile, request) if hasattr(obj.sender, 'profile') else None
        return {
            'id': obj.sender.id,
            'username': obj.sender.username,
            'avatar': avatar_url
        }

    def get_receiver_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.receiver.profile, request) if hasattr(obj.receiver, 'profile') else None
        return {
            'id': obj.receiver.id,
            'username': obj.receiver.username,
            'avatar': avatar_url
        }


class BlockedUserSerializer(serializers.ModelSerializer):
    """Blocked user serializer"""
    blocker_info = serializers.SerializerMethodField()
    blocked_info = serializers.SerializerMethodField()

    class Meta:
        model = BlockedUser
        fields = [
            'id', 'blocker', 'blocker_info', 'blocked', 'blocked_info',
            'reason', 'created_at'
        ]
        read_only_fields = ['id', 'blocker_info', 'blocked_info', 'created_at']

    def get_blocker_info(self, obj):
        return {
            'id': obj.blocker.id,
            'username': obj.blocker.username
        }

    def get_blocked_info(self, obj):
        request = self.context.get('request')
        avatar_url = get_user_avatar_url(obj.blocked.profile, request) if hasattr(obj.blocked, 'profile') else None
        return {
            'id': obj.blocked.id,
            'username': obj.blocked.username,
            'avatar': avatar_url
        }


class SavedClubSerializer(serializers.ModelSerializer):
    """Saved/favorite club serializer"""
    club_details = ClubSerializer(source='club', read_only=True)

    class Meta:
        model = SavedClub
        fields = ['id', 'user', 'club', 'club_details', 'created_at']
        read_only_fields = ['id', 'user', 'club_details', 'created_at']


# Authentication Serializers
class RegisterSerializer(serializers.ModelSerializer):
    """Registration serializer"""
    password = serializers.CharField(write_only=True, required=True, validators=[validate_password])
    password2 = serializers.CharField(write_only=True, required=True)
    email = serializers.EmailField(required=True)
    full_name = serializers.CharField(required=False)

    class Meta:
        model = User
        fields = ['username', 'password', 'password2', 'email', 'first_name', 'last_name', 'full_name', 'is_staff', 'is_active']

    def validate(self, attrs):
        if attrs['password'] != attrs['password2']:
            raise serializers.ValidationError({"password": "Les mots de passe ne correspondent pas."})

        if User.objects.filter(email=attrs['email']).exists():
            raise serializers.ValidationError({"email": "Un compte existe déjà avec cette adresse e-mail."})

        return attrs

    def create(self, validated_data):
        validated_data.pop('password2')
        full_name = validated_data.pop('full_name', '')

        user = User.objects.create_user(
            username=validated_data['username'],
            email=validated_data['email'],
            password=validated_data['password'],
            first_name=validated_data.get('first_name', ''),
            last_name=validated_data.get('last_name', ''),
            is_staff=validated_data.get('is_staff', False),
            is_active=False
        )

        # Update profile with full name
        if full_name and hasattr(user, 'profile'):
            user.profile.full_name = full_name
            user.profile.save()

        return user


class LoginSerializer(serializers.Serializer):
    """Login serializer"""
    email = serializers.CharField(required=False, allow_blank=True)
    username = serializers.CharField(required=False, allow_blank=True)
    password = serializers.CharField(required=True, write_only=True)

    def validate(self, attrs):
        email = attrs.get('email')
        username = attrs.get('username')

        if not email and not username:
            raise serializers.ValidationError("Veuillez indiquer votre adresse e-mail ou votre nom d'utilisateur.")

        return attrs


class ProfileSetupSerializer(serializers.ModelSerializer):
    """Profile setup after registration"""
    class Meta:
        model = Profile
        fields = ['avatar', 'location', 'bio', 'skill_level', 'evaluation_type', 'right_handed', 'is_completed']


class ProfileUpdateSerializer(serializers.ModelSerializer):
    """Profile update serializer"""
    user_first_name = serializers.CharField(source='user.first_name', required=False)
    user_last_name = serializers.CharField(source='user.last_name', required=False)
    user_email = serializers.EmailField(source='user.email', required=False)

    class Meta:
        model = Profile
        fields = [
            'phone_number', 'full_name', 'avatar', 'external_avatar_url', 'bio', 'location',
            'skill_level', 'evaluation_type', 'user_first_name', 'user_last_name', 'user_email',
            'right_handed', 'is_completed'
        ]

    def update(self, instance, validated_data):
        user_data = validated_data.pop('user', {})

        for attr, value in user_data.items():
            setattr(instance.user, attr, value)
        instance.user.save()

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        return instance


# Nested serializers for detailed responses
class UserDetailSerializer(serializers.ModelSerializer):
    """Detailed user serializer with profile and stats"""
    profile = ProfileSerializer(read_only=True)
    stats = PlayerStatsSerializer(read_only=True)

    class Meta:
        model = User
        fields = ['id', 'username', 'email', 'first_name', 'last_name', 'date_joined', 'is_active', 'is_staff', 'is_superuser', 'profile', 'stats']
        read_only_fields = ['id', 'date_joined']


class MatchDetailSerializer(MatchSerializer):
    """Detailed match serializer with all relations"""
    messages = MatchMessageSerializer(many=True, read_only=True)
    court_ratings = CourtRatingSerializer(many=True, read_only=True)

    class Meta(MatchSerializer.Meta):
        fields = MatchSerializer.Meta.fields + ['messages', 'court_ratings']