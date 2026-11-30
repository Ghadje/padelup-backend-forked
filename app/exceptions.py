import logging
import re
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.db import IntegrityError
from django.http import Http404
from django.utils.encoding import force_str
from django.utils.translation import gettext as _
from rest_framework import exceptions as drf_exceptions
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FileUploadParser
from rest_framework.views import exception_handler
from rest_framework.response import Response
from rest_framework import status

logger = logging.getLogger(__name__)

NOT_FOUND_MESSAGE = "Cet élément est introuvable ou a été supprimé."
SESSION_EXPIRED_MESSAGE = "Votre session a expiré. Veuillez vous reconnecter."
PERMISSION_DENIED_MESSAGE = "Vous n'avez pas l'autorisation d'effectuer cette action."
THROTTLED_MESSAGE = "Trop de tentatives. Veuillez patienter quelques instants avant de réessayer."
GENERIC_ERROR_MESSAGE = "Une erreur est survenue. Veuillez réessayer."
VALIDATION_ERROR_MESSAGE = "Certaines informations sont incorrectes. Veuillez vérifier votre saisie."
SERVER_ERROR_MESSAGE = "Une erreur est survenue de notre côté. Veuillez réessayer plus tard."

# Texts raised by DRF's own TokenAuthentication (msgids, translated at request time).
DRF_TOKEN_AUTH_MSGIDS = (
    'Invalid token header. No credentials provided.',
    'Invalid token header. Token string should not contain spaces.',
    'Invalid token header. Token string should not contain invalid characters.',
    'Invalid token.',
    'User inactive or deleted.',
)

UNIQUE_CONSTRAINT_PATTERNS = [
    (r'court.*date.*start_time', "Ce terrain est déjà réservé pour la date et l'heure sélectionnées."),
    # The rating patterns must come before the generic 'match.*user' one,
    # which would also match "match, rater, rated_user".
    (r'match.*rater.*rated_user', "Vous avez déjà évalué ce joueur pour ce match."),
    (r'court.*match.*rater', "Vous avez déjà évalué ce terrain pour ce match."),
    (r'match.*user', "Vous avez déjà rejoint ce match."),
    (r'sender.*receiver', "Une demande d'ami a déjà été envoyée à cet utilisateur."),
    (r'user1.*user2', "Vous êtes déjà amis avec cet utilisateur."),
    (r'blocker.*blocked', "Cet utilisateur est déjà bloqué."),
    (r'user.*club', "Ce club est déjà dans vos favoris."),
]

def humanize_error_message(msg):
    """Transform raw DRF / Django / Database error strings into clean French messages."""
    if not isinstance(msg, str):
        msg = str(msg)

    msg_lower = msg.lower()

    for pattern, clean_msg in UNIQUE_CONSTRAINT_PATTERNS:
        if re.search(pattern, msg_lower):
            return clean_msg

    if "doivent former un ensemble unique" in msg_lower or "must make a unique set" in msg_lower:
        return "Cet élément existe déjà."

    if "this field is required" in msg_lower or "ce champ est obligatoire" in msg_lower:
        return "Veuillez remplir tous les champs obligatoires."

    if "invalid pk" in msg_lower or "clé primaire non valide" in msg_lower or "does not exist" in msg_lower:
        return NOT_FOUND_MESSAGE

    return msg

def extract_first_error(data):
    """Recursively extract and humanize the first error message from DRF error structures."""
    if isinstance(data, str):
        return humanize_error_message(data)
    elif isinstance(data, list):
        if len(data) > 0:
            return extract_first_error(data[0])
        return VALIDATION_ERROR_MESSAGE
    elif isinstance(data, dict):
        for key in ['detail', 'error', 'message', 'non_field_errors']:
            if key in data and data[key]:
                return extract_first_error(data[key])
        for key, val in data.items():
            if val:
                return extract_first_error(val)
    return VALIDATION_ERROR_MESSAGE

