from django.urls import path

from bank_statement import views

app_name = "bank-statements"

urlpatterns = [
    path("", views.statement_list, name="list"),
    path("upload/", views.upload, name="upload"),
    path("<uuid:statement_id>/", views.detail, name="detail"),
    path("<uuid:statement_id>/source/", views.source, name="source"),
]
