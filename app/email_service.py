import html

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone
from django.utils.html import strip_tags


def send_booking_confirmation(user, booking):
    """Send booking confirmation email in French"""
    court_name = booking.court.name
    club_name = booking.court.club.name

    months = {
        1: 'janvier', 2: 'février', 3: 'mars', 4: 'avril', 5: 'mai', 6: 'juin',
        7: 'juillet', 8: 'août', 9: 'septembre', 10: 'octobre', 11: 'novembre', 12: 'décembre'
    }
    days = {
        0: 'lundi', 1: 'mardi', 2: 'mercredi', 3: 'jeudi', 4: 'vendredi', 5: 'samedi', 6: 'dimanche'
    }

    date_obj = booking.date
    day_name = days[date_obj.weekday()]
    month_name = months[date_obj.month]
    date_str = f"{day_name} {date_obj.day} {month_name} {date_obj.year}"

    start_time = booking.start_time.strftime('%H:%M')
    end_time = booking.end_time.strftime('%H:%M')

    subject = f'Réservation confirmée - {club_name}'
    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Confirmation de réservation</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Votre réservation de terrain a été confirmée !</p>
            <div style="background: #f0fdf4; border: 1px solid #10B981; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 12px; color: #094A73;">{club_name}</h3>
                <p style="margin: 4px 0;"><strong>Terrain :</strong> {court_name}</p>
                <p style="margin: 4px 0;"><strong>Date :</strong> {date_str}</p>
                <p style="margin: 4px 0;"><strong>Heure :</strong> {start_time} - {end_time}</p>
                <p style="margin: 4px 0;"><strong>Durée :</strong> {booking.duration} min</p>
                <p style="margin: 4px 0;"><strong>Total :</strong> {booking.total_amount} {booking.currency}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">À bientôt sur les terrains !</p>
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """

    return _send_email(user.email, subject, html_content, kind='booking_confirmation', user=user)


def send_booking_confirmation_fr(user, booking):
    """Send booking confirmation email in French"""
    court_name = booking.court.name
    club_name = booking.court.club.name
    
    months = {
        1: 'janvier', 2: 'février', 3: 'mars', 4: 'avril', 5: 'mai', 6: 'juin',
        7: 'juillet', 8: 'août', 9: 'septembre', 10: 'octobre', 11: 'novembre', 12: 'décembre'
    }
    days = {
        0: 'lundi', 1: 'mardi', 2: 'mercredi', 3: 'jeudi', 4: 'vendredi', 5: 'samedi', 6: 'dimanche'
    }
    
    date_obj = booking.date
    day_name = days[date_obj.weekday()]
    month_name = months[date_obj.month]
    date_str = f"{day_name} {date_obj.day} {month_name} {date_obj.year}"
    
    start_time = booking.start_time.strftime('%H:%M')
    end_time = booking.end_time.strftime('%H:%M')

    subject = f'Réservation confirmée - {club_name}'
    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Confirmation de réservation</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Votre réservation de terrain a été confirmée !</p>
            <div style="background: #f0fdf4; border: 1px solid #10B981; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 12px; color: #094A73;">{club_name}</h3>
                <p style="margin: 4px 0;"><strong>Terrain :</strong> {court_name}</p>
                <p style="margin: 4px 0;"><strong>Date :</strong> {date_str}</p>
                <p style="margin: 4px 0;"><strong>Heure :</strong> {start_time} - {end_time}</p>
                <p style="margin: 4px 0;"><strong>Durée :</strong> {booking.duration} min</p>
                <p style="margin: 4px 0;"><strong>Total :</strong> {booking.total_amount} {booking.currency}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">À bientôt sur les terrains !</p>
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """

    return _send_email(user.email, subject, html_content, kind='booking_confirmation', user=user)


