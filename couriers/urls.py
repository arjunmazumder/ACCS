from django.urls import path

from . import vendor_views, views

urlpatterns = [
    path('overview/', views.CourierOverviewView.as_view(), name='courier-overview'),
    path('parcels/', views.CourierParcelsView.as_view(), name='courier-parcels'),
    path('dispatch/', views.DispatchView.as_view(), name='courier-dispatch'),
    path('orders/<int:pk>/track/', views.TrackView.as_view(), name='courier-track'),
    path('hub/', views.HubCollectionView.as_view(), name='courier-hub'),
    path('hub/orders/', views.HubOrdersView.as_view(), name='courier-hub-orders'),
    path('hub/items/<int:pk>/', views.HubItemView.as_view(), name='courier-hub-item'),
    path('hub/vendors/', views.HubVendorsView.as_view(), name='courier-hub-vendors'),
    path('hub/history/', views.HubHistoryView.as_view(), name='courier-hub-history'),
    path('scan/', views.ScanView.as_view(), name='courier-scan'),
    path('handovers/', views.HandoverListView.as_view(), name='courier-handovers'),
    path('handovers/<int:pk>/', views.HandoverDetailView.as_view(), name='courier-handover'),
    path('payments/', views.PaymentListView.as_view(), name='courier-payments'),
    path('payments/<int:pk>/', views.PaymentDetailView.as_view(), name='courier-payment'),
    path('vendor/', vendor_views.VendorCourierView.as_view(), name='vendor-courier'),
    path('vendor/labels/', vendor_views.VendorLabelsView.as_view(), name='vendor-courier-labels'),
    path('vendor/<int:pk>/track/', vendor_views.VendorTrackView.as_view(), name='vendor-courier-track'),
    path('webhooks/steadfast/', views.SteadfastWebhookView.as_view(), name='steadfast-webhook'),
]
