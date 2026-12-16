from django.urls import path

from . import views

urlpatterns = [
    path('errors/report/', views.ErrorReportView.as_view(), name='ops-error-report'),
    # Owners: support tickets
    path('support/tickets/', views.OwnerTicketListView.as_view(), name='ops-support-tickets'),
    path('support/tickets/<int:pk>/', views.OwnerTicketDetailView.as_view(), name='ops-support-ticket'),
    path('support/unread/', views.OwnerUnreadView.as_view(), name='ops-support-unread'),
    # Velora team: admin console
    path('admin/overview/', views.OverviewView.as_view(), name='ops-overview'),
    path('admin/flags/', views.FlagsView.as_view(), name='ops-flags'),
    path('admin/stats/', views.StatsView.as_view(), name='ops-stats'),
    path('admin/errors/', views.ErrorListView.as_view(), name='ops-errors'),
    path('admin/errors/bulk/', views.ErrorBulkView.as_view(), name='ops-errors-bulk'),
    path('admin/errors/<int:pk>/', views.ErrorDetailView.as_view(), name='ops-error'),
    path('admin/activity/', views.ActivityView.as_view(), name='ops-activity'),
    path('admin/businesses/', views.BusinessListView.as_view(), name='ops-businesses'),
    path('admin/businesses/<int:pk>/', views.BusinessDetailView.as_view(), name='ops-business'),
    path('admin/businesses/<int:pk>/suspend/', views.BusinessSuspendView.as_view(), name='ops-business-suspend'),
    path('admin/users/', views.UserListView.as_view(), name='ops-users'),
    path('admin/users/<int:pk>/', views.UserDetailView.as_view(), name='ops-user'),
    path('admin/users/<int:pk>/action/', views.UserActionView.as_view(), name='ops-user-action'),
    path('admin/payments/', views.PaymentListView.as_view(), name='ops-payments'),
    path('admin/commitment-fees/', views.CommitmentFeesView.as_view(), name='ops-commitment-fees'),
    path('admin/notifications/', views.NotificationListView.as_view(), name='ops-notifications'),
    path('admin/notifications/<int:pk>/retry/', views.NotificationRetryView.as_view(), name='ops-notification-retry'),
    path('admin/early-access/', views.InviteListView.as_view(), name='ops-invites'),
    path('admin/early-access/<int:pk>/', views.InviteDetailView.as_view(), name='ops-invite'),
    path('admin/tickets/', views.AdminTicketListView.as_view(), name='ops-tickets'),
    path('admin/tickets/<int:pk>/', views.AdminTicketDetailView.as_view(), name='ops-ticket'),
    path('admin/tickets/<int:pk>/messages/', views.AdminTicketMessageView.as_view(), name='ops-ticket-messages'),
]