def _format_match_details(match):
    """Helper to extract and format match details in French"""
    months = {
        1: 'janvier', 2: 'février', 3: 'mars', 4: 'avril', 5: 'mai', 6: 'juin',
        7: 'juillet', 8: 'août', 9: 'septembre', 10: 'octobre', 11: 'novembre', 12: 'décembre'
    }
    days = {
        0: 'lundi', 1: 'mardi', 2: 'mercredi', 3: 'jeudi', 4: 'vendredi', 5: 'samedi', 6: 'dimanche'
    }

    if hasattr(match, 'date') and match.date:
        date_obj = match.date
    elif hasattr(match, 'date_time') and match.date_time:
        local_dt = timezone.localtime(match.date_time) if timezone.is_aware(match.date_time) else match.date_time
        date_obj = local_dt.date()
    else:
        date_obj = None

    if date_obj:
        day_name = days[date_obj.weekday()]
        month_name = months[date_obj.month]
        date_str = f"{day_name} {date_obj.day} {month_name} {date_obj.year}"
    else:
        date_str = ''

    if hasattr(match, 'time') and match.time:
        time_str = match.time.strftime('%H:%M')
    elif hasattr(match, 'date_time') and match.date_time:
        local_dt = timezone.localtime(match.date_time) if timezone.is_aware(match.date_time) else match.date_time
        time_str = local_dt.strftime('%H:%M')
    else:
        time_str = ''

    club_name = match.club.name if hasattr(match, 'club') and match.club else 'Club de Padel'
    club_city = match.club.city if hasattr(match, 'club') and match.club and hasattr(match.club, 'city') else ''
    court_name = match.court.name if hasattr(match, 'court') and match.court else ''
    match_type = match.get_match_type_display() if hasattr(match, 'get_match_type_display') else str(getattr(match, 'match_type', 'casual')).capitalize()

    # Calculate participant count
    if hasattr(match, 'get_accepted_participants_count'):
        players_count = match.get_accepted_participants_count()
    elif hasattr(match, 'participants'):
        players_count = match.participants.filter(status='confirmed').count() + 1
    else:
        players_count = 1

    return {
        'date_str': date_str,
        'time_str': time_str,
        'club_name': club_name,
        'club_city': club_city,
        'court_name': court_name,
        'match_type': match_type,
        'players_count': players_count,
        'max_players': getattr(match, 'max_players', 4),
        'duration': getattr(match, 'duration', 60),
        'share_code': getattr(match, 'share_code', ''),
        'organizer_name': match.organizer.username if hasattr(match, 'organizer') and match.organizer else '',
    }


def send_match_creation_confirmation(user, match):
    """Send match creation confirmation email to the organizer in French"""
    info = _format_match_details(match)
    subject = f'Match créé - {match.title}'

    share_code_html = ""
    if info['share_code']:
        share_code_html = f"<p style='margin: 4px 0;'><strong>Code de partage :</strong> <span style='background: #e2e8f0; padding: 2px 6px; border-radius: 4px; font-weight: bold;'>{info['share_code']}</span></p>"

    court_html = f"<p style='margin: 4px 0;'><strong>Terrain :</strong> {info['court_name']}</p>" if info['court_name'] else ""

    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Votre match a été créé avec succès ! 🎾</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Votre match est maintenant en ligne et prêt à accueillir des joueurs.</p>
            <div style="background: #f0fdf4; border: 1px solid #10B981; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 12px; color: #094A73;">{match.title}</h3>
                <p style="margin: 4px 0;"><strong>Club :</strong> {info['club_name']}{f" ({info['club_city']})" if info['club_city'] else ''}</p>
                {court_html}
                <p style="margin: 4px 0;"><strong>Type :</strong> {info['match_type']}</p>
                <p style="margin: 4px 0;"><strong>Date :</strong> {info['date_str']}</p>
                <p style="margin: 4px 0;"><strong>Heure :</strong> {info['time_str']} ({info['duration']} min)</p>
                <p style="margin: 4px 0;"><strong>Joueurs :</strong> {info['players_count']}/{info['max_players']}</p>
                {share_code_html}
            </div>
            <p style="color: #6b7280; font-size: 14px;">Vous recevrez une notification par email dès qu'un joueur rejoindra votre match.</p>
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """

    return _send_email(user.email, subject, html_content, kind='match_created', user=user)


def send_match_join_confirmation(user, match):
    """Send match join confirmation email to the joining player in French"""
    info = _format_match_details(match)
    subject = f'Match rejoint - {match.title}'

    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Confirmation du match</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Vous avez rejoint un match avec succès !</p>
            <div style="background: #eff6ff; border: 1px solid #3b82f6; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 12px; color: #094A73;">{match.title}</h3>
                <p style="margin: 4px 0;"><strong>Club :</strong> {info['club_name']}{f" ({info['club_city']})" if info['club_city'] else ''}</p>
                <p style="margin: 4px 0;"><strong>Type :</strong> {info['match_type']}</p>
                <p style="margin: 4px 0;"><strong>Date :</strong> {info['date_str']}</p>
                <p style="margin: 4px 0;"><strong>Heure :</strong> {info['time_str']}</p>
                <p style="margin: 4px 0;"><strong>Organisateur :</strong> {info['organizer_name']}</p>
                <p style="margin: 4px 0;"><strong>Joueurs :</strong> {info['players_count']}/{info['max_players']}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">Bonne chance et bon match !</p>
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """

    return _send_email(user.email, subject, html_content, kind='match_joined', user=user)


