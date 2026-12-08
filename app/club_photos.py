"""Photos des clubs envoyées par les joueurs PadelUp.

Un joueur ajoute une photo d'un club depuis sa fiche dans l'app. L'image est hébergée comme les avatars
(Freeimage.host) et reste « à vérifier » : seul son auteur la voit, jusqu'à ce qu'un admin la valide dans l'admin
Django (Photos de clubs). Une photo validée est vue de tous ; signalée par 3 joueurs, elle est retirée en attendant
une nouvelle vérification.

Club visé (« ref ») : le même identifiant que « Comment réserver ici ? » (voir booking_info.py), plus
« playtomic/<id> » pour les clubs trouvés sur Playtomic.
"""
import re

from django.db import transaction
from django.db.models import F, Q
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from .booking_info import REF_RE

PLAYTOMIC_REF_RE = re.compile(r'playtomic/[A-Za-z0-9_-]{1,200}')
MAX_BYTES = 8 * 1024 * 1024
HIDE_AFTER_REPORTS = 3
MAX_PER_CLUB = 6


def ref_of(value):
    ref = str(value or '').strip()
    return ref if REF_RE.fullmatch(ref) or PLAYTOMIC_REF_RE.fullmatch(ref) else None


def _json(photo, user=None):
    return {
        'id': photo.id,
        'url': photo.url,
        'mine': bool(user and user.is_authenticated and photo.user_id == user.id),
        'pending': photo.status == 'pending',
    }


def photos_for(ref, user=None):
    from .models import ClubPhoto
    q = Q(status='approved')
    if user is not None and user.is_authenticated:
        q |= Q(user=user, status='pending')
    return [_json(p, user) for p in ClubPhoto.objects.filter(q, club_ref=ref)[:MAX_PER_CLUB]]


class ClubPhotoThrottle(UserRateThrottle):
    scope = 'club_photos'
    rate = '10/day'

    def allow_request(self, request, view):
        if request.method in ('GET', 'HEAD', 'OPTIONS'):
            return True
        return super().allow_request(request, view)


class ClubPhotosView(APIView):
    """GET ?ref= : photos validées du club (et les miennes en attente). POST multipart {ref, name, photo} : j'ajoute
    une photo, à vérifier."""
    throttle_classes = [ClubPhotoThrottle]

    def get_permissions(self):
        return [AllowAny()] if self.request.method == 'GET' else [IsAuthenticated()]

    def get(self, request):
        ref = ref_of(request.query_params.get('ref'))
        if not ref:
            return Response({'error': 'Club inconnu.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response({'ref': ref, 'photos': photos_for(ref, request.user)})

    def post(self, request):
        from .models import ClubPhoto
        from .views import _upload_image_to_freeimage
        ref = ref_of(request.data.get('ref'))
        if not ref:
            return Response({'error': 'Club inconnu.'}, status=status.HTTP_400_BAD_REQUEST)
        f = request.FILES.get('photo')
        if f is None:
            return Response({'error': 'Ajoute une photo.'}, status=status.HTTP_400_BAD_REQUEST)
        if f.size > MAX_BYTES or not str(getattr(f, 'content_type', '') or 'image/').startswith('image/'):
            return Response({'error': 'Cette image ne peut pas être envoyée (8 Mo au plus).'},
                            status=status.HTTP_400_BAD_REQUEST)
        if ClubPhoto.objects.filter(club_ref=ref, user=request.user, status='pending').count() >= 3:
            return Response({'error': 'Tes photos de ce club sont en cours de vérification.'},
                            status=status.HTTP_400_BAD_REQUEST)
        url = _upload_image_to_freeimage(f)
        if not url:
            return Response({'error': 'L\'envoi de la photo a échoué. Réessaie dans un moment.'},
                            status=status.HTTP_502_BAD_GATEWAY)
        name = str(request.data.get('name') or '')[:200]
        ClubPhoto.objects.create(club_ref=ref, club_name=name, user=request.user, url=url)
        return Response({'ref': ref, 'photos': photos_for(ref, request.user)}, status=status.HTTP_201_CREATED)


class ClubPhotosBulkView(APIView):
    """GET ?refs=a,b,c (100 au plus) : la première photo validée de chaque club qui en a une."""
    permission_classes = [AllowAny]

    def get(self, request):
        from .models import ClubPhoto
        refs = [r for r in (ref_of(x) for x in str(request.query_params.get('refs') or '').split(',')[:100]) if r]
        out = {}
        for p in ClubPhoto.objects.filter(club_ref__in=refs, status='approved').order_by('club_ref', '-created_at'):
            out.setdefault(p.club_ref, p.url)
        return Response({'photos': out})


class ClubPhotoReportView(APIView):
    """POST : je signale une photo (contenu inapproprié, pas le club…). Retirée après 3 signalements."""
    permission_classes = [IsAuthenticated]

    def post(self, request, photo_id):
        from .models import ClubPhoto, ClubPhotoReport
        with transaction.atomic():
            photo = ClubPhoto.objects.select_for_update().filter(id=photo_id).first()
            if photo is None:
                return Response({'error': 'Photo introuvable.'}, status=status.HTTP_404_NOT_FOUND)
            if photo.user_id == request.user.id:
                photo.delete()
                return Response({'deleted': True})
            _, created = ClubPhotoReport.objects.get_or_create(photo=photo, user=request.user)
            if created:
                ClubPhoto.objects.filter(id=photo.id).update(reports=F('reports') + 1)
                photo.refresh_from_db()
                if photo.reports >= HIDE_AFTER_REPORTS and photo.status == 'approved':
                    photo.status = 'pending'
                    photo.save(update_fields=['status'])
        return Response({'reported': True})