def _matches_default_detail(detail, exc):
    """True when `detail` is the exception's stock DRF text ({placeholders} may hold any value)."""
    pattern = re.sub(r'\\\{\w+\\\}', '.*', re.escape(force_str(exc.default_detail)))
    return re.fullmatch(pattern, detail, flags=re.DOTALL) is not None

def builtin_error_message(exc):
    """
    Return a friendly French message when `exc` still carries DRF's or Django's stock
    wording (e.g. "Non trouvé.", "Token non valide.", "Requête ralentie."), else None.
    Custom messages raised by our own views are left untouched (None).
    """
    if isinstance(exc, Http404):
        # Django's texts, e.g. get_object_or_404's "No Match matches the given query."
        if not exc.args or re.fullmatch(r'No .+ matches the given query\.', force_str(exc.args[0])):
            return NOT_FOUND_MESSAGE
        return None
    if isinstance(exc, DjangoPermissionDenied):
        return PERMISSION_DENIED_MESSAGE if not exc.args else None
    if not isinstance(exc, drf_exceptions.APIException) or isinstance(exc.detail, (list, dict)):
        return None

    detail = force_str(exc.detail)

    if isinstance(exc, (drf_exceptions.NotAuthenticated, drf_exceptions.AuthenticationFailed)):
        if _matches_default_detail(detail, exc) or detail in {_(msgid) for msgid in DRF_TOKEN_AUTH_MSGIDS}:
            return SESSION_EXPIRED_MESSAGE
    elif isinstance(exc, drf_exceptions.NotFound):
        if _matches_default_detail(detail, exc) or detail == force_str(PageNumberPagination.invalid_page_message):
            return NOT_FOUND_MESSAGE
    elif isinstance(exc, drf_exceptions.PermissionDenied):
        # "CSRF Failed: ..." comes from DRF's SessionAuthentication.
        if _matches_default_detail(detail, exc) or detail.startswith('CSRF Failed'):
            return PERMISSION_DENIED_MESSAGE
    elif isinstance(exc, drf_exceptions.Throttled):
        # DRF appends the wait time ("... Disponible à nouveau dans 5 secondes.").
        if detail.startswith(force_str(exc.default_detail)):
            return THROTTLED_MESSAGE
    elif isinstance(exc, drf_exceptions.ParseError):
        # DRF's parsers raise e.g. "JSON parse error - <raw exception>".
        file_upload_errors = {force_str(msg) for msg in FileUploadParser.errors.values()}
        if _matches_default_detail(detail, exc) or 'parse error' in detail.lower() or detail in file_upload_errors:
            return GENERIC_ERROR_MESSAGE
    elif isinstance(exc, (drf_exceptions.MethodNotAllowed, drf_exceptions.UnsupportedMediaType,
                          drf_exceptions.NotAcceptable)):
        if _matches_default_detail(detail, exc):
            return GENERIC_ERROR_MESSAGE

    return None

def custom_exception_handler(exc, context):
    """
    Custom exception handler to catch database/server/validation errors
    and return humanized French messages to the client.
    """
    response = exception_handler(exc, context)

    if response is not None:
        friendly_message = builtin_error_message(exc)
        if friendly_message is not None:
            response.data = {'error': friendly_message, 'detail': friendly_message}
        elif response.status_code == 400:
            clean_message = extract_first_error(response.data)
            response.data = {'error': clean_message, 'detail': clean_message}
    else:
        if isinstance(exc, IntegrityError):
            logger.warning(f"Database IntegrityError: {exc}")
            clean_message = humanize_error_message(str(exc))
            if clean_message == str(exc):
                clean_message = "Impossible d'effectuer cette action : un élément identique existe déjà."
            return Response(
                {'error': clean_message, 'detail': clean_message},
                status=status.HTTP_400_BAD_REQUEST
            )

        logger.error(f"Unhandled server error: {exc}", exc_info=True)
        return Response(
            {'error': SERVER_ERROR_MESSAGE, 'detail': SERVER_ERROR_MESSAGE},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    return response
