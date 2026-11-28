from django.urls import path

from . import views

urlpatterns = [
    path("", views.tenant_list, name="tenant_list"),
    path("add/", views.tenant_onboard, name="tenant_add"),
    path("onboarded/", views.tenant_onboard_done, name="tenant_onboard_done"),
    path("<int:pk>/edit/", views.TenantUpdateView.as_view(), name="tenant_edit"),
    path("<int:pk>/checkout/", views.tenant_checkout, name="tenant_checkout"),
    path(
        "<int:pk>/checkout/confirm/",
        views.tenant_checkout_confirm,
        name="tenant_checkout_confirm",
    ),
    path("<int:pk>/delete/", views.tenant_delete, name="tenant_delete"),
    path("<int:pk>/assign/", views.tenant_onboard, name="tenant_assign_room"),
]
