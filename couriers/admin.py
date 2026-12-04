from django.contrib import admin

from .models import CourierHandover, CourierPayment

admin.site.register(CourierHandover)
admin.site.register(CourierPayment)