def send_player_joined_organizer_email(organizer, player, match):
    """Send notification email to match organizer when a player joins"""
    info = _format_match_details(match)
    player_name = player.first_name or player.username
    subject = f'Nouveau joueur - {player_name} a rejoint votre match'

    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Un nouveau joueur a rejoint votre match ! 🎾</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{organizer.first_name or organizer.username}</strong>,</p>
            <p><strong>{player_name}</strong> (@{player.username}) vient de rejoindre votre match <strong>"{match.title}"</strong>.</p>
            <div style="background: #eff6ff; border: 1px solid #3b82f6; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 12px; color: #094A73;">{match.title}</h3>
                <p style="margin: 4px 0;"><strong>Club :</strong> {info['club_name']}{f" ({info['club_city']})" if info['club_city'] else ''}</p>
                <p style="margin: 4px 0;"><strong>Date :</strong> {info['date_str']}</p>
                <p style="margin: 4px 0;"><strong>Heure :</strong> {info['time_str']}</p>
                <p style="margin: 4px 0;"><strong>Places occupées :</strong> {info['players_count']}/{info['max_players']}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">Vous pouvez discuter avec les participants directement dans le chat du match sur l'application.</p>
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """

    return _send_email(organizer.email, subject, html_content, kind='player_joined', user=organizer)


def send_player_kicked_email(player, match, organizer=None):
    """Send notification email to a player who has been removed from a match"""
    info = _format_match_details(match)
    organizer_text = f" par l'organisateur ({organizer.username})" if organizer else ""
    subject = f'Information - Retrait du match {match.title}'

    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Information concernant votre match</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{player.first_name or player.username}</strong>,</p>
            <p>Vous avez été retiré du match <strong>"{match.title}"</strong>{organizer_text}.</p>
            <div style="background: #fef2f2; border: 1px solid #ef4444; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 12px; color: #991b1b;">{match.title}</h3>
                <p style="margin: 4px 0;"><strong>Club :</strong> {info['club_name']}{f" ({info['club_city']})" if info['club_city'] else ''}</p>
                <p style="margin: 4px 0;"><strong>Date :</strong> {info['date_str']}</p>
                <p style="margin: 4px 0;"><strong>Heure :</strong> {info['time_str']}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">Vous pouvez explorer et rejoindre d'autres matchs disponibles dans l'application à tout moment.</p>
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """

    return _send_email(player.email, subject, html_content, kind='player_removed', user=player)


