from django.urls import path

from .views import CompatGamesView, CompatReportView

# RetroFold: players' compatibility reports (how a game runs, on which iPhone).
urlpatterns = [
    path('retrofold/compat/report/', CompatReportView.as_view(), name='retrofold_compat_report'),
    path('retrofold/compat/games/', CompatGamesView.as_view(), name='retrofold_compat_games'),
]
