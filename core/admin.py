from django.contrib import admin

from .models import AuditLog, Attendance, Customer, MenuItem, Order, Restaurant, Role, User


@admin.register(Restaurant)
class RestaurantAdmin(admin.ModelAdmin):
    list_display = ('name', 'join_code', 'timezone', 'is_active', 'created_at')
    list_filter = ('is_active',)
    search_fields = ('name', 'join_code')


@admin.register(User)
class UserAdmin(admin.ModelAdmin):
    list_display = ('email', 'name', 'restaurant', 'role', 'status', 'is_superuser')
    list_filter = ('status', 'is_superuser')
    search_fields = ('email', 'name', 'restaurant__name')
    exclude = ('password',)
    list_select_related = ('restaurant', 'role')


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ('number', 'restaurant', 'type', 'status', 'net', 'business_day')
    list_filter = ('status', 'type')
    list_select_related = ('restaurant',)


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ('at', 'restaurant', 'user', 'action')
    list_filter = ('action',)
    list_select_related = ('restaurant', 'user')


admin.site.register([Role, MenuItem, Attendance, Customer])