def send_match_cancelled_email(user, match):
    """Send notification email to participant when a match is cancelled"""
    info = _format_match_details(match)
    subject = f'Match annulé - {match.title}'

    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Annulation de match</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Le match <strong>"{match.title}"</strong> auquel vous participiez a été annulé par l'organisateur.</p>
            <div style="background: #fef2f2; border: 1px solid #ef4444; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 12px; color: #991b1b;">{match.title}</h3>
                <p style="margin: 4px 0;"><strong>Club :</strong> {info['club_name']}{f" ({info['club_city']})" if info['club_city'] else ''}</p>
                <p style="margin: 4px 0;"><strong>Date initiale :</strong> {info['date_str']}</p>
                <p style="margin: 4px 0;"><strong>Heure initiale :</strong> {info['time_str']}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">N'hésitez pas à parcourir l'application pour trouver d'autres parties disponibles.</p>
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """

    return _send_email(user.email, subject, html_content, kind='match_cancelled', user=user)


def send_welcome_email(user):
    """Send welcome email after registration"""
    subject = 'Bienvenue sur PadelUp !'
    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Bienvenue dans la communauté !</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Votre compte PadelUp a été créé avec succès ! 🎾</p>
            <div style="background: #f0fdf4; border: 1px solid #10B981; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 12px; color: #094A73;">Pour commencer</h3>
                <p style="margin: 4px 0;">✅ Complétez votre profil avec votre niveau</p>
                <p style="margin: 4px 0;">✅ Découvrez les clubs près de chez vous</p>
                <p style="margin: 4px 0;">✅ Rejoignez ou créez un match</p>
                <p style="margin: 4px 0;">✅ Ajoutez des amis et jouez ensemble</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">À bientôt sur les terrains !</p>
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """

    return _send_email(user.email, subject, html_content, kind='welcome', user=user)


def send_password_reset_email(user, code):
    """Send password reset code via email"""
    subject = 'PadelUp - Code de réinitialisation'
    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Réinitialisation du mot de passe</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Vous avez demandé la réinitialisation de votre mot de passe. Voici votre code de vérification :</p>
            <div style="background: #eff6ff; border: 1px solid #3b82f6; border-radius: 12px; padding: 24px; margin: 16px 0; text-align: center;">
                <p style="font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #094A73; margin: 0;">{code}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">Ce code est valable pendant <strong>15 minutes</strong>.</p>
            <p style="color: #6b7280; font-size: 14px;">Si vous n'avez pas demandé cette réinitialisation, ignorez cet email.</p>
        </div>
    </div>
    """

    return _send_email(user.email, subject, html_content, kind='password_reset', user=user)


def send_verification_email(user, code):
    """Send registration verification code via email"""
    subject = 'PadelUp - Code de confirmation d\'inscription'
    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Confirmation de votre inscription</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Merci de vous être inscrit sur PadelUp ! Pour valider votre inscription, veuillez saisir le code de confirmation suivant dans l'application :</p>
            <div style="background: #eff6ff; border: 1px solid #3b82f6; border-radius: 12px; padding: 24px; margin: 16px 0; text-align: center;">
                <p style="font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #094A73; margin: 0;">{code}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px;">Ce code est valable pendant <strong>24 heures</strong>.</p>
            <p style="color: #6b7280; font-size: 14px;">Si vous n'avez pas initié cette inscription, vous pouvez ignorer cet email.</p>
        </div>
    </div>
    """

    return _send_email(user.email, subject, html_content, kind='email_confirmation', user=user)


