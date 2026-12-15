from django.urls import path

from accounts.views import (
    ServiceAccountAPIKeyCreateView,
    ServiceAccountAPIKeyRevokeView,
    ServiceAccountCreateView,
    ServiceAccountSubscriberPickerView,
    UserCreateView,
    UserDeleteView,
    UserListView,
    UserPasskeyRemoveView,
    UserPasskeysResetView,
    UserPickerView,
    UserUpdateView,
)

urlpatterns = [
    path("", UserListView.as_view(), name="user_list"),
    path("create/", UserCreateView.as_view(), name="user_create"),
    path("service-accounts/create/", ServiceAccountCreateView.as_view(), name="service_account_create"),
    path(
        "service-accounts/<int:pk>/subscribers/picker/",
        ServiceAccountSubscriberPickerView.as_view(),
        name="service_account_subscriber_picker",
    ),
    path("<int:pk>/api-keys/create/", ServiceAccountAPIKeyCreateView.as_view(), name="service_account_api_key_create"),
    path(
        "<int:pk>/api-keys/<int:key_pk>/revoke/",
        ServiceAccountAPIKeyRevokeView.as_view(),
        name="service_account_api_key_revoke",
    ),
    path("<int:pk>/edit/", UserUpdateView.as_view(), name="user_update"),
    path("<int:pk>/delete/", UserDeleteView.as_view(), name="user_delete"),
    path("<int:pk>/passkeys/reset/", UserPasskeysResetView.as_view(), name="user_passkeys_reset"),
    path(
        "<int:pk>/passkeys/<int:authenticator_pk>/remove/", UserPasskeyRemoveView.as_view(), name="user_passkey_remove"
    ),
    path("picker/", UserPickerView.as_view(), name="picker_users"),
]