def send_match_ended_email(user, match):
    """Send match ended notification email with rating invitation"""
    if not user.email:
        return False

    club_name = match.club.name if match.club else "Club Padel"
    local_dt = timezone.localtime(match.date_time) if timezone.is_aware(match.date_time) else match.date_time
    date_str = local_dt.strftime('%d/%m/%Y à %H:%M')
    
    subject = f'PadelUp - Match terminé ({club_name})'

    # Organizer played alone: nobody to rate, they win by default.
    is_solo = not match.participants.filter(status='confirmed').exclude(user=match.organizer).exists()
    if is_solo:
        next_steps = """
            <p style="margin: 16px 0;"><strong>🏆 Victoire par défaut</strong></p>
            <p>Vous étiez le seul joueur de ce match : la victoire vous revient automatiquement. Invitez des joueurs à vos prochains matchs pour pouvoir déclarer les vainqueurs.</p>
        """
    else:
        next_steps = """
            <p style="margin: 16px 0;"><strong>⭐ Évaluez vos coéquipiers et adversaires :</strong></p>
            <p>Ouvrez l'application PadelUp dès maintenant pour noter le fair-play et le niveau de vos partenaires.</p>

            <p style="color: #6b7280; font-size: 13px; margin-top: 24px;">
                <em>Note : Vous disposez de 48 heures pour enregistrer les scores et évaluer les joueurs. Passé ce délai, le résultat par défaut sera appliqué.</em>
            </p>
        """

    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Votre match est terminé !</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            <p>Votre match de padel vient de se terminer. Nous espérons que vous avez passé un excellent moment sur le court !</p>
            
            <div style="background: #eff6ff; border: 1px solid #93c5fd; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <h3 style="margin: 0 0 8px; color: #094A73;">{match.title or 'Match de Padel'}</h3>
                <p style="margin: 4px 0;"><strong>Club :</strong> {club_name}</p>
                <p style="margin: 4px 0;"><strong>Date & Heure :</strong> {date_str}</p>
                <p style="margin: 4px 0;"><strong>Organisateur :</strong> {match.organizer.username}</p>
            </div>
{next_steps}
            <p style="color: #6b7280; font-size: 14px; margin-top: 16px;">L'équipe PadelUp</p>
        </div>
    </div>
    """
    return _send_email(user.email, subject, html_content, kind='match_ended', user=user)


def send_match_auto_resolved_email(user, match, is_organizer=False):
    """Send notification email when a match is auto-resolved after 48h"""
    if not user.email:
        return False

    club_name = match.club.name if match.club else "Club Padel"
    local_dt = timezone.localtime(match.date_time) if timezone.is_aware(match.date_time) else match.date_time
    date_str = local_dt.strftime('%d/%m/%Y')
    organizer_name = match.organizer.username

    subject = f'PadelUp - Clôture automatique du match ({club_name})'
    
    if is_organizer:
        body_text = f"""
        <p>Le délai de <strong>48 heures</strong> pour la validation des résultats du match du <strong>{date_str}</strong> est maintenant écoulé.</p>
        <p>En tant que créateur et organisateur du match, vous avez été <strong>désigné vainqueur par défaut</strong>, et vos statistiques de victoires ont été mises à jour.</p>
        <p style="color: #6b7280; font-size: 13px;">Aucune évaluation des joueurs n'a été enregistrée pour cette session.</p>
        """
    else:
        body_text = f"""
        <p>Le délai de <strong>48 heures</strong> pour la validation des résultats du match du <strong>{date_str}</strong> est maintenant écoulé.</p>
        <p>Aucune saisie n'ayant été validée, le créateur du match (<strong>{organizer_name}</strong>) a été <strong>désigné vainqueur par défaut</strong>, et aucune évaluation n'a été enregistrée pour ce match.</p>
        """

    html_content = f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">Résolution automatique (48h)</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            <p>Bonjour <strong>{user.first_name or user.username}</strong>,</p>
            {body_text}
            <div style="background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px; padding: 16px; margin: 16px 0;">
                <p style="margin: 4px 0;"><strong>Match :</strong> {match.title or 'Match de Padel'}</p>
                <p style="margin: 4px 0;"><strong>Club :</strong> {club_name}</p>
                <p style="margin: 4px 0;"><strong>Date :</strong> {date_str}</p>
            </div>
            <p style="color: #6b7280; font-size: 14px; margin-top: 16px;">À bientôt sur les terrains !<br>L'équipe PadelUp</p>
        </div>
    </div>
    """
    return _send_email(user.email, subject, html_content, kind='match_auto_resolved', user=user)


_MONTHS_FR = ['janvier', 'février', 'mars', 'avril', 'mai', 'juin', 'juillet', 'août', 'septembre',
              'octobre', 'novembre', 'décembre']
_DAYS_FR = ['lundi', 'mardi', 'mercredi', 'jeudi', 'vendredi', 'samedi', 'dimanche']


def french_date(day):
    """date → « samedi 19 décembre 2026 »."""
    return f"{_DAYS_FR[day.weekday()]} {day.day} {_MONTHS_FR[day.month - 1]} {day.year}"


def _layout(title, body_html):
    from django.utils.html import escape
    return f"""
    <div style="font-family: 'Inter', Arial, sans-serif; max-width: 600px; margin: 0 auto; background: #f8fafc; padding: 24px;">
        <div style="background: #094A73; color: white; padding: 24px; border-radius: 16px 16px 0 0; text-align: center;">
            <h1 style="margin: 0; font-size: 24px;">PadelUp</h1>
            <p style="margin: 8px 0 0; opacity: 0.9;">{escape(title)}</p>
        </div>
        <div style="background: white; padding: 24px; border-radius: 0 0 16px 16px;">
            {body_html}
            <p style="color: #6b7280; font-size: 14px;">L'équipe PadelUp</p>
        </div>
    </div>
    """


def _button(url, label):
    from django.utils.html import escape
    return (f'<p style="text-align: center; margin: 24px 0;"><a href="{escape(url)}" style="background: #094A73; '
            f'color: white; padding: 12px 24px; border-radius: 999px; text-decoration: none; font-weight: bold;">'
            f'{escape(label)}</a></p>'
            f'<p style="color: #6b7280; font-size: 12px; word-break: break-all;">Si le bouton ne fonctionne pas, '
            f'copiez ce lien dans votre navigateur : {escape(url)}</p>')


def send_booking_update_email(user, booking, kind, reason='', amount=None, previous=None):
    """Prévient le joueur qu'un club a annulé, déplacé ou remboursé sa réservation.

    kind : « cancelled », « rescheduled » ou « refunded ». previous : texte de l'ancien créneau (déplacement)."""
    from django.utils.html import escape
    club = booking.court.club
    when = f"{french_date(booking.date)}, {booking.start_time.strftime('%H:%M')} - {booking.end_time.strftime('%H:%M')}"
    details = (
        f'<div style="background: #f8fafc; border: 1px solid #e5e7eb; border-radius: 12px; padding: 16px; margin: 16px 0;">'
        f'<h3 style="margin: 0 0 12px; color: #094A73;">{escape(club.name)}</h3>'
        f'<p style="margin: 4px 0;"><strong>Terrain :</strong> {escape(booking.court.name)}</p>'
        f'<p style="margin: 4px 0;"><strong>Créneau :</strong> {escape(when)}</p>'
        + (f'<p style="margin: 4px 0;"><strong>Ancien créneau :</strong> {escape(previous)}</p>' if previous else '')
        + (f'<p style="margin: 4px 0;"><strong>Motif :</strong> {escape(reason)}</p>' if reason else '')
        + '</div>'
    )
    contact = ''
    if club.phone or club.email:
        contact = ('<p style="color: #6b7280; font-size: 14px;">Une question ? Contactez le club : '
                   + escape(' · '.join(x for x in [club.phone, club.email] if x)) + '</p>')
    name = escape(user.first_name or getattr(getattr(user, 'profile', None), 'full_name', '') or user.username)

    if kind == 'cancelled':
        subject = f'Réservation annulée - {club.name}'
        title = 'Réservation annulée par le club'
        intro = f'<p>Bonjour <strong>{name}</strong>,</p><p>Le club a annulé votre réservation.</p>'
        if amount:
            intro += (f'<p>Le club vous a remboursé <strong>{escape(amount)} {escape(booking.currency)}</strong>.</p>')
    elif kind == 'rescheduled':
        subject = f'Réservation modifiée - {club.name}'
        title = 'Réservation modifiée par le club'
        intro = f'<p>Bonjour <strong>{name}</strong>,</p><p>Le club a modifié votre réservation. Voici le nouveau créneau :</p>'
    else:
        subject = f'Remboursement - {club.name}'
        title = 'Remboursement'
        intro = (f'<p>Bonjour <strong>{name}</strong>,</p><p>Le club vous a remboursé '
                 f'<strong>{escape(amount)} {escape(booking.currency)}</strong> pour cette réservation.</p>')

    return _send_email(user.email, subject, _layout(title, intro + details + contact),
                       kind=f'booking_{kind}', user=user)


def send_club_account_invitation(user, link, clubs, complete_profile=False):
    """Invitation d'un club partenaire : lien pour choisir son mot de passe du dashboard."""
    from django.utils.html import escape
    names = ', '.join(c.name for c in clubs) or 'votre club'
    body = (
        f'<p>Bonjour <strong>{escape(user.profile.full_name or user.email)}</strong>,</p>'
        f'<p>Votre espace club PadelUp est prêt pour <strong>{escape(names)}</strong>.</p>'
        + ('<p><strong>Première étape :</strong> complétez la fiche de votre club (adresse, téléphone, horaires…). '
           'Elle sera visible des joueurs et pourra recevoir des réservations dès qu\'elle sera complète.</p>'
           if complete_profile else '')
        + '<p>Depuis cet espace, vous pouvez :</p>'
        '<ul style="color: #374151;">'
        '<li>mettre à jour les horaires, l\'adresse et les coordonnées du club ;</li>'
        '<li>ajouter vos terrains, leurs créneaux et leurs tarifs ;</li>'
        '<li>suivre, modifier, annuler et rembourser les réservations.</li>'
        '</ul>'
        f'<p>Votre identifiant est <strong>{escape(user.email)}</strong>. Choisissez votre mot de passe :</p>'
        + _button(link, 'Choisir mon mot de passe')
        + '<p style="color: #6b7280; font-size: 14px;">Ce lien est valable 3 jours. Passé ce délai, '
          'demandez-nous un nouveau lien ou utilisez « Mot de passe oublié ? » sur la page de connexion.</p>'
    )
    return _send_email(user.email, 'Votre espace club PadelUp', _layout('Votre espace club', body),
                       kind='club_invitation', user=user)


def send_dashboard_password_reset(user, link):
    """Lien de réinitialisation du mot de passe du dashboard (comptes club et admin)."""
    from django.utils.html import escape
    body = (
        f'<p>Bonjour <strong>{escape(getattr(user.profile, "full_name", "") or user.email)}</strong>,</p>'
        '<p>Vous avez demandé à changer le mot de passe de votre espace PadelUp.</p>'
        + _button(link, 'Choisir un nouveau mot de passe')
        + '<p style="color: #6b7280; font-size: 14px;">Ce lien est valable 3 jours. '
          'Si vous n\'avez rien demandé, ignorez cet e-mail : votre mot de passe ne change pas.</p>'
    )
    return _send_email(user.email, 'PadelUp - Nouveau mot de passe', _layout('Nouveau mot de passe', body),
                       kind='password_reset', user=user)


def _send_email(to_email, subject, html_content, kind='other', user=None):
    """Send an email using Django's configured mail backend, and log the attempt
    (kind and outcome, for the dashboard; see activity.record_email)."""
    from .activity import record_email

    try:
        # Version texte : sans balises, et sans les entités HTML (&amp; casserait les liens).
        text_content = html.unescape(strip_tags(html_content))
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_content,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[to_email],
        )
        msg.attach_alternative(html_content, "text/html")
        msg.send()
        print(f'Email sent to {to_email}')
        record_email(kind, True, user)
        return True
    except Exception as e:
        print(f'Failed to send email to {to_email}: {e}')
        record_email(kind, False, user, error=f'{type(e).__name__}: {e}')
        return False
